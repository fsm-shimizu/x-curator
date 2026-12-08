"""記録と候補の状態（SPEC 3.5）。状態と受けられる操作を決めるのはこのファイルだけ。

時刻は保存を UTC の ISO 8601、画面と API との受け渡しは日本時間の YYYY-MM-DDTHH:MM。
drafts と decisions は追記だけで、更新と削除の関数を置かない。
"""
import hashlib
import json
import os
import re
import sqlite3
import time as time_mod
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from x_curator import draft
from x_curator import messages as M

JST = ZoneInfo("Asia/Tokyo")
PROD_ROOT = Path.home() / "Library/Application Support/x-curator"
SCHEMA_VERSION = 7
DEFAULT_SLOTS = {"start": 8, "end": 25, "step": 2}  # 投稿の時間帯の既定（U4：8 時から 25 時まで 2 時間おき）
MAX_SLOTS = 12
BULK_MAX = 40
LIMITS = {"text": 2000, "reply": 500, "note": 200}
R_STALE = "ほかの画面で編集されました。再読み込みしてください。"
R_STATE = "この操作はできません。再読み込みしてください。"
R_ADDED_ALREADY = "この記事はもう候補にあります"
R_NOT_URL = "URL を入力してください"
MANUAL_AREA = "指定"   # 清水さんが URL を渡して足した候補の分野（AI の関連の判定を飛ばす。2026-12-03）

MIGRATIONS = {
    1: [
        """create table runs(id integer primary key autoincrement, code_version text, day text not null,
            kind text not null, started_at text not null, ended_at text, status text not null, reason text, counts text)""",
        """create table llm_calls(id integer primary key autoincrement, run_id integer, day text not null,
            purpose text not null, model text not null, system_sha256 text, examples_sha256 text, cwd text,
            responded_models text, seconds real, result text not null)""",
        """create table articles(url_key text primary key, source_url text not null, title text not null,
            sources text not null, score integer, published_at text, content_len integer, first_seen_run integer)""",
        """create table drops(id integer primary key autoincrement, run_id integer not null, url_key text not null,
            reason text not null)""",
        """create table judgments(id integer primary key autoincrement, run_id integer not null, url_key text not null,
            area text not null, excluded_reason text, rank integer)""",
        """create table candidates(id integer primary key autoincrement, day text not null, url_key text not null,
            area text not null, rank integer, body_status text not null default 'pending', body_reason text,
            draft_status text not null default 'pending', unique(day, url_key))""",
        """create table drafts(id integer primary key autoincrement, candidate_id integer not null, version integer not null,
            text text not null, reply text not null, derived_numbers text not null, checks text not null,
            author text not null, via text not null, note text not null default '', number_fix integer not null default 0,
            created_at text not null, digest text not null, unique(candidate_id, version))""",
        """create table decisions(id integer primary key autoincrement, candidate_id integer not null,
            draft_version integer not null, digest text not null, action text not null, scheduled_at text,
            decided_at text not null)""",
    ],
    2: [
        """create table settings(key text primary key, value text not null, updated_at text not null)""",
    ],
    3: [  # 段階 3：Buffer への受け渡し（SPEC_stage3 3.1）。行は消さない
        """create table handoffs(id integer primary key autoincrement, candidate_id integer not null,
            decision_id integer not null, url_key text not null, draft_version integer not null, digest text not null,
            scheduled_at text not null, state text not null, why text, buffer_post_id text, external_link text,
            sent_at text, readback text, reply_readback text, readback_text text,
            delay_noticed integer not null default 0, unread_noticed integer not null default 0,
            reply_missing integer not null default 0, last_checked_at text, detail text,
            created_at text not null, updated_at text not null)""",
        """create unique index handoffs_live_url on handoffs(url_key)
            where state in ('sending','handed','withdrawing','sent','unknown','error')""",
        """create unique index handoffs_expired_decision on handoffs(decision_id) where state = 'expired'""",
        """create index handoffs_candidate on handoffs(candidate_id, id)""",
        """create table handoff_events(id integer primary key autoincrement, handoff_id integer not null,
            from_state text, to_state text not null, at text not null, detail text)""",
        """create table reactions(id integer primary key autoincrement, handoff_id integer not null, kind text not null,
            likes integer, views integer, bookmarks integer, fetched_at text not null, ok integer not null,
            unique(handoff_id, kind))""",
    ],
    4: [  # 投稿の数字（SPEC_analytics 2.3）。X API の自分の投稿の読み取り。行は消さない
        """create table post_metrics(id integer primary key autoincrement, handoff_id integer not null, kind text not null,
            ok integer not null, fetched_at text not null, detail text,
            impressions integer, likes integer, reposts integer, replies integer, bookmarks integer,
            url_clicks integer, profile_clicks integer, engagements integer, reply_url_clicks integer,
            unique(handoff_id, kind))""",
    ],
    5: [  # フォロワー数（日本時間の日に 1 行）と、通知を受ける端末・送った通知（2026-12-04 清水さん「推奨どおりで」）
        "create table follower_counts(day text primary key, count integer not null, fetched_at text not null)",
        """create table push_subs(id integer primary key autoincrement, endpoint text not null unique,
            p256dh text not null, auth text not null, created_at text not null)""",
        """create table push_sent(id integer primary key autoincrement, kind text not null, key text not null,
            sent_at text not null, result text, unique(kind, key))""",
    ],
    6: [  # OSS v0.1：巡回サイト一覧（SPEC_oss 2.1）
        """create table sources(id text primary key, name text not null, site_url text not null,
            feed_url text not null unique, kind text not null default 'feed',
            window text not null default 'prev_day', min_score integer,
            enabled integer not null default 1, last_status text, last_count integer,
            last_error text, last_fetched_at text, created_at text not null, updated_at text not null)""",
    ],
    7: [  # OSS v0.2：自動改善ハーネス（ルール版管理・改善提案。SPEC_feedback_4b・R-OSS-8）
        """create table rule_versions(id integer primary key autoincrement, version integer not null unique,
            select_prefer text not null, select_avoid text not null, draft_tone text not null,
            note text not null default '', active integer not null default 0, created_at text not null)""",
        """create table rule_suggestions(id integer primary key autoincrement, created_at text not null,
            where_target text not null, inferred_reason text not null, evidence_ids text not null,
            proposed_before text not null, proposed_after text not null, confidence text not null,
            is_candidate_trend integer not null default 0, state text not null default 'proposed',
            llm_call_id integer, applied_version integer, decided_at text)""",
    ],
}


class Conflict(Exception):
    """受け付けない要求（HTTP では 409）。何も書かない。"""

    def __init__(self, reason, candidate_id=None, **extra):
        super().__init__(reason)
        self.reason = reason
        self.candidate_id = candidate_id
        self.extra = extra  # 応答に足す材料（段階 3 の slots の超える日の一覧など）


class BadInput(Exception):
    """入力の大きさが上限を超える（HTTP では 400）。何も書かない。"""

    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason


# ── 時刻 ────────────────────────────────────────────

def _utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds")


def _parse(s: str) -> datetime:
    return datetime.fromisoformat(s)


def jst_minute(s: str) -> str:
    """保存した UTC の時刻を、画面に渡す日本時間の YYYY-MM-DDTHH:MM にする。"""
    return _parse(s).astimezone(JST).strftime("%Y-%m-%dT%H:%M")


def _from_jst_minute(s: str) -> datetime | None:
    try:
        d = datetime.strptime(s, "%Y-%m-%dT%H:%M")
    except (TypeError, ValueError):
        return None
    return d.replace(tzinfo=JST)


# ── 開く・移行・バックアップ ────────────────────────────

def open_db(path) -> sqlite3.Connection:
    """記録を開く。実行用の配置の下は X_CURATOR_PROD=1 のときだけ開ける（テストが本物の記録に触れないように）。"""
    path = Path(path)
    if path.resolve().is_relative_to(PROD_ROOT.resolve()) and os.environ.get("X_CURATOR_PROD") != "1":
        raise PermissionError(f"実行用の記録は X_CURATOR_PROD=1 のときだけ開ける: {path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    existed = path.exists()
    conn = sqlite3.connect(path, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("pragma busy_timeout=5000")  # WAL へ切り替えるときの排他を待てるよう、先に待ち時間を決める
    for i in range(50):  # WAL への切り替えは待ち時間を使わず locked を返すことがある（空の記録を同時に開くとき）
        try:
            conn.execute("pragma journal_mode=wal")
            break
        except sqlite3.OperationalError as e:
            if "locked" not in str(e) or i == 49:
                raise
            time_mod.sleep(0.1)
    target = max(MIGRATIONS)
    if conn.execute("pragma user_version").fetchone()[0] < target:
        if existed and conn.execute("pragma user_version").fetchone()[0] > 0:
            backup(path.parent, datetime.now(JST).date().isoformat(), conn=conn, label=f"before-v{target}")
        conn.execute("begin immediate")
        try:
            # 排他を取った後に版を読み直す（2 つのプロセスが同時に空の記録を開いても、表を 2 回作らない）
            current = conn.execute("pragma user_version").fetchone()[0]
            for v in range(current + 1, target + 1):
                for sql in MIGRATIONS[v]:
                    conn.execute(sql)
            conn.execute(f"pragma user_version={target}")
            conn.execute("commit")
        except BaseException:
            conn.execute("rollback")
            raise
    return conn


def backup(data_dir, today: str, conn: sqlite3.Connection | None = None, label: str = "") -> Path:
    """data/backups/state-<日付>.sqlite に写し、30 日より古い写しを消す。"""
    data_dir = Path(data_dir)
    dest_dir = data_dir / "backups"
    dest_dir.mkdir(exist_ok=True)
    dest = dest_dir / (f"state-{today}-{label}.sqlite" if label else f"state-{today}.sqlite")  # 移行の前の写しは毎朝の写しと別の名前
    src = conn or sqlite3.connect(data_dir / "state.sqlite")
    try:
        out = sqlite3.connect(dest)
        src.backup(out)
        out.close()
    finally:
        if conn is None:
            src.close()
    limit = date.fromisoformat(today) - timedelta(days=30)
    for f in dest_dir.glob("state-*.sqlite"):
        try:
            if date.fromisoformat(f.stem[len("state-"):len("state-") + 10]) < limit:
                f.unlink()
        except ValueError:
            continue
    return dest


# ── 毎朝の実行が書く行（run.py から使う） ──────────────────

def add_article(conn, art: dict, run_id: int, url_key: str) -> None:
    """記事を入れる。同じ url_key があれば score を新しい値に、sources を和集合にする（SPEC 3.2）。"""
    key = url_key
    row = conn.execute("select sources from articles where url_key=?", (key,)).fetchone()
    if row:
        sources = sorted(set(json.loads(row["sources"])) | {art["source_id"]})
        conn.execute("update articles set score=?, sources=? where url_key=?",
                     (art["score"], json.dumps(sources), key))
    else:
        conn.execute("insert into articles(url_key, source_url, title, sources, score, published_at, content_len, first_seen_run)"
                     " values (?,?,?,?,?,?,?,?)",
                     (key, art["source_url"], art["title"], json.dumps([art["source_id"]]), art["score"],
                      art["published_at"], art.get("content_len"), run_id))


def add_candidates(conn, day: str, items: list[dict], run_id: int, judgments: list[dict] | None = None) -> list[int]:
    """判定と候補を 1 回のトランザクションで入れる（SPEC 3.3）。"""
    conn.execute("begin immediate")
    try:
        for j in judgments or []:
            conn.execute("insert into judgments(run_id, url_key, area, excluded_reason, rank) values (?,?,?,?,?)",
                         (run_id, j["url_key"], j["area"], j.get("excluded_reason"), j.get("rank")))
        ids = [conn.execute("insert into candidates(day, url_key, area, rank) values (?,?,?,?)",
                            (day, it["url_key"], it["area"], it.get("rank"))).lastrowid for it in items]
        conn.execute("commit")
    except BaseException:
        conn.execute("rollback")
        raise
    return ids


def add_manual(conn, url: str, url_key: str, day: str, now: datetime) -> int:
    """清水さんが渡した URL を、その日の候補の末尾に「作成中」で足す（2026-12-03。本文と下書きは run.add_url が作る）。
    同じ記事（URL の鍵）が、どの日でも候補にあれば Conflict（その候補の id つき）。http・https の URL でなければ BadInput。"""
    if not isinstance(url, str) or not re.fullmatch(r"https?://[^\s/]+\S*", url.strip()):
        raise BadInput(R_NOT_URL)
    url = url.strip()
    conn.execute("begin immediate")
    try:
        got = conn.execute("select id from candidates where url_key=? order by id limit 1", (url_key,)).fetchone()
        if got:
            raise Conflict(R_ADDED_ALREADY, got["id"])
        row = conn.execute("select sources from articles where url_key=?", (url_key,)).fetchone()
        if row:
            sources = sorted(set(json.loads(row["sources"])) | {"manual"})
            conn.execute("update articles set sources=? where url_key=?", (json.dumps(sources), url_key))
        else:
            conn.execute("insert into articles(url_key, source_url, title, sources, score, published_at, content_len, first_seen_run)"
                         " values (?,?,?,?,?,?,?,?)", (url_key, url, url, json.dumps(["manual"]), None, _utc(now), None, None))
        rank = conn.execute("select coalesce(max(rank), 0) + 1 from candidates where day=?", (day,)).fetchone()[0]
        cid = conn.execute("insert into candidates(day, url_key, area, rank) values (?,?,?,?)",
                           (day, url_key, MANUAL_AREA, rank)).lastrowid
        conn.execute("commit")
    except BaseException:
        conn.execute("rollback")
        raise
    return cid


def fill_title(conn, url_key: str, html: str) -> None:
    """題がまだ URL のまま（add_manual で足した記事）なら、ページの og:title か <title> で埋める。"""
    row = conn.execute("select source_url, title from articles where url_key=?", (url_key,)).fetchone()
    if row is None or row["title"] != row["source_url"]:
        return
    import html as _h
    m = re.search(r'<meta[^>]+property=["\']og:title["\'][^>]+content=["\']([^"\']+)', html, re.I) or \
        re.search(r"<title[^>]*>(.*?)</title>", html, re.I | re.S)
    title = _h.unescape(re.sub(r"\s+", " ", m.group(1))).strip()[:300] if m else ""
    if title:
        conn.execute("update articles set title=? where url_key=?", (title, url_key))


def _body_path(data_dir, url_key: str) -> Path:
    return Path(data_dir) / "bodies" / (hashlib.sha256(url_key.encode()).hexdigest() + ".txt")


def set_body(conn, data_dir, cid: int, status: str, reason: str | None, text: str | None) -> None:
    key = conn.execute("select url_key from candidates where id=?", (cid,)).fetchone()["url_key"]
    if text is not None:
        p = _body_path(data_dir, key)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
    conn.execute("update candidates set body_status=?, body_reason=? where id=?", (status, reason, cid))


def set_draft_status(conn, cid: int, status: str) -> None:
    conn.execute("update candidates set draft_status=? where id=? and draft_status='pending'", (status, cid))


def body_of(conn, data_dir, cid: int) -> str | None:
    key = conn.execute("select url_key from candidates where id=?", (cid,)).fetchone()["url_key"]
    p = _body_path(data_dir, key)
    return p.read_text(encoding="utf-8") if p.exists() else None


def _digest(text: str, reply: str) -> str:
    return hashlib.sha256(json.dumps([text, reply], ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()


def _insert_draft(conn, data_dir, cid, version, text, reply, derived, author, via, note, number_fix, now) -> dict:
    chk = draft.checks(text, reply, body_of(conn, data_dir, cid), derived)
    dg = _digest(text, reply)
    conn.execute("insert into drafts(candidate_id, version, text, reply, derived_numbers, checks, author, via, note,"
                 " number_fix, created_at, digest) values (?,?,?,?,?,?,?,?,?,?,?,?)",
                 (cid, version, text, reply, json.dumps(derived, ensure_ascii=False), json.dumps(chk, ensure_ascii=False),
                  author, via, note, number_fix, _utc(now), dg))
    return {"version": version, "checks": chk, "digest": dg}


def add_llm_draft(conn, data_dir, cid: int, text: str, reply: str, derived: list[str], now: datetime | None = None) -> dict:
    """LLM の版 1 を入れ、同じトランザクションで draft_status=ok にする（SPEC 3.4.2）。"""
    now = now or datetime.now(timezone.utc)
    conn.execute("begin immediate")
    try:
        r = _insert_draft(conn, data_dir, cid, 1, draft.normalize(text), draft.normalize(reply), derived,
                          "llm", "llm", "", 0, now)
        conn.execute("update candidates set draft_status='ok' where id=?", (cid,))
        conn.execute("commit")
    except BaseException:
        conn.execute("rollback")
        raise
    return r


# ── 状態の導出 ──────────────────────────────────────

def latest_draft(conn, cid: int):
    return conn.execute("select * from drafts where candidate_id=? order by version desc limit 1", (cid,)).fetchone()


def _jst_day(s: str) -> str:
    """UTC の ISO 8601 を日本時間の日（YYYY-MM-DD）にする。report.py の集計が使う。"""
    return _parse(s).astimezone(JST).date().isoformat()


def _last_decision(conn, cid: int):
    return conn.execute("select * from decisions where candidate_id=? order by id desc limit 1", (cid,)).fetchone()


def state_of(conn, cid: int, now: datetime | None = None) -> str:
    """候補の状態（SPEC 3.5.1）。出す機能が有効なら、段階 3 の予約は受け渡しの行と時刻で決める（SPEC_stage3 3.4.1）。"""
    return _state_and_tag(conn, cid, now)[0]


def _stage1_state(conn, cid: int) -> str:
    c = conn.execute("select body_status, draft_status from candidates where id=?", (cid,)).fetchone()
    if c["body_status"] == "none":
        return "本文なし"
    if c["draft_status"] in ("failed", "limit"):
        return "下書きなし"
    if c["body_status"] == "pending" or c["draft_status"] == "pending":
        return "作成中"
    d = _last_decision(conn, cid)
    if d is None:
        return "未確認"
    if d["action"] == "schedule":
        # digest が違う分岐は記録が API の外で書き換えられたときの守り（API では作れない。SPEC 3.5.1）
        return "予約済み" if d["digest"] == latest_draft(conn, cid)["digest"] else "採用済み"
    # 予約を取り消すと採用済みに戻る。保留は廃止し、古い保留の記録は候補（未確認）に戻す
    return {"adopt": "採用済み", "unschedule": "採用済み", "reject": "却下"}.get(d["action"], "未確認")


def _enabled_at(conn) -> datetime | None:
    row = conn.execute("select value from settings where key='send_enabled_at'").fetchone()
    v = json.loads(row["value"]) if row else None
    return _parse(v) if v else None


def latest_handoff(conn, cid: int):
    """候補の最新の受け渡しの行（id が最大）。"""
    return conn.execute("select * from handoffs where candidate_id=? order by id desc limit 1", (cid,)).fetchone()


def _decision_handoff(conn, decision_id: int):
    return conn.execute("select * from handoffs where decision_id=? order by id desc limit 1", (decision_id,)).fetchone()


def _state_and_tag(conn, cid: int, now: datetime | None = None, enabled: datetime | None | bool = False):
    """(状態, 札, 最新の受け渡しの行)。enabled を省くと記録から読む。"""
    st = _stage1_state(conn, cid)
    if enabled is False:
        enabled = _enabled_at(conn)
    if enabled is None or st != "予約済み":
        return st, None, None
    now = now or datetime.now(timezone.utc)
    d = _last_decision(conn, cid)
    t = _parse(d["scheduled_at"])
    future = t > now
    if _parse(d["decided_at"]) <= enabled:  # 有効にする前の予約（段階 2）
        if t > enabled:
            return (M.ST_DRY_RUN, M.TAG_DRY_RUN, None) if future else (M.ST_EXPIRED, None, None)
        return "予約済み", None, None  # 段階 1 のとおり（時刻を過ぎていれば出した扱い）
    h = _decision_handoff(conn, d["id"])
    hs = h["state"] if h else None
    if hs is None or hs == "withdrawn":  # withdrawn は pause・retry（update・unschedule なら最新の判断が別になる）
        return ("予約済み", None, h) if future else (M.ST_EXPIRED, None, h)
    if hs in ("sending", "withdrawing"):
        return ("予約済み", M.TAG_SENDING, h) if future else (M.ST_CHECK, None, h)
    if hs == "handed":
        return "予約済み", (M.TAG_HANDED if future else M.TAG_WAITING), h
    if hs == "sent":
        return "投稿済み", None, h
    if hs == "expired":
        return M.ST_EXPIRED, None, h
    return M.ST_CHECK, None, h  # unknown・error・rejected


def scheduled_at(conn, cid: int) -> datetime | None:
    d = _last_decision(conn, cid)
    if _stage1_state(conn, cid) != "予約済み":
        return None
    return _parse(d["scheduled_at"])


# 画面は 候補（未確認）→ 採用済み → 予約済み → 投稿済み（予約の時刻を過ぎた予約済み）。
# 候補からの schedule は API の互換のために残す（画面は採用済みからのまとめて予約だけを出す）
_ACTIONS = {
    "未確認": ["adopt", "reject", "edit", "schedule"],
    "採用済み": ["schedule", "undo", "edit", "reject"],  # 採用済みから却下（2026-12-02 清水さん：左スワイプで却下）
    "予約済み": ["schedule", "unschedule"],
    "却下": ["undo"],
    M.ST_EXPIRED: ["schedule", "unschedule"],   # SPEC_stage3 3.4.2。直しは受けない
    M.ST_DRY_RUN: ["schedule", "unschedule"],
}
LEAD = timedelta(minutes=15)      # 段階 3 の予約は今から 15 分より後（T8。10 分おきの tick と 5 分前の時刻切れの間に、渡す機会が必ず 1 回ある最小。2026-12-03 清水さん「7:40 に予約したら 8:00 に」）
NOW_DELAY = timedelta(minutes=2)  # 「今すぐ投稿」は押した分の次の分ちょうどから 2 分後の予約として押した場で渡す（2026-12-03 清水さん）
LAST_CHANGE = timedelta(minutes=10)  # 渡した予約の更新と取り消しは時刻の 10 分前まで（3.3）


def actions_of(conn, cid: int, now: datetime) -> list[str]:
    """SPEC 3.5.2 の表。予約済みで時刻を過ぎたものは操作なし。段階 3 は 3.3 の最後の行と 3.4.2。"""
    st, tag, h = _state_and_tag(conn, cid, now)
    if st == "予約済み" and scheduled_at(conn, cid) <= now:
        return []
    if st == "予約済み" and h is not None and (h["state"] in ("sending", "withdrawing") or
                                              (h["state"] == "handed" and scheduled_at(conn, cid) - now < LAST_CHANGE)):
        return []
    return list(_ACTIONS.get(st, []))


# ── 投稿の時間帯と予約の日時 ─────────────────────────────

def get_slots(conn) -> dict:
    """投稿の時間帯（SPEC 3.5.3）。hours は枠の時の一覧で、24 以上は翌日の時刻。"""
    row = conn.execute("select value from settings where key='slots'").fetchone()
    cfg = json.loads(row["value"]) if row else dict(DEFAULT_SLOTS)
    hours = list(range(cfg["start"], cfg["end"] + 1, cfg["step"]))
    return {**cfg, "hours": hours}


def set_slots(conn, start: int, end: int, step: int, now: datetime) -> dict:
    ok = all(isinstance(v, int) and not isinstance(v, bool) for v in (start, end, step)) and \
        0 <= start <= 23 and start < end and end - start <= 23 and 1 <= step <= 12 and \
        1 <= len(range(start, end + 1, step)) <= MAX_SLOTS
    if not ok:
        raise BadInput("開始・終了・間隔を見直してください")
    conn.execute("insert into settings(key, value, updated_at) values ('slots', ?, ?) on conflict(key) do update"
                 " set value=excluded.value, updated_at=excluded.updated_at",
                 (json.dumps({"start": start, "end": end, "step": step}), _utc(now)))
    return get_slots(conn)


def op_day(when: datetime, start: int) -> date:
    """運用の日：日本時間の日時から投稿の時間帯の開始の時を引いた日付（8 時開始なら 0:00〜7:59 は前の日）。"""
    return (when.astimezone(JST) - timedelta(hours=start)).date()


def _scheduled_all(conn, now: datetime | None = None) -> dict[int, datetime]:
    """予約済みの候補（最新の判断が schedule で、その digest が最新の版と同じ）と予約の日時。1 回の問い合わせで引く。
    出す機能が有効なら時刻切れを外す（予約済み・投稿済み・確認が必要・試運転の予約を数える。SPEC_stage3 3.4.2）。"""
    rows = conn.execute(
        "select c.id, d.scheduled_at from candidates c"
        " join decisions d on d.id=(select max(id) from decisions where candidate_id=c.id)"
        " join drafts v on v.candidate_id=c.id and v.version=(select max(version) from drafts where candidate_id=c.id)"
        " where d.action='schedule' and d.digest=v.digest").fetchall()
    out = {r["id"]: _parse(r["scheduled_at"]) for r in rows}
    enabled = _enabled_at(conn)
    if enabled is not None:
        out = {c: t for c, t in out.items() if _state_and_tag(conn, c, now, enabled)[0] != M.ST_EXPIRED}
    return out


def _slot_reason(conn, cid: int, when: datetime | None, now: datetime, extra: list[datetime] | None = None,
                 slots: dict | None = None, sched: dict | None = None) -> str | None:
    if when is None:
        return "日時を選択してください"
    if when <= now:
        return "今より後の日時を選択してください"
    if when <= now + LEAD and _enabled_at(conn) is not None:
        return M.R_LEAD
    skip = _now_cids(conn) | {cid}  # 「今すぐ投稿」の分は同じ日時の検査に入れない
    others = [t for c, t in (_scheduled_all(conn, now) if sched is None else sched).items() if c not in skip] + list(extra or [])
    if any(t == when for t in others):
        return "この日時にはほかの予約があります"
    return None  # 日と月の本数の上限は外した（2026-12-03 13:33 清水さん「投稿数の上限を撤廃」）


def _slot_times(slots: dict, day: date):
    base = datetime.combine(day, time(0, 0), JST)
    for h in slots["hours"]:
        yield base + timedelta(hours=h)


def default_slot(conn, cid: int, now: datetime, sched: dict | None = None, slots: dict | None = None) -> str | None:
    """予約済みなら今の日時。ほかは今の運用の日から 14 日先までの投稿の時間帯の枠で、条件を満たす最初のもの。
    時刻切れは過ぎた日時を返さず、空いた枠を選ぶ（右スワイプで選び直して予約する。2026-12-07 清水さん）。"""
    sched = _scheduled_all(conn, now) if sched is None else sched
    t = scheduled_at(conn, cid)
    if t is not None and cid in sched:
        return jst_minute(_utc(t))
    s = slots or get_slots(conn)
    start = op_day(now, s["start"])
    for i in range(15):
        for when in _slot_times(s, start + timedelta(days=i)):
            if _slot_reason(conn, cid, when, now, slots=s, sched=sched) is None:
                return when.strftime("%Y-%m-%dT%H:%M")
    return None


def free_slots(conn, now: datetime, n: int = 40) -> list[str]:
    """今より後で、ほかの予約と重ならず日と月の上限にも当たらない枠を早い順に n 個（まとめて予約の既定の割り当て）。"""
    s = get_slots(conn)
    sched = _scheduled_all(conn, now)
    start = op_day(now, s["start"])
    out: list[datetime] = []
    for i in range(31):
        for when in _slot_times(s, start + timedelta(days=i)):
            if len(out) == n:
                return [w.strftime("%Y-%m-%dT%H:%M") for w in out]
            if _slot_reason(conn, None, when, now, extra=out, slots=s, sched=sched) is None:
                out.append(when)
    return [w.strftime("%Y-%m-%dT%H:%M") for w in out]


# ── 直し・予約・判断の受け付け ──────────────────────────

def _check_sizes(text: str, reply: str, note: str) -> None:
    for name, value in (("text", text), ("reply", reply), ("note", note)):
        if draft.length(value) > LIMITS[name]:
            raise BadInput(f"{name}が長すぎます")


def _begin_checked(conn, cid: int, base_version: int, action: str, now: datetime):
    conn.execute("begin immediate")
    latest = latest_draft(conn, cid)
    if latest is None or latest["version"] != base_version:
        raise Conflict(R_STALE)
    if action not in actions_of(conn, cid, now):
        raise Conflict(R_STATE)
    return latest


def _new_version_if_changed(conn, data_dir, latest, text, reply, via, note, number_fix, now):
    if text == latest["text"] and reply == latest["reply"]:
        return None
    return _insert_draft(conn, data_dir, latest["candidate_id"], latest["version"] + 1, text, reply,
                         json.loads(latest["derived_numbers"]), "human", via, note, number_fix, now)


def _insert_decision(conn, cid: int, version: int, digest: str, action: str, when: datetime | None, now: datetime) -> None:
    conn.execute("insert into decisions(candidate_id, draft_version, digest, action, scheduled_at, decided_at)"
                 " values (?,?,?,?,?,?)", (cid, version, digest, action, _utc(when) if when else None, _utc(now)))


def save_draft(conn, data_dir, cid: int, base_version: int, text: str, reply: str, note: str, number_fix: int,
               now: datetime) -> dict:
    """「下書きを編集」の保存。中身が同じなら版を作らない（S13）。"""
    _check_sizes(text, reply, note)
    text, reply, note = draft.normalize(text), draft.normalize(reply), note.strip()
    try:
        latest = _begin_checked(conn, cid, base_version, "edit", now)
        r = _new_version_if_changed(conn, data_dir, latest, text, reply, "edit", note, int(bool(number_fix)), now)
        conn.execute("commit")
    except BaseException:
        conn.execute("rollback")
        raise
    if r is None:
        return {"created": False, "version": latest["version"]}
    return {"created": True, **r}


def _now_cids(conn) -> set:
    """「今すぐ投稿」で渡した（生きている受け渡しの行の why が now の）候補。"""
    return {r[0] for r in conn.execute(f"select candidate_id from handoffs where why='now' and state in ({','.join('?' * len(LIVE))})", LIVE)}


def check_post_now(conn, cid: int, base_version: int, now: datetime):
    """「今すぐ投稿」の検査だけ（何も書かない）。(最新の版, 取り下げる受け渡しの行の id か None)。外れたら Conflict。
    候補（未確認）・採用済み・予約済みで押せる。渡し済みの予約は時刻の 10 分前まで（予約の更新と同じ。SPEC_stage3 3.3）。"""
    latest = latest_draft(conn, cid)
    if latest is None or latest["version"] != base_version:
        raise Conflict(R_STALE, cid)
    st, _, h = _state_and_tag(conn, cid, now)
    if st == "予約済み" and h is not None and h["state"] == "handed" and now < _parse(h["scheduled_at"]) < now + LAST_CHANGE:
        raise Conflict(M.R_TEN_MIN, cid)
    if st not in ("未確認", "採用済み", "予約済み") or (st == "予約済み" and "schedule" not in actions_of(conn, cid, now)):
        raise Conflict(R_STATE, cid)
    if draft.length(latest["text"]) > draft.MAX_LEN:
        raise Conflict(M.D_OVER_700, cid)
    if not _reply_ok(latest["reply"]):
        raise Conflict(M.R_REPLY, cid)
    hid = h["id"] if st == "予約済み" and h is not None and h["state"] == "handed" else None
    url_key = conn.execute("select url_key from candidates where id=?", (cid,)).fetchone()["url_key"]
    if conn.execute(f"select 1 from handoffs where url_key=? and id<>? and state in ({','.join('?' * len(LIVE))})",
                    (url_key, hid or 0, *LIVE)).fetchone():
        raise Conflict(M.R_HANDOFF, cid)
    return latest, hid


def write_post_now(conn, cid: int, latest, when: datetime, now: datetime) -> int:
    """「今すぐ投稿」の予約の判断と受け渡しの行（sending・why=now）を書き、行の id を返す（呼び出し側のトランザクションの中）。"""
    _insert_decision(conn, cid, latest["version"], latest["digest"], "schedule", when, now)
    did = conn.execute("select max(id) from decisions where candidate_id=?", (cid,)).fetchone()[0]
    url_key = conn.execute("select url_key from candidates where id=?", (cid,)).fetchone()["url_key"]
    return add_handoff(conn, now=now, candidate_id=cid, decision_id=did, url_key=url_key, draft_version=latest["version"],
                       digest=latest["digest"], scheduled_at=_utc(when), state="sending", why="now")


def _guard_live(conn, cid: int) -> None:
    """出す機能が有効で最新の受け渡しの行が生きている候補は、store の直接の呼び出しを断る（SPEC_stage3 3.3。send.change だけが扱う）。"""
    h = latest_handoff(conn, cid)
    if h is not None and h["state"] in LIVE:
        raise Conflict(R_STATE, cid)


def _check_schedule(conn, cid: int, base_version: int, text: str, reply: str, when: datetime | None, now: datetime):
    """予約の検査（トランザクションの中で呼ぶ）。通れば最新の版を返す。何も書かない。"""
    latest = latest_draft(conn, cid)
    if latest is None or latest["version"] != base_version:
        raise Conflict(R_STALE)
    if "schedule" not in actions_of(conn, cid, now):
        raise Conflict(R_STATE)
    reason = _slot_reason(conn, cid, when, now)
    if reason is None and draft.length(text) > draft.MAX_LEN:
        reason = M.D_OVER_700
    if reason is None and _enabled_at(conn) is not None and not _reply_ok(reply):
        reason = M.R_REPLY  # 段階 3 では予約の時点で断る（SPEC_stage3 4 節）
    if reason:
        raise Conflict(reason)
    return latest


def _write_schedule(conn, data_dir, latest, cid, text, reply, when, number_fix, now):
    r = _new_version_if_changed(conn, data_dir, latest, text, reply, "compose", "", int(bool(number_fix)), now)
    version, dg = (r["version"], r["digest"]) if r else (latest["version"], latest["digest"])
    _insert_decision(conn, cid, version, dg, "schedule", when, now)
    return r is not None, version


def _reply_ok(reply: str) -> bool:
    return bool(draft._REPLY.fullmatch(reply.strip()))  # SPEC 3.4.3 の返信の検査（draft.checks の reply_ok と同じ式）


def _data_dir_of(conn, data_dir):
    return data_dir or Path(conn.execute("pragma database_list").fetchone()["file"]).parent


def schedule(conn, cid: int, base_version: int, text: str, reply: str, when_str: str, number_fix: int,
             now: datetime, data_dir=None) -> dict:
    """予約と予約の更新。版の追加と予約の判断を 1 回のトランザクションで書く（S15）。"""
    _check_sizes(text, reply, "")
    text, reply = draft.normalize(text), draft.normalize(reply)
    data_dir = _data_dir_of(conn, data_dir)
    when = _from_jst_minute(when_str)
    conn.execute("begin immediate")
    try:
        _guard_live(conn, cid)
        latest = _check_schedule(conn, cid, base_version, text, reply, when, now)
        created, version = _write_schedule(conn, data_dir, latest, cid, text, reply, when, number_fix, now)
        conn.execute("commit")
    except BaseException:
        conn.execute("rollback")
        raise
    return {"created": created, "version": version, "scheduled_at": when_str}



def schedule_bulk(conn, items: list[dict], now: datetime) -> dict:
    """まとめて予約。全部を確かめて全部を書くか、何も書かないか（SPEC 3.5.3）。版は作らない。"""
    if not 1 <= len(items) <= BULK_MAX:
        raise BadInput("1回に40本までしか予約できません")
    if len({it["candidate_id"] for it in items}) != len(items):
        raise BadInput("同じ候補が2回あります")
    s = None
    accepted: list[datetime] = []
    conn.execute("begin immediate")
    try:
        s = get_slots(conn)
        for it in items:
            cid = it["candidate_id"]
            _guard_live(conn, cid)  # 段階 3：最新の受け渡しの行が生きている候補は受けない（取り下げを挟めない。3.3）
            latest = latest_draft(conn, cid)
            if latest is None or latest["version"] != it["base_version"]:
                raise Conflict(R_STALE, cid)
            if "schedule" not in actions_of(conn, cid, now):
                raise Conflict(R_STATE, cid)
            if draft.length(latest["text"]) > draft.MAX_LEN:
                raise Conflict(M.D_OVER_700, cid)
            if _enabled_at(conn) is not None and not _reply_ok(latest["reply"]):
                raise Conflict(M.R_REPLY, cid)
            when = _from_jst_minute(it["scheduled_at"])
            # 同じ要求で先に書いた判断は、同じトランザクションの中で記録から見える（extra に入れると二重に数える）
            reason = _slot_reason(conn, cid, when, now, slots=s)
            if reason:
                raise Conflict(reason, cid)
            _insert_decision(conn, cid, latest["version"], latest["digest"], "schedule", when, now)
            accepted.append(when)
        conn.execute("commit")
    except BaseException:
        conn.execute("rollback")
        raise
    return {"scheduled": len(accepted)}


def decide(conn, cid: int, draft_version: int, action: str, now: datetime) -> dict:
    """予約以外の判断（adopt・unschedule・reject・undo）。"""
    if action not in ("unschedule", "adopt", "reject", "undo"):
        raise Conflict(R_STATE)
    try:
        latest = _begin_checked(conn, cid, draft_version, action, now)
        _guard_live(conn, cid)
        _insert_decision(conn, cid, latest["version"], latest["digest"], action, None, now)
        conn.execute("commit")
    except BaseException:
        conn.execute("rollback")
        raise
    return {"state": state_of(conn, cid)}


# ── 修正の記録・画面の材料 ─────────────────────────────

def edits(conn) -> list[dict]:
    """修正の記録（R7）。author=human の版と、その直前の版の組を新しい順に。"""
    rows = conn.execute(
        "select d.*, p.text as p_text, p.reply as p_reply, c.area, a.title from drafts d"
        " join drafts p on p.candidate_id=d.candidate_id and p.version=d.version-1"
        " join candidates c on c.id=d.candidate_id join articles a on a.url_key=c.url_key"
        " where d.author='human' order by d.id desc").fetchall()
    return [{"candidate_id": r["candidate_id"], "version": r["version"], "created_at": r["created_at"], "area": r["area"],
             "title": r["title"], "via": r["via"], "note": r["note"], "number_fix": r["number_fix"],
             "before": {"text": r["p_text"], "reply": r["p_reply"]}, "after": {"text": r["text"], "reply": r["reply"]}}
            for r in rows]


def _item(conn, cid: int, now: datetime, sched: dict | None = None, slots: dict | None = None, stage3=None) -> dict:
    c = conn.execute("select c.*, a.title, a.source_url, a.sources, a.score from candidates c"
                     " join articles a on a.url_key=c.url_key where c.id=?", (cid,)).fetchone()
    d = latest_draft(conn, cid)
    # 最初の下書き（AI の版）。今の版と中身が違えば「編集済み」の札と「下書きを元に戻す」を出す（2026-12-03 清水さん）
    first = conn.execute("select text, reply from drafts where candidate_id=? order by version limit 1", (cid,)).fetchone()
    edited = bool(d and first and (d["text"], d["reply"]) != (first["text"], first["reply"]))
    st, tag, h = stage3 if stage3 is not None else (state_of(conn, cid), None, None)
    t = scheduled_at(conn, cid)
    kind = None  # 画面が札の色と操作を決める種類（文言は state と tag の値をそのまま出す）
    if stage3 is not None:
        kind = {M.ST_CHECK: "check", M.ST_EXPIRED: "expired", M.ST_DRY_RUN: "dry_run"}.get(st) or \
            {M.TAG_HANDED: "handed", M.TAG_SENDING: "sending", M.TAG_WAITING: "waiting"}.get(tag)
    extra = {} if stage3 is None else {
        "tag": tag, "kind": kind, "handoff_id": h["id"] if h else None, "handoff_state": h["state"] if h else None,
        "external_link": h["external_link"] if h else None}
    return {**extra, "id": cid, "day": c["day"], "area": c["area"], "rank": c["rank"], "title": c["title"],
            "source_url": c["source_url"], "sources": json.loads(c["sources"]), "score": c["score"],
            "state": st, "reason": c["body_reason"] or ({"failed": "失敗", "limit": "上限"}.get(c["draft_status"])
                                                         if st == "下書きなし" else ("作成中" if st == "作成中" else None)),
            "actions": actions_of(conn, cid, now),
            "draft": None if d is None else {"version": d["version"], "text": d["text"], "reply": d["reply"],
                                             "checks": json.loads(d["checks"]), "author": d["author"]},
            "edited": edited, "original": {"text": first["text"], "reply": first["reply"]} if first else None,
            "scheduled_at": jst_minute(_utc(t)) if t else None,
            "default_slot": default_slot(conn, cid, now, sched=sched, slots=slots) if "schedule" in actions_of(conn, cid, now) else None}


POSTED_DAYS = 14  # 投稿済みのタブに出す日数


def _is_manual(conn, cid: int) -> bool:
    return conn.execute("select area from candidates where id=?", (cid,)).fetchone()["area"] == MANUAL_AREA


def day_view(conn, data_dir, day: str, now: datetime, only: str | None = None) -> dict:
    """GET /api/day の一覧（S17・3.6）。候補・採用済み・予約済み・投稿済みの 4 つのタブと、下書きなし。

    候補は未確認と却下（最後に状態が変わってから 7 日）、採用済みは日を問わず全部、予約済みは今より後、
    投稿済みは予約の時刻を過ぎた予約済み（段階 1・2 では出していないが、出した扱いとして並べる）の直近 14 日。
    候補と下書きなしは 1 日分だけ（only。無ければ day）。日はカレンダーで選ぶ（2026-12-02 清水さん「常に 1 日分だけ表示でいいよ」）。
    cal は候補の日ごとの未確認の数と候補の数（カレンダーの札。2026-12-02 清水さん）。
    """
    only = only or day
    enabled = _enabled_at(conn)
    if enabled is not None:
        return _day_view_stage3(conn, only, now, enabled)
    listed, adopted, none = [], [], []
    cal: dict[str, dict] = {}
    for c in conn.execute("select id, day from candidates order by day desc, rank asc, id asc"):
        st = state_of(conn, c["id"])
        n = cal.setdefault(c["day"], {"day": c["day"], "open": 0, "total": 0})
        n["total"] += 1
        n["open"] += st == "未確認"
        if st in ("未確認", "却下") or (st == "作成中" and _is_manual(conn, c["id"])):
            if c["day"] == only:
                listed.append(c["id"])
        elif st == "採用済み":
            adopted.append(c["id"])
        elif st in ("本文なし", "下書きなし", "作成中") and c["day"] == only:
            none.append(c["id"])
    all_sched = _scheduled_all(conn)  # 予約の一覧は 1 回だけ引き、既定の日時の計算で使い回す
    slots = get_slots(conn)
    future = sorted((t, i) for i, t in all_sched.items() if t > now)
    since = now - timedelta(days=POSTED_DAYS)
    past = sorted(((t, i) for i, t in all_sched.items() if since <= t <= now), reverse=True)
    item = lambda i: _item(conn, i, now, sched=all_sched, slots=slots)  # noqa: E731
    posted = []
    for _, i in past:
        it = item(i)
        it["state"] = "投稿済み"
        posted.append(it)
    return {"candidates": [item(i) for i in listed],
            "adopted": [item(i) for i in adopted],
            "scheduled": [item(i) for _, i in future],
            "posted": posted,
            "none": [item(i) for i in none],
            "cal": sorted(cal.values(), key=lambda x: x["day"])}


# ── 段階 3：受け渡しの記録（SPEC_stage3 3.1） ──────────────────

LIVE = ("sending", "handed", "withdrawing", "sent", "unknown", "error")  # 生きている受け渡し（部分一意索引と同じ集合）
HANDOFF_STATES = LIVE + ("withdrawn", "expired", "rejected")
DETAIL_MAX = 500
_HANDOFF_COLS = {"candidate_id", "decision_id", "url_key", "draft_version", "digest", "scheduled_at", "state", "why",
                 "buffer_post_id", "external_link", "sent_at", "readback", "reply_readback", "readback_text",
                 "delay_noticed", "unread_noticed", "reply_missing", "last_checked_at", "detail"}
_MOVE_COLS = _HANDOFF_COLS - {"candidate_id", "decision_id", "url_key", "draft_version", "digest", "scheduled_at", "state"}


class _tx:
    """呼び出し側がトランザクションの中なら何もせず、外なら BEGIN IMMEDIATE から commit までを持つ。"""

    def __init__(self, conn):
        self.conn = conn
        self.own = False

    def __enter__(self):
        if not self.conn.in_transaction:
            self.conn.execute("begin immediate")
            self.own = True
        return self.conn

    def __exit__(self, et, ev, tb):
        if self.own:
            self.conn.execute("rollback" if et else "commit")
        return False


def _cut(detail: str | None) -> str | None:
    """detail は 500 字まで。超えたら古い方（先頭）から削る（SPEC_stage3 3.5）。"""
    return None if detail is None else detail[-DETAIL_MAX:]


def add_handoff(conn, *, now: datetime, **cols) -> int:
    """受け渡しの行を 1 つ書き、handoff_events に (None → state) を足す。同じ url_key の生きている行があれば
    sqlite3.IntegrityError（部分一意索引。P2）。"""
    bad = set(cols) - _HANDOFF_COLS
    if bad or cols.get("state") not in HANDOFF_STATES:
        raise ValueError(f"受け渡しの列か状態が違う: {sorted(bad) or cols.get('state')}")
    cols = {**cols, "detail": _cut(cols.get("detail"))}
    names = sorted(cols)
    conn.execute("savepoint add_handoff")
    try:
        hid = conn.execute(f"insert into handoffs({', '.join(names)}, created_at, updated_at) values"
                           f" ({', '.join('?' for _ in names)}, ?, ?)", [cols[n] for n in names] + [_utc(now), _utc(now)]).lastrowid
        conn.execute("insert into handoff_events(handoff_id, from_state, to_state, at, detail) values (?,?,?,?,?)",
                     (hid, None, cols["state"], _utc(now), cols.get("detail")))
        conn.execute("release add_handoff")
    except BaseException:
        conn.execute("rollback to add_handoff")
        conn.execute("release add_handoff")
        raise
    return hid


def get_handoff(conn, hid: int):
    return conn.execute("select * from handoffs where id=?", (hid,)).fetchone()


def move(conn, hid: int, from_state: str, to_state: str, *, now: datetime, detail: str | None = None, **cols) -> bool:
    """状態を条件にした書き換え（SPEC_stage3 3.1・T4）。今の状態が from_state のときだけ to_state と列を書き、
    handoff_events に 1 行を足して真を返す。違えば何もせず偽。呼び出し側のトランザクションの中でも外でも使える。"""
    if to_state not in HANDOFF_STATES or set(cols) - _MOVE_COLS:
        raise ValueError(f"状態か列が違う: {to_state} {sorted(set(cols) - _MOVE_COLS)}")
    sets = {"state": to_state, "updated_at": _utc(now), **cols}
    if detail is not None:
        sets["detail"] = _cut(detail)
    names = list(sets)
    conn.execute("savepoint move")
    try:
        n = conn.execute(f"update handoffs set {', '.join(f'{k}=?' for k in names)} where id=? and state=?",
                         [sets[k] for k in names] + [hid, from_state]).rowcount
        if n == 1:
            conn.execute("insert into handoff_events(handoff_id, from_state, to_state, at, detail) values (?,?,?,?,?)",
                         (hid, from_state, to_state, _utc(now), sets.get("detail")))
        conn.execute("release move")
    except BaseException:
        conn.execute("rollback to move")
        conn.execute("release move")
        raise
    return n == 1


def set_handoff_cols(conn, hid: int, state: str, *, now: datetime, **cols) -> bool:
    """状態を変えずに列だけを書く（今の状態が state のときだけ）。読み戻しの印・external_link など。"""
    if set(cols) - _MOVE_COLS:
        raise ValueError(sorted(set(cols) - _MOVE_COLS))
    if "detail" in cols:
        cols["detail"] = _cut(cols["detail"])
    names = list(cols) + ["updated_at"]
    vals = list(cols.values()) + [_utc(now)]
    return conn.execute(f"update handoffs set {', '.join(f'{k}=?' for k in names)} where id=? and state=?",
                        vals + [hid, state]).rowcount == 1


def add_reaction(conn, hid: int, kind: str, values: dict, ok: int, now: datetime) -> None:
    conn.execute("insert into reactions(handoff_id, kind, likes, views, bookmarks, fetched_at, ok) values (?,?,?,?,?,?,?)",
                 (hid, kind, values.get("likes"), values.get("views"), values.get("bookmarks"), _utc(now), int(bool(ok))))


_SEND_DEFAULTS = {"send_enabled_at": None, "send_paused": {"paused": False, "reason": "", "at": None},
                  "buffer_ratelimit": None, "readback_strict": False}


def get_send_settings(conn) -> dict:
    """段階 3 の設定（SPEC_stage3 3.1）。無い鍵は既定値。"""
    out = {k: (dict(v) if isinstance(v, dict) else v) for k, v in _SEND_DEFAULTS.items()}
    for r in conn.execute("select key, value from settings where key in (?,?,?,?)", tuple(_SEND_DEFAULTS)):
        out[r["key"]] = json.loads(r["value"])
    return out


def set_setting(conn, key: str, value, now: datetime) -> None:
    if key not in _SEND_DEFAULTS:
        raise ValueError(key)
    conn.execute("insert into settings(key, value, updated_at) values (?, ?, ?) on conflict(key) do update"
                 " set value=excluded.value, updated_at=excluded.updated_at",
                 (key, json.dumps(value, ensure_ascii=False), _utc(now)))


def set_paused(conn, reason: str, now: datetime) -> bool:
    """止める印を書く（SPEC_stage3 3.5）。すでに止めていれば理由と時刻だけを足す。取り下げが済んだかは持たない。
    新しく止めたか理由が増えたら真（通知を出すかの判断に使う）。"""
    with _tx(conn):
        cur = get_send_settings(conn)["send_paused"]
        known = (cur.get("reason") or "").split(" / ") if cur.get("paused") else []
        new = reason not in known
        if known and known != [""]:
            reason = cur["reason"] + (" / " + reason if new else "")
        keep = {"noticed": cur["noticed"]} if cur.get("paused") and not new and cur.get("noticed") else {}
        set_setting(conn, "send_paused", {"paused": True, "reason": reason, "at": cur["at"] if cur.get("paused") and not new else _utc(now), **keep}, now)
    return new



def check_change(conn, cid: int, action: str, *, base_version: int, text: str | None = None, reply: str | None = None,
                 when_str: str | None = None, now: datetime):
    """予約の更新（schedule）と取り消し（unschedule）の検査だけ（SPEC_stage3 3.3 の 1）。何も書かない。
    最新の受け渡しの行が handed で通れば取り下げの材料（dict）を、受け渡しの行が無ければ None を返す。外れたら Conflict。"""
    if action not in ("schedule", "unschedule"):
        raise Conflict(R_STATE)
    d = _last_decision(conn, cid)
    h = _decision_handoff(conn, d["id"]) if d is not None and d["action"] == "schedule" else None
    if h is not None:
        if h["state"] in ("sending", "withdrawing", "unknown", "error", "rejected"):
            raise Conflict(M.R_HANDOFF, cid)
        if h["state"] == "sent":
            raise Conflict(R_STATE, cid)
        if h["state"] == "handed" and _parse(h["scheduled_at"]) - now < LAST_CHANGE:
            raise Conflict(M.R_TEN_MIN, cid)
    if action == "schedule":
        t, r = draft.normalize(text or ""), draft.normalize(reply or "")
        _check_sizes(t, r, "")
        _check_schedule(conn, cid, base_version, t, r, _from_jst_minute(when_str or ""), now)
    else:
        latest = latest_draft(conn, cid)
        if latest is None or latest["version"] != base_version:
            raise Conflict(R_STALE)
        if "unschedule" not in actions_of(conn, cid, now):
            raise Conflict(R_STATE)
    if h is not None and h["state"] == "handed":
        return {"hid": h["id"], "buffer_post_id": h["buffer_post_id"], "decision_id": d["id"], "scheduled_at": h["scheduled_at"]}
    return None


def apply_change(conn, cid: int, action: str, *, base_version: int, text: str | None, reply: str | None,
                 when_str: str | None, number_fix: int, now: datetime, data_dir=None, ref: dict | None = None) -> dict:
    """3.3 の 4 の書き込みだけ（呼び出し側の BEGIN IMMEDIATE の中で呼ぶ）。ref があれば、その行を withdrawing から
    withdrawn（why=update・unschedule）にしてから検査をやり直す。やり直しに落ちたら unschedule の判断を書いて
    {"conflict": 理由} を返す（Buffer の予約は消えたので、採用済みに戻して選び直してもらう）。ref が無くて落ちたら Conflict。"""
    if ref is not None:
        why = "update" if action == "schedule" else "unschedule"
        if not move(conn, ref["hid"], "withdrawing", "withdrawn", now=now, why=why):
            raise Conflict(R_STATE, cid)
    try:
        if action == "schedule":
            t, r = draft.normalize(text or ""), draft.normalize(reply or "")
            when = _from_jst_minute(when_str or "")
            latest = _check_schedule(conn, cid, base_version, t, r, when, now)
            created, version = _write_schedule(conn, _data_dir_of(conn, data_dir), latest, cid, t, r, when, number_fix, now)
            return {"created": created, "version": version, "scheduled_at": when_str}
        latest = latest_draft(conn, cid)
        if latest is None or latest["version"] != base_version or "unschedule" not in actions_of(conn, cid, now):
            raise Conflict(R_STALE if latest is None or latest["version"] != base_version else R_STATE)
        _insert_decision(conn, cid, latest["version"], latest["digest"], "unschedule", None, now)
        return {"state": state_of(conn, cid, now)}
    except Conflict:
        if ref is None:
            raise
        latest = latest_draft(conn, cid)
        _insert_decision(conn, cid, latest["version"], latest["digest"], "unschedule", None, now)
        return {"conflict": M.R_WITHDRAWN_REPICK}


def _entered_adopted(conn, cid: int, st: str, h, t: datetime | None) -> datetime:
    """採用済みのタブに入った時刻。採用・予約の取り消しは最新の判断の時刻、時刻切れは時刻切れにした時刻（無ければ予約の時刻）。"""
    if st == M.ST_EXPIRED:
        if h is not None and h["state"] == "expired":
            return _parse(h["created_at"])
        if t is not None:
            return t
    d = _last_decision(conn, cid)
    return _parse(d["decided_at"]) if d is not None else datetime.min.replace(tzinfo=timezone.utc)


def _day_view_stage3(conn, only: str, now: datetime, enabled: datetime) -> dict:
    """出す機能が有効なときの GET /api/day の一覧（SPEC_stage3 3.4.2）。時刻切れは採用済み、確認が必要と試運転の予約と
    送信待ちは予約済み、出た（sent）予約と有効にする前の時刻を過ぎた予約は投稿済みのタブ。並びは、採用済みは入った時刻、
    投稿済みは出た時刻の新しい順、予約済みは予約の時刻の早い順（2026-12-07 清水さん）。"""
    listed, adopted, none, sched_ids, posted_ids = [], [], [], [], []
    cal: dict[str, dict] = {}
    info = {}
    for c in conn.execute("select id, day from candidates order by day desc, rank asc, id asc"):
        st, tag, h = _state_and_tag(conn, c["id"], now, enabled)
        n = cal.setdefault(c["day"], {"day": c["day"], "open": 0, "total": 0, "posted": 0})
        n["total"] += 1
        n["open"] += st == "未確認"
        t = scheduled_at(conn, c["id"])
        if st == "予約済み" and t is not None and t <= now and tag is None:
            st = "投稿済み"  # 有効にする前の予約で時刻が send_enabled_at 以前（段階 1 のとおり出した扱い）
        if st == "投稿済み" and t is not None:  # カレンダーの投稿済みの数は出た日（日本時間）で数える（2026-12-03 13:33 清水さん）
            k = t.astimezone(JST).date().isoformat()
            cal.setdefault(k, {"day": k, "open": 0, "total": 0, "posted": 0})["posted"] += 1
        info[c["id"]] = (st, tag, h)
        if st in ("未確認", "却下") or (st == "作成中" and _is_manual(conn, c["id"])):
            if c["day"] == only:
                listed.append(c["id"])
        elif st in ("採用済み", M.ST_EXPIRED):
            adopted.append((_entered_adopted(conn, c["id"], st, h, t), c["id"]))
        elif st in ("予約済み", M.ST_CHECK, M.ST_DRY_RUN):
            sched_ids.append((t, c["id"]))
        elif st == "投稿済み":
            if t is not None and now - timedelta(days=POSTED_DAYS) <= t:
                sent = h["sent_at"] if h is not None and h["state"] == "sent" and h["sent_at"] else None
                posted_ids.append((_parse(sent.replace("Z", "+00:00")) if sent else t, c["id"]))
        elif st in ("本文なし", "下書きなし", "作成中") and c["day"] == only:
            none.append(c["id"])
    all_sched = _scheduled_all(conn, now)
    slots = get_slots(conn)

    def item(i):
        it = _item(conn, i, now, sched=all_sched, slots=slots, stage3=info[i])
        if info[i][0] == "投稿済み":
            it["actions"] = []
        return it
    return {"candidates": [item(i) for i in listed],
            "adopted": [item(i) for _, i in sorted(adopted, reverse=True)],
            "scheduled": [item(i) for _, i in sorted(sched_ids)],
            "posted": [item(i) for _, i in sorted(posted_ids, reverse=True)],
            "none": [item(i) for i in none],
            "cal": sorted(cal.values(), key=lambda x: x["day"])}


def mark_paused_notice(conn, name: str) -> bool:
    """止めている間に 1 回だけ出す通知の印を、止める印（send_paused）の中に書く。初めて書いたら真。
    set_paused が新しく止めるときに印ごと書き直すので、止め直した後はまた 1 回出る。取り下げが済んだかは持たない。"""
    with _tx(conn):
        cur = get_send_settings(conn)["send_paused"]
        if not cur.get("paused") or name in (cur.get("noticed") or []):
            return False
        set_setting(conn, "send_paused", {**cur, "noticed": [*(cur.get("noticed") or []), name]}, datetime.now(timezone.utc))
    return True


# ── 投稿の数字（SPEC_analytics 2.3）。書くのは metrics --tick だけ ────────────

METRIC_KINDS = ("1h", "1d", "7d", "29d")  # 古い順
METRIC_COLS = ("impressions", "likes", "reposts", "replies", "bookmarks", "url_clicks", "profile_clicks", "engagements",
               "reply_url_clicks")
_METRICS_SETTINGS = ("metrics_notice", "metrics_last_ok_at")


def add_post_metric(conn, hid: int, kind: str, ok: bool, now: datetime, values: dict | None = None,
                    detail: str | None = None) -> bool:
    """1 行を足す。同じ (handoff_id, kind) がすでにあれば何もせず偽。ok が偽なら数字は null。"""
    if kind not in METRIC_KINDS:
        raise ValueError(kind)
    vals = [((values or {}).get(c) if ok else None) for c in METRIC_COLS]
    cur = conn.execute(
        f"insert or ignore into post_metrics(handoff_id, kind, ok, fetched_at, detail, {', '.join(METRIC_COLS)})"
        f" values (?,?,?,?,?{', ?' * len(METRIC_COLS)})",
        (hid, kind, int(bool(ok)), _utc(now), (detail or None) and detail[:200], *vals))
    return cur.rowcount == 1


def post_metric_kinds(conn, hid: int) -> set:
    return {r["kind"] for r in conn.execute("select kind from post_metrics where handoff_id=?", (hid,))}


def post_metrics_of(conn, hid: int) -> list:
    """その記事の行を古い種類から順に返す（GET /api/metrics の材料）。"""
    rows = {r["kind"]: dict(r) for r in conn.execute("select * from post_metrics where handoff_id=?", (hid,))}
    return [rows[k] for k in METRIC_KINDS if k in rows]


def latest_post_metric(conn, hid: int) -> dict | None:
    """最新の数字：ok=1 の行のうち種類が最も新しいもの。無ければ None。"""
    for r in reversed(post_metrics_of(conn, hid)):
        if r["ok"] == 1:
            return r
    return None


def get_metrics_settings(conn) -> dict:
    out = {k: None for k in _METRICS_SETTINGS}
    for r in conn.execute("select key, value from settings where key in (?,?)", _METRICS_SETTINGS):
        out[r["key"]] = json.loads(r["value"])
    return out


def set_metrics_setting(conn, key: str, value, now: datetime) -> None:
    if key not in _METRICS_SETTINGS:
        raise ValueError(key)
    if value is None:
        conn.execute("delete from settings where key=?", (key,))
        return
    conn.execute("insert into settings(key, value, updated_at) values (?, ?, ?) on conflict(key) do update"
                 " set value=excluded.value, updated_at=excluded.updated_at",
                 (key, json.dumps(value, ensure_ascii=False), _utc(now)))


# ── フォロワー数（SPEC_analytics 7 節）。書くのは metrics --tick だけ。日本時間の日に 1 行 ────────────

def jst_day(now: datetime) -> str:
    return now.astimezone(JST).date().isoformat()


def has_follower_count(conn, day: str) -> bool:
    return conn.execute("select 1 from follower_counts where day=?", (day,)).fetchone() is not None


def add_follower_count(conn, now: datetime, count: int) -> bool:
    """その日（日本時間）の行が無ければ足す。あれば何もせず偽。"""
    if not isinstance(count, int) or isinstance(count, bool) or count < 0:
        raise ValueError("count")
    cur = conn.execute("insert or ignore into follower_counts(day, count, fetched_at) values (?,?,?)",
                       (jst_day(now), count, _utc(now)))
    return cur.rowcount == 1


def follower_counts(conn, since_day: str) -> list:
    """since_day より前の最後の 1 行（増減の起点）と、since_day 以降の行を日の順に返す。"""
    before = conn.execute("select day, count from follower_counts where day<? order by day desc limit 1", (since_day,)).fetchone()
    rows = conn.execute("select day, count from follower_counts where day>=? order by day", (since_day,)).fetchall()
    return ([dict(before)] if before else []) + [dict(r) for r in rows]


# ── 通知（SPEC_notify）。端末の登録と、送った通知の記録 ────────────

def add_push_sub(conn, endpoint: str, p256dh: str, auth: str, now: datetime) -> None:
    conn.execute("insert into push_subs(endpoint, p256dh, auth, created_at) values (?,?,?,?) on conflict(endpoint) do update"
                 " set p256dh=excluded.p256dh, auth=excluded.auth", (endpoint, p256dh, auth, _utc(now)))


def remove_push_sub(conn, endpoint: str) -> None:
    conn.execute("delete from push_subs where endpoint=?", (endpoint,))


def push_subs(conn) -> list:
    return [dict(r) for r in conn.execute("select endpoint, p256dh, auth from push_subs order by id")]


def claim_push(conn, kind: str, key: str, now: datetime) -> bool:
    """同じ (kind, key) の通知を 2 回送らないよう、送る前に印を取る。取れたら真。"""
    cur = conn.execute("insert or ignore into push_sent(kind, key, sent_at) values (?,?,?)", (kind, key, _utc(now)))
    return cur.rowcount == 1


def set_push_result(conn, kind: str, key: str, result: str) -> None:
    conn.execute("update push_sent set result=? where kind=? and key=?", (result[:200], kind, key))


# ── 巡回サイト管理（SPEC_oss 2 節） ──────────────────────────────────────────

def seed_sources(conn, entries: list[dict], now: datetime) -> int:
    """sources テーブルが空のときだけ config/sources.json の初期定義を取り込む。"""
    if conn.execute("select 1 from sources limit 1").fetchone():
        return 0
    ts = _utc(now)
    added = 0
    for e in entries:
        sid = str(e.get("id") or "").strip()
        furl = str(e.get("url") or e.get("feed_url") or "").strip()
        if not sid or not furl:
            continue
        cur = conn.execute(
            "insert or ignore into sources(id, name, site_url, feed_url, kind, window, min_score, enabled, created_at, updated_at)"
            " values (?,?,?,?,?,?,?,1,?,?)",
            (sid, str(e.get("name") or sid), str(e.get("site_url") or furl), furl,
             str(e.get("kind") or "feed"), str(e.get("window") or "prev_day"), e.get("min_score"), ts, ts),
        )
        added += cur.rowcount
    return added


def list_sources(conn, *, enabled_only: bool = False) -> list[dict]:
    sql = "select * from sources" + (" where enabled=1" if enabled_only else "") + " order by created_at asc, id asc"
    out = []
    for r in conn.execute(sql).fetchall():
        d = dict(r)
        d["enabled"] = bool(d["enabled"])
        d["url"] = d["feed_url"]  # sources.py / run.py 互換
        out.append(d)
    return out


def add_source(conn, *, id: str, name: str, site_url: str, feed_url: str, kind: str = "feed",
               window: str = "prev_day", min_score: int | None = None, now: datetime) -> dict:
    if conn.execute("select 1 from sources where feed_url=?", (feed_url,)).fetchone():
        raise Conflict("このサイトはすでに登録されています")
    ts = _utc(now)
    conn.execute(
        "insert into sources(id, name, site_url, feed_url, kind, window, min_score, enabled, created_at, updated_at)"
        " values (?,?,?,?,?,?,?,1,?,?)",
        (id, name[:120], site_url, feed_url, kind, window, min_score, ts, ts),
    )
    row = conn.execute("select * from sources where id=?", (id,)).fetchone()
    d = dict(row)
    d["enabled"] = bool(d["enabled"])
    d["url"] = d["feed_url"]
    return d


def toggle_source(conn, source_id: str, enabled: bool, now: datetime) -> dict:
    ts = _utc(now)
    cur = conn.execute("update sources set enabled=?, updated_at=? where id=?", (1 if enabled else 0, ts, source_id))
    if cur.rowcount == 0:
        raise Conflict("指定されたサイトが見つかりません")
    row = conn.execute("select * from sources where id=?", (source_id,)).fetchone()
    d = dict(row)
    d["enabled"] = bool(d["enabled"])
    d["url"] = d["feed_url"]
    return d


def remove_source(conn, source_id: str) -> bool:
    cur = conn.execute("delete from sources where id=?", (source_id,))
    return cur.rowcount > 0


def record_source_fetch(conn, source_id: str, *, status: str, count: int | None, error: str | None,
                        now: datetime) -> None:
    ts = _utc(now)
    conn.execute(
        "update sources set last_status=?, last_count=?, last_error=?, last_fetched_at=?, updated_at=? where id=?",
        (status, count, (error[:200] if error else None), ts, ts, source_id),
    )
