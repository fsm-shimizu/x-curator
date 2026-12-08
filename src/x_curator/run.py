"""毎朝の実行と 7:30 の確かめ（SPEC 3.9）。取得・LLM・通知・「今」はすべて引数で受け取る（本物は __main__ が詰める）。"""
import fcntl
import json
import signal
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from x_curator import draft, feedback, llm, profile, select, store
from x_curator.extract import body_status, extract
from x_curator.sources import read_source, source_url_for

JST = ZoneInfo("Asia/Tokyo")
TRIES, WAIT = 3, 5
FAIL_TEXT = "x-curator の朝の実行が失敗しました"


class _Timeout(BaseException):
    """全体の時間切れ。途中の except Exception（情報源ごとの失敗など）に吸われないよう BaseException から作る。"""


@contextmanager
def _alarm(seconds: int):
    if seconds <= 0:
        yield
        return

    def on_alarm(signum, frame):
        raise _Timeout()
    old = signal.signal(signal.SIGALRM, on_alarm)
    signal.alarm(seconds)
    try:
        yield
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, old)


def _utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds")


def daily(*, data_dir, now: datetime, sources: list[dict], fetch_source, fetch_article, runner, notifier,
          code_version: str, timeout_s: int = 7200, sleep=None, llm_config: dict | None = None) -> int:
    """1 回の毎朝の実行。成功なら 0、失敗なら 1 を返す。二重起動と成功済みは 0（skipped を残す）。"""
    data_dir = Path(data_dir)
    data_dir.mkdir(parents=True, exist_ok=True)
    day = now.astimezone(JST).date().isoformat()
    lock = open(data_dir / "run.lock", "w")
    try:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            conn = store.open_db(data_dir / "state.sqlite")
            conn.execute("insert into runs(code_version, day, kind, started_at, ended_at, status, reason) values (?,?,?,?,?,?,?)",
                         (code_version, day, "daily", _utc(now), _utc(now), "skipped", "二重起動"))
            conn.close()
            return 0
        return _locked(data_dir, now, day, sources, fetch_source, fetch_article, runner, notifier, code_version,
                       timeout_s, sleep, llm_config)
    finally:
        lock.close()


def _locked(data_dir, now, day, sources, fetch_source, fetch_article, runner, notifier, code_version, timeout_s, sleep,
            llm_config=None):
    conn = store.open_db(data_dir / "state.sqlite")
    try:
        store.backup(data_dir, day, conn=conn)
        conn.execute("update runs set status='failed', reason='途中で終了', ended_at=? where kind='daily' and status='running'",
                     (_utc(now),))
        if conn.execute("select 1 from runs where day=? and kind='daily' and status='ok'", (day,)).fetchone():
            conn.execute("insert into runs(code_version, day, kind, started_at, ended_at, status, reason) values (?,?,?,?,?,?,?)",
                         (code_version, day, "daily", _utc(now), _utc(now), "skipped", "成功済み"))
            return 0
        run_id = conn.execute("insert into runs(code_version, day, kind, started_at, status) values (?,?,?,?,?)",
                              (code_version, day, "daily", _utc(now), "running")).lastrowid
        counts = {"sources": {}, "candidates": 0, "drafts": 0, "limit": 0}
        try:
            with _alarm(timeout_s):
                _work(conn, data_dir, now, day, run_id, sources, fetch_source, fetch_article, runner, counts, sleep, llm_config)
        except select.SelectFailed as e:
            return _finish(conn, run_id, "failed", e.reason, counts, notifier, FAIL_TEXT)
        except _Timeout:
            return _finish(conn, run_id, "failed", "時間切れ", counts, notifier, FAIL_TEXT)
        except Exception as e:  # 想定外の失敗も記録して知らせる
            return _finish(conn, run_id, "failed", f"{type(e).__name__}: {e}"[:300], counts, notifier, FAIL_TEXT)
        n, m, lim = counts["candidates"], counts["drafts"], counts["limit"]
        text = f"候補 {n} 本・下書き {m} 本" if not (n > 0 and m == 0) else f"下書きを作れませんでした（候補 {n} 本）"
        if lim:
            text += f"（上限で {lim} 本を作れませんでした）"
        return _finish(conn, run_id, "ok", None, counts, notifier, text)
    finally:
        conn.close()


def _finish(conn, run_id, status, reason, counts, notifier, text) -> int:
    if counts.get("feedback", {}).get("error"):  # 塊が抜けた実行を黙らせない（3 つの入口すべて。SPEC_feedback 2.4）
        text += "（実績の要約を添えられませんでした）"
    conn.execute("update runs set status=?, reason=?, ended_at=?, counts=? where id=?",
                 (status, reason, _utc(datetime.now(timezone.utc)), json.dumps(counts, ensure_ascii=False), run_id))
    notifier(text)
    return 0 if status == "ok" else 1


def _feedback(conn, counts) -> dict:
    """実績の塊を実行の最初に 1 回だけ組み、runs.counts.feedback に残す（SPEC_feedback 2.4）。失敗しても止めない。"""
    fb = feedback.build(conn)
    counts["feedback"] = feedback.record(fb)
    return fb


def _work(conn, data_dir, now, day, run_id, sources, fetch_source, fetch_article, runner, counts, sleep, llm_config=None):
    logs = data_dir.parent / "logs"
    fb = _feedback(conn, counts)
    kept = []  # 判定済みの日の再実行は選ぶ段を呼ばない
    # 集め済みかは、その日の毎朝の実行が判定を残したかで見る。候補の有無で見ると、6 時より前に URL を渡して足した候補だけで
    # 集め済みと見て情報源を読まなかった（2026-12-04 の朝、手の 3 本だけになった）
    if not conn.execute("select 1 from judgments j join runs r on r.id=j.run_id where r.day=? and r.kind='daily' limit 1",
                        (day,)).fetchone():
        articles = []
        for entry in sources:
            arts, err = [], None
            for i in range(TRIES):
                try:
                    raw = fetch_source(entry, source_url_for(entry, now))
                    arts = read_source(entry, raw, now, fetch_page=lambda u, e=entry: fetch_source(e, u))
                    err = None
                    break
                except Exception as e:  # その情報源だけを飛ばす（SPEC 3.1）
                    err = f"{type(e).__name__}: {e}"[:200]
                    if i < TRIES - 1 and sleep:
                        sleep(WAIT)
            counts["sources"][entry["id"]] = {"items": len(arts), "error": err}
            store.record_source_fetch(
                conn, entry["id"], status=("error" if err else "ok"), count=len(arts), error=err, now=now
            )
            articles += arts
        if sources and all(v["error"] for v in counts["sources"].values()):
            raise select.SelectFailed("すべての情報源の取得に失敗")
        kept = select.rule_stage(conn, articles, {s["id"]: s.get("min_score") for s in sources}, run_id, day)
        last = conn.execute("select coalesce(max(rank), 0) from candidates where day=?", (day,)).fetchone()[0]
        select.judge_stage(conn, kept, run_id, day, runner, logs, data_dir, llm_config=llm_config, rank_from=last,
                           counts=counts, feedback=fb["select"])
    if not kept and "select_sha256" in counts["feedback"]:
        counts["feedback"]["select_sha256"] = None  # 判定済みの日の再実行は選ぶ段を呼ばないので、添えていない
    _bodies_and_drafts(conn, data_dir, day, run_id, fetch_article, runner, counts, llm_config, feedback=fb["draft"])


def _bodies_and_drafts(conn, data_dir, day, run_id, fetch_article, runner, counts, llm_config=None, only_ids=None,
                       feedback=None):
    """今日の候補の本文を取り、下書きのまだ無い候補の下書きを作る（毎朝の実行と run --more と URL の追加で共通）。
    only_ids を渡すと、その候補だけを扱う（URL の追加。ほかの作成中の候補に触らない）。"""
    logs = data_dir.parent / "logs"
    cands = conn.execute("select c.id, c.url_key, a.source_url, a.title, a.content_len, a.sources from candidates c"
                         " join articles a on a.url_key=c.url_key where c.day=? order by c.rank", (day,)).fetchall()
    if only_ids is not None:
        cands = [c for c in cands if c["id"] in only_ids]
    counts["candidates"] = len(cands)
    for c in cands:
        if conn.execute("select body_status from candidates where id=?", (c["id"],)).fetchone()[0] != "pending":
            continue
        r = fetch_article(c["source_url"])
        if not r["ok"]:
            store.set_body(conn, data_dir, c["id"], "none", "取得の失敗", None)
            continue
        store.fill_title(conn, c["url_key"], r["text"])  # URL を渡して足した記事は、ページの題で埋める
        text = extract(r["text"])
        st, reason = body_status(r["text"], text, c["content_len"], json.loads(c["sources"])[0])
        store.set_body(conn, data_dir, c["id"], st, reason, text if st == "ok" else None)

    system = draft.build_system(profile.load_profile(conn=conn))
    pending = [c for c in cands if conn.execute("select body_status, draft_status from candidates where id=?",
                                                (c["id"],)).fetchone()[:] == ("ok", "pending")]
    for i, c in enumerate(pending):
        if llm.calls_today(conn, day) >= select.CALLS_PER_DAY:
            _mark_limit(conn, pending[i:], counts)
            break
        body = store.body_of(conn, data_dir, c["id"]) or ""
        title = conn.execute("select title from articles where url_key=?", (c["url_key"],)).fetchone()[0]  # 埋めた題を使う
        stdin, ex_sha = draft.build_input(store.edits(conn), title, c["source_url"], body, feedback=feedback)
        res = llm.call("draft", "opus", system, draft.SCHEMA, stdin, runner=runner, conn=conn, run_id=run_id, day=day,
                       logs_dir=logs, cwd=data_dir, examples_sha256=ex_sha, config=llm_config)
        if res["result"] == "ok":
            text, reply = draft.assemble(res["output"], c["source_url"])
            why = draft.unusable(res["output"], text)
            if why:  # 下書きを残さず、本文なしの候補にする（候補のタブに出ない）
                store.set_body(conn, data_dir, c["id"], "none", why, None)
                continue
            store.add_llm_draft(conn, data_dir, c["id"], text, reply, res["output"].get("derived_numbers", []))
        elif res["result"] == "limit":
            _mark_limit(conn, pending[i:], counts)
            break
        else:
            store.set_draft_status(conn, c["id"], "failed")
    counts["drafts"] = conn.execute("select count(*) from candidates where day=? and draft_status='ok'", (day,)).fetchone()[0]


def more(*, data_dir, now: datetime, fetch_article, runner, notifier, code_version: str, timeout_s: int = 7200,
         llm_config: dict | None = None) -> int:
    """今日の候補が PICK 本に足りないとき、今日の実行で判定に回らなかった記事（drops の「上限」）を判定して足し、
    下書きを作る（2026-12-01 清水さん「今日の分も残り 30 件分を出してくれる？」）。毎朝の実行が成功した後に手で流す。"""
    data_dir = Path(data_dir)
    data_dir.mkdir(parents=True, exist_ok=True)
    day = now.astimezone(JST).date().isoformat()
    lock = open(data_dir / "run.lock", "w")
    try:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            notifier("ほかの実行が動いているので、追加しませんでした")
            return 1
        conn = store.open_db(data_dir / "state.sqlite")
        try:
            if not conn.execute("select 1 from runs where day=? and kind='daily' and status='ok'", (day,)).fetchone():
                notifier("今日の朝の実行が成功していないので、追加しませんでした")
                return 1
            run_id = conn.execute("insert into runs(code_version, day, kind, started_at, status) values (?,?,?,?,?)",
                                  (code_version, day, "more", _utc(now), "running")).lastrowid
            counts = {"sources": {}, "candidates": 0, "drafts": 0, "limit": 0, "added": 0}
            try:
                with _alarm(timeout_s):
                    fb = _feedback(conn, counts)
                    have = conn.execute("select count(*), coalesce(max(rank), 0) from candidates where day=?", (day,)).fetchone()
                    need = select.PICK - have[0]
                    rest = conn.execute(
                        "select distinct a.url_key, a.title, a.sources, a.score from drops d join runs r on r.id=d.run_id"
                        " join articles a on a.url_key=d.url_key where r.day=? and d.reason='上限'"
                        " and a.url_key not in (select url_key from candidates where day=?)"
                        " and a.url_key not in (select j.url_key from judgments j join runs r2 on r2.id=j.run_id where r2.day=?)"
                        " order by a.score desc, a.url_key", (day, day, day)).fetchall()
                    if need > 0 and rest:
                        kept = [{"url_key": r["url_key"], "title": r["title"], "sources": json.loads(r["sources"]),
                                 "score": r["score"], "excerpt": ""} for r in rest]  # 抜粋は保存していないので題だけで判定する
                        ids = select.judge_stage(conn, kept, run_id, day, runner, data_dir.parent / "logs", data_dir,
                                                 llm_config=llm_config, pick=need, rank_from=have[1], counts=counts,
                                                 feedback=fb["select"])
                        counts["added"] = len(ids)
                    elif "select_sha256" in counts["feedback"]:
                        counts["feedback"]["select_sha256"] = None  # 選ぶ段を呼ばなかった
                    _bodies_and_drafts(conn, data_dir, day, run_id, fetch_article, runner, counts, llm_config,
                                       feedback=fb["draft"])
            except select.SelectFailed as e:
                return _finish(conn, run_id, "failed", e.reason, counts, notifier, "候補を追加できませんでした")
            except _Timeout:
                return _finish(conn, run_id, "failed", "時間切れ", counts, notifier, "候補を追加できませんでした")
            except Exception as e:
                return _finish(conn, run_id, "failed", f"{type(e).__name__}: {e}"[:300], counts, notifier, "候補を追加できませんでした")
            text = f"候補を {counts['added']} 本足しました（候補 {counts['candidates']} 本・下書き {counts['drafts']} 本）"
            if counts["limit"]:
                text += f"（上限で {counts['limit']} 本を作れませんでした）"
            return _finish(conn, run_id, "ok", None, counts, notifier, text)
        finally:
            conn.close()
    finally:
        lock.close()


def add_url(*, data_dir, now: datetime, candidate_id: int, fetch_article, runner, notifier, code_version: str,
            timeout_s: int = 600, llm_config: dict | None = None) -> int:
    """清水さんが渡した URL の候補 1 本の本文を取り、下書きを作る（2026-12-03。確認画面の「追加」が別のプロセスで起こす）。
    AI の関連の判定は飛ばす。毎朝の実行が動いている間は待つ（同じ run.lock）。結果を通知で知らせる。"""
    data_dir = Path(data_dir)
    lock = open(data_dir / "run.lock", "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX)
        conn = store.open_db(data_dir / "state.sqlite")
        try:
            c = conn.execute("select c.day, a.title from candidates c join articles a on a.url_key=c.url_key where c.id=?",
                             (candidate_id,)).fetchone()
            if c is None:
                return 1
            run_id = conn.execute("insert into runs(code_version, day, kind, started_at, status) values (?,?,?,?,?)",
                                  (code_version, c["day"], "manual", _utc(now), "running")).lastrowid
            counts = {"candidates": 0, "drafts": 0, "limit": 0}
            try:
                with _alarm(timeout_s):
                    fb = _feedback(conn, counts)
                    if "select_sha256" in counts["feedback"]:
                        counts["feedback"]["select_sha256"] = None  # URL の追加は選ぶ段を呼ばない
                    _bodies_and_drafts(conn, data_dir, c["day"], run_id, fetch_article, runner, counts, llm_config,
                                       only_ids={candidate_id}, feedback=fb["draft"])
            except _Timeout:
                return _finish(conn, run_id, "failed", "時間切れ", counts, notifier, "下書きを作れませんでした（時間切れ）")
            except Exception as e:
                return _finish(conn, run_id, "failed", f"{type(e).__name__}: {e}"[:300], counts, notifier, "下書きを作れませんでした")
            row = conn.execute("select c.body_status, c.body_reason, c.draft_status, a.title from candidates c"
                               " join articles a on a.url_key=c.url_key where c.id=?", (candidate_id,)).fetchone()
            if row["body_reason"] in (draft.BODY_SHORT, draft.BODY_NEEDS_CHECK):
                text = f"本文が足りないので、下書きを作りませんでした：{row['title']}"
            elif row["body_status"] == "none":
                text = f"本文を取得できませんでした：{row['body_reason']}"
            elif row["draft_status"] == "ok":
                text = f"下書きを作りました：{row['title']}"
            elif row["draft_status"] == "limit":
                text = "今日の下書きの上限に達しました"
            else:
                text = "下書きを作れませんでした"
            return _finish(conn, run_id, "ok", None, counts, notifier, text)
        finally:
            conn.close()
    finally:
        lock.close()


def _mark_limit(conn, rest, counts):
    for c in rest:
        store.set_draft_status(conn, c["id"], "limit")
    counts["limit"] = len(rest)


def check(*, data_dir, now: datetime, notifier) -> int:
    """7:30 の確かめ。今日の成功の記録が無ければ知らせる。check 自身の行は成功に数えない。"""
    data_dir = Path(data_dir)
    day = now.astimezone(JST).date().isoformat()
    conn = store.open_db(data_dir / "state.sqlite")
    try:
        ok = conn.execute("select 1 from runs where day=? and kind='daily' and status in ('ok', 'running')", (day,)).fetchone()  # 実行中は知らせない
        conn.execute("insert into runs(day, kind, started_at, ended_at, status) values (?,?,?,?,?)",
                     (day, "check", _utc(now), _utc(now), "ok"))
    finally:
        conn.close()
    if not ok:
        notifier("x-curator の朝の実行がまだ成功していません")
    return 0
