"""段階 3：予約した投稿を Buffer へ渡す（SPEC_stage3 3.2〜3.6）。

store（記録と状態）と buffer（Buffer の呼び出し）を使う。本物の Buffer・fxTwitter・通知・時計は引数で受け、
__main__.py だけが本物を詰める。Buffer を変える操作（渡す・取り下げる）は data/send.lock の中で行う（T4）。
"""
import fcntl
import sqlite3
import json
import re
import signal
import threading
import time as time_mod
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

from x_curator import buffer, draft, store
from x_curator import messages as M

TICK_LIMIT_S = 480          # 1 回の tick の打ち切り（3.2）
SEND_LOCK_WAIT_S = 30       # data/send.lock を待つ秒（T4）
HAND_AHEAD = timedelta(hours=24)
EXPIRE_BEFORE = timedelta(minutes=5)
MAX_PER_TICK = 9
DELAY = timedelta(minutes=30)
UNREAD = timedelta(minutes=60)
SLOW_READ = timedelta(hours=3)
REPLY_WAIT = timedelta(hours=24)
RL_MIN_TO_HAND = 20          # どれかの窓の残りがこれ未満なら渡さない（3.2 の 6）
RL_MIN_FOR_UNKNOWN = 300     # 30 日の窓の残りがこれ未満なら unknown の行を読まない（3.4.3）
RL_STALE = timedelta(hours=24)


def _elapsed_clock() -> float:
    """tick の中で経った秒を測る時計（試験で差し替える）。"""
    return time_mod.monotonic()


class TickTimeout(BaseException):
    """8 分の打ち切り。buffer.call が送り手の Exception を握るので、BaseException にして握られないようにする。"""


class Locked(Exception):
    """排他を取れなかった。"""


# ── 排他 ────────────────────────────────────────────

@contextmanager
def flock(path: Path, wait_s: float):
    """fcntl.flock の排他。wait_s 秒待って取れなければ Locked（0 なら待たない）。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    f = open(path, "a")
    try:
        deadline = time_mod.monotonic() + wait_s
        while True:
            try:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time_mod.monotonic() >= deadline:
                    raise Locked(path.name)
                time_mod.sleep(0.05)
        try:
            yield
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)
    finally:
        f.close()


# ── 共通の部品 ──────────────────────────────────────

def _conn(data_dir):
    return store.open_db(Path(data_dir) / "state.sqlite")


def _utc(dt):
    return store._utc(dt)


def _p(s):
    return datetime.fromisoformat(s.replace("Z", "+00:00")) if isinstance(s, str) else s


def pause(conn, reason: str, now: datetime, notifier=None, left: bool = False) -> None:
    """止める印を書く（SPEC_stage3 3.5）。取り下げは withdraw_once が行う。通知は、新しく止めたか理由が増えたときだけ
    （キーが無い間に 10 分おきに同じ通知を出さない）。left は取り下げができない（キーが無い・使えない）とき。"""
    if store.set_paused(conn, reason, now) and notifier:
        notifier(_paused_text(reason, left))


def _paused_text(reason: str, left: bool = False) -> str:
    return M.N_PAUSED.format(reason=reason) + ("。" + M.N_LEFT_IN_BUFFER if left else "")


def _move_and_pause(conn, hid, frm, to, reason, now, notifier, **cols) -> bool:
    """行の状態の変更と止める印を 1 つのトランザクションで書く（3.1）。"""
    with store._tx(conn):
        ok = store.move(conn, hid, frm, to, now=now, **cols)
        new = store.set_paused(conn, reason, now) if ok else False
    if new and notifier:
        notifier(_paused_text(reason))
    return ok


def _append(detail: str | None, more: str) -> str:
    if detail and detail.endswith(more):
        return detail  # 同じ文を続けて足さない（毎回の取り下げの失敗で原因の文が押し出されないように。交差審査 Claude F6）
    return (detail + " / " + more) if detail else more


_URL_HEAD = re.compile(r"https?://(\S+?)/?(?=\s|$)")
_URL_ANY = re.compile(r"https?://")


def same_readback(posted: str, version: str) -> bool:
    """X に出た本文（fxTwitter の text）と予約した版の照合（3.4.3・K4）。改行と前後の空白をそろえ、URL の http(s):// と
    末尾の / を外して比べる。fxTwitter の text は本文の URL を X が補った元の形（http(s):// 付き・末尾の / 付き）で返し、
    本文に書いた裸のドメイン（claude.ai）にも頭が付くため（2026-12-02 に公開の投稿 3 件で確かめた）。語の途中の
    ドメイン（utm_source=chatgpt.com&...）にも頭が付くので、残った http(s):// も外す（2026-12-06 の handoff 54）。"""
    f = lambda s: _URL_ANY.sub("", _URL_HEAD.sub(r"\1", buffer.norm_text(s)))  # noqa: E731
    return f(posted) == f(version)


def _status_id(link: str | None) -> str | None:
    m = re.search(r"/status/(\d+)", link or "")
    return m.group(1) if m else None


def _read_settings_file(data_dir) -> dict | None:
    p = Path(data_dir) / "buffer.json"
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(d, dict) or not d.get("organization_id") or not d.get("channel_id"):
        return None
    return d


class _Buffer:
    """1 回の実行の Buffer の呼び出し口。応答の回数の見出しを settings の buffer_ratelimit に書く（3.4.3）。"""

    def __init__(self, conn, call_buffer, key, now):
        self.conn, self.now = conn, now
        self.unauthorized = False
        self.call_buffer, self.key = call_buffer, key

    def __call__(self, q, v):
        r = self.call_buffer(q, v, key=self.key)
        if r.kind == "unauthorized":
            self.unauthorized = True
        if r.ratelimit:
            try:  # 回数の記録は補助の値。書けなくても応答を返す（createPost の結果を失わない。交差審査 Claude F9）
                store.set_setting(self.conn, "buffer_ratelimit", {"at": _utc(self.now), "windows": r.ratelimit}, self.now)
            except sqlite3.Error:
                pass
        return r


def _ratelimit_low_for_unknown(conn, now) -> bool:
    rl = store.get_send_settings(conn)["buffer_ratelimit"]
    if not rl or now - _p(rl["at"]) > RL_STALE:
        return False  # 値が無いか古ければ読む（安全な側）
    w = (rl.get("windows") or {}).get("30d")
    return bool(w) and w.get("remaining", RL_MIN_FOR_UNKNOWN) < RL_MIN_FOR_UNKNOWN


# ── 範囲（運用の日と月） ──────────────────────────────

def _day_range(conn, when: datetime):
    s = store.get_slots(conn)
    d = store.op_day(when, s["start"])
    start = datetime(d.year, d.month, d.day, tzinfo=store.JST) + timedelta(hours=s["start"])
    return start, start + timedelta(days=1)


def _known_ids(conn) -> set:
    return {r[0] for r in conn.execute("select buffer_post_id from handoffs where buffer_post_id is not null")}


# ── 渡す対象（3.2 の 7） ──────────────────────────────

def _targets(conn, now: datetime, limit: int | None = MAX_PER_TICK) -> list[dict]:
    enabled = store._enabled_at(conn)
    out = []
    for cid, t in store._scheduled_all(conn, now).items():
        if not (now + EXPIRE_BEFORE < t <= now + HAND_AHEAD):
            continue
        st, tag, h = store._state_and_tag(conn, cid, now, enabled)
        if st != "予約済み" or tag is not None:
            continue
        if h is not None and not (h["state"] == "withdrawn" and h["why"] in ("pause", "retry")):
            continue
        d = store._last_decision(conn, cid)
        if store._parse(d["decided_at"]) <= enabled:
            continue
        url_key = conn.execute("select url_key from candidates where id=?", (cid,)).fetchone()["url_key"]
        if conn.execute(f"select 1 from handoffs where url_key=? and state in ({','.join('?' * len(store.LIVE))})",
                        (url_key, *store.LIVE)).fetchone():
            continue
        out.append({"cid": cid, "decision_id": d["id"], "scheduled_at": t, "url_key": url_key})
    out.sort(key=lambda x: (x["scheduled_at"], x["cid"]))
    return out[:limit] if limit else out


def _still_target(conn, tg: dict, now: datetime) -> bool:
    """7 の条件をもう一度満たし、候補の最新の schedule の判断の id が選んだときと同じ（8 の 2）。"""
    return any(x["cid"] == tg["cid"] and x["decision_id"] == tg["decision_id"] for x in _targets(conn, now, limit=None))


# ── 読み戻し（3.4.3）と反応 ─────────────────────────────

def _readback(conn, bc: _Buffer, fetch_fx, notifier, now: datetime) -> None:
    low = _ratelimit_low_for_unknown(conn, now)
    rows = conn.execute("select * from handoffs where (state='handed' and scheduled_at <= ?)"
                        " or (state='unknown' and buffer_post_id is not null) order by id", (_utc(now),)).fetchall()
    for h in rows:
        t = store._parse(h["scheduled_at"])
        fresh = h["state"] == "handed" and now - t <= DELAY
        if h["state"] == "unknown" and low:
            continue
        if not fresh and h["last_checked_at"] and now - store._parse(h["last_checked_at"]) < SLOW_READ:
            continue
        r = buffer.get_post(bc, h["buffer_post_id"])
        if r["result"] != "unreadable":  # 読めたときだけ（読めない間は毎回やり直し、60 分の通知に届くように）
            store.set_handoff_cols(conn, h["id"], h["state"], now=now, last_checked_at=_utc(now))
        _guarded(conn, h, notifier, now, lambda: _apply_read(conn, h, r, notifier, now))
    for h in conn.execute("select * from handoffs where state='sent' and (readback='pending' or reply_readback='pending')"
                          " order by id").fetchall():
        _guarded(conn, h, notifier, now, lambda: _fx_check(conn, h, fetch_fx, notifier, now))
    for h in conn.execute("select * from handoffs where state='sent' and external_link is not null and sent_at is not null"
                          " order by id").fetchall():
        _guarded(conn, h, notifier, now, lambda: _reactions(conn, h, fetch_fx, now))


def _guarded(conn, h, notifier, now, fn) -> None:
    """読み戻しの 1 行の処理。想定外の形（壊れた時刻・型の違う値）で例外が出ても、その行の detail に残して次へ進む
    （1 行のために取り下げ・時刻切れ・渡すが毎回止まらないように。交差審査 Claude F2）。通知は detail に新しく足したときだけ。"""
    try:
        if conn.in_transaction:
            conn.execute("rollback")
        fn()
    except (ValueError, TypeError, KeyError, AttributeError) as e:
        if conn.in_transaction:
            conn.execute("rollback")
        note = M.D_ROW_FAILED.format(kind=type(e).__name__)
        cur = store.get_handoff(conn, h["id"])
        if not (cur["detail"] or "").endswith(note):
            store.set_handoff_cols(conn, h["id"], cur["state"], now=now, detail=_append(cur["detail"], note))
            notifier(M.N_ROW_FAILED)


def _reactions(conn, h, fetch_fx, now) -> None:
    """24 時間後と 7 日後の反応（3.4.3）。取れなければ ok=0 で書き、やり直さない。"""
    for kind, after in (("24h", timedelta(hours=24)), ("7d", timedelta(days=7))):
        if now >= store._parse(h["sent_at"]) + after and not conn.execute(
                "select 1 from reactions where handoff_id=? and kind=?", (h["id"], kind)).fetchone():
            code, body = _fx(fetch_fx, h["external_link"])
            tw = (body or {}).get("tweet") if code == 200 else None
            store.add_reaction(conn, h["id"], kind, tw or {}, ok=1 if tw else 0, now=now)


def _fx(fetch_fx, link):
    sid = _status_id(link)
    if not sid:
        return None, None
    try:
        code, body = fetch_fx(sid)
    except Exception:  # 取れなければ pending のまま（「投稿が無い」とは見なさない。3.4.3）
        return None, None
    if not isinstance(body, dict) or not isinstance(body.get("tweet"), (dict, type(None))):
        return code, None  # 形の違う応答は取れなかったのと同じに扱う（交差審査 Kimi F3）
    return code, body


def _apply_read(conn, h, r, notifier, now) -> None:
    hid, st = h["id"], h["state"]
    t = store._parse(h["scheduled_at"])
    if r["result"] == "unreadable":
        if r["kind"] == "unauthorized":
            pause(conn, M.P_BAD_KEY, now, notifier, left=True)
        elif st == "handed" and now - t > UNREAD and not h["unread_noticed"]:
            store.set_handoff_cols(conn, hid, st, now=now, unread_noticed=1)
            notifier(M.N_UNREAD)
        return
    p = r["post"] or {}
    status = p.get("status") if r["result"] == "ok" else "not_found"
    link, sent_at = p.get("externalLink"), p.get("sentAt")
    if status == "sent":
        sent_at = sent_at or _utc(now)  # Buffer が sentAt を返さなければ、出たと初めて読んだ時刻を起点にする（交差審査 Kimi F4）
        if st == "handed":
            if link:
                store.move(conn, hid, "handed", "sent", now=now, external_link=link, sent_at=sent_at,
                           readback="pending", reply_readback="pending")
            else:
                store.move(conn, hid, "handed", "sent", now=now, sent_at=sent_at, readback="unavailable",
                           reply_readback="unavailable")
        else:
            # unknown の行は、空の列だけを埋める（記録済みの出た形跡を null や後の値で消さない。交差審査 Kimi F1）
            cols = {k: v for k, v in (("sent_at", sent_at), ("external_link", link)) if v and not h[k]}
            if cols:
                store.set_handoff_cols(conn, hid, st, now=now, **cols)
        return
    if status in ("scheduled", "sending"):
        if now - t > DELAY and not h["delay_noticed"]:
            store.set_handoff_cols(conn, hid, st, now=now, delay_noticed=1)
            notifier(M.N_DELAY)
        return
    if status == "error":
        msg = p.get("error") or "error"
        cols = {k: v for k, v in (("external_link", link), ("sent_at", sent_at)) if v}
        if st == "handed":
            _move_and_pause(conn, hid, "handed", "error", M.P_ERROR, now, notifier, detail=_append(h["detail"], msg), **cols)
        else:
            store.set_handoff_cols(conn, hid, st, now=now, detail=_append(h["detail"], msg), **cols)
        return
    # draft・needs_approval・見つからない
    if st == "handed":
        _move_and_pause(conn, hid, "handed", "unknown", M.P_NOT_SCHEDULED, now, notifier,
                        detail=_append(h["detail"], M.D_BUFFER_STATE.format(status=status)))


def _fx_check(conn, h, fetch_fx, notifier, now) -> None:
    code, body = _fx(fetch_fx, h["external_link"])
    tw = (body or {}).get("tweet") if code == 200 else None
    over = h["sent_at"] is not None and now - store._parse(h["sent_at"]) >= REPLY_WAIT
    cols = {}
    if tw is not None:
        if h["readback"] == "pending":
            want = store.get_send_settings(conn)
            text = tw.get("text") or ""
            v = conn.execute("select text from drafts where candidate_id=? and version=?",
                             (h["candidate_id"], h["draft_version"])).fetchone()
            if same_readback(text, v["text"]):
                cols["readback"] = "match"
            else:
                cols.update(readback="mismatch", readback_text=text)
                if want["readback_strict"]:
                    with store._tx(conn):  # 不一致の記録と止める印を同じトランザクションで（片方だけ残ると次は照合しない）
                        store.set_handoff_cols(conn, h["id"], "sent", now=now, **cols)
                        new = store.set_paused(conn, M.P_MISMATCH, now)
                    if new:
                        notifier(_paused_text(M.P_MISMATCH))
                    cols = {}
                else:
                    notifier(M.N_MISMATCH)
        if h["reply_readback"] == "pending":
            if (tw.get("replies") or 0) >= 1:
                cols["reply_readback"] = "unavailable"
            elif over:
                cols.update(reply_readback="unavailable", reply_missing=1)
                notifier(M.N_REPLY_MISSING)
    elif over:
        if h["readback"] == "pending":
            cols["readback"] = "unavailable"
        if h["reply_readback"] == "pending":
            cols.update(reply_readback="unavailable", reply_missing=0)
    if cols:
        store.set_handoff_cols(conn, h["id"], "sent", now=now, **cols)


# ── 時刻切れ（3.4.4） ────────────────────────────────

def _expire(conn, notifier, now: datetime) -> int:
    enabled = store._enabled_at(conn)
    n = 0
    for c in conn.execute("select id, url_key from candidates").fetchall():
        st, tag, h = store._state_and_tag(conn, c["id"], now, enabled)
        d = store._last_decision(conn, c["id"])
        if d is None or d["action"] != "schedule":
            continue
        t = store._parse(d["scheduled_at"])
        due = st == M.ST_EXPIRED and not (h is not None and h["state"] == "expired")
        soon = (st == "予約済み" and tag is None and t - now < EXPIRE_BEFORE and t > now
                and store._parse(d["decided_at"]) > enabled
                and (h is None or (h["state"] == "withdrawn" and h["why"] in ("pause", "retry"))))
        if not (due or soon):
            continue
        if conn.execute("select 1 from handoffs where decision_id=? and state='expired'", (d["id"],)).fetchone():
            continue
        v = store.latest_draft(conn, c["id"])
        try:
            store.add_handoff(conn, now=now, candidate_id=c["id"], decision_id=d["id"], url_key=c["url_key"],
                              draft_version=v["version"], digest=v["digest"], scheduled_at=d["scheduled_at"], state="expired")
        except Exception as e:  # 同じ判断の expired は索引で 1 回だけ
            if "UNIQUE" not in str(e):
                raise
            continue
        n += 1
    if n:
        notifier(M.N_EXPIRED)
    return n


# ── 取り下げ（3.5） ────────────────────────────────

WINDOW = timedelta(hours=48)
DELETABLE = ("scheduled", "draft", "needs_approval", "error")   # これから出うる（3.5・3.6）
SAFE = ("scheduled", "draft", "needs_approval")                  # W3 で消してよい


def _traced(p: dict) -> bool:
    """出た形跡（3.5 の定義）：状態が sent・sending か、状態にかかわらず externalLink か sentAt を持つ。"""
    return p.get("status") in ("sent", "sending") or bool(p.get("externalLink")) or bool(p.get("sentAt"))


def _version_text(conn, h) -> str | None:
    r = conn.execute("select text from drafts where candidate_id=? and version=?", (h["candidate_id"], h["draft_version"])).fetchone()
    return r["text"] if r else None


def _related(conn, h, posts: list[dict], bc) -> tuple[dict | None, list[dict], bool]:
    """(自分の投稿, ほかの関係する投稿, 読めたか)。自分の投稿が posts に無ければ id で読む（見つからなければ None）。"""
    own = None
    if h["buffer_post_id"]:
        own = next((p for p in posts if p["id"] == h["buffer_post_id"]), None)
        if own is None:
            r = buffer.get_post(bc, h["buffer_post_id"])
            if r["result"] == "unreadable":
                return None, [], False
            own = r["post"] if r["result"] == "ok" else None
    t = store._parse(h["scheduled_at"])
    vt = _version_text(conn, h)
    want = buffer.norm_text(vt) if vt is not None else None
    others = [p for p in posts if want is not None and p["id"] != h["buffer_post_id"] and abs(_p(p["dueAt"]) - t) <= WINDOW
              and buffer.norm_text(p.get("text") or "") == want]
    return own, others, True


def _keep_traces(conn, h, items: list[dict], now) -> None:
    """消す前に、出た形跡（externalLink・sentAt）を行の列に残す（空のときだけ）。detail にも追記する。"""
    link = next((p.get("externalLink") for p in items if p.get("externalLink")), None)
    sent_at = next((p.get("sentAt") for p in items if p.get("sentAt")), None)
    cols = {}
    if link and not h["external_link"]:
        cols["external_link"] = link
    if sent_at and not h["sent_at"]:
        cols["sent_at"] = sent_at
    if cols:
        cols["detail"] = _append(h["detail"], M.D_TRACE.format(what=link or sent_at))
        store.set_handoff_cols(conn, h["id"], h["state"], now=now, **cols)


def _delete_all(bc, items: list[dict]) -> bool:
    ok = True
    for p in items:
        if p.get("status") in DELETABLE:
            ok = buffer.delete_post(bc, p["id"])["result"] == "ok" and ok
    return ok


def withdraw_once(conn, now: datetime, bc, org_id: str, channel_id: str, notifier) -> str:
    """止めている間の取り下げの 1 回（SPEC_stage3 3.5 の表 W1〜W5）。send.lock を持って呼ぶ。保存する値を持たず、
    その時点の行と Buffer の状態だけから対象を導く（冪等）。返り値は not_paused・nothing・unreadable・done。"""
    paused = store.get_send_settings(conn)["send_paused"]
    if not paused["paused"]:
        return "not_paused"
    rows = conn.execute("select * from handoffs where state='handed' or (state in ('unknown','error') and scheduled_at > ?)"
                        " order by scheduled_at, id", (_utc(now - WINDOW),)).fetchall()
    if not rows:
        return "nothing"
    ts = [store._parse(h["scheduled_at"]) for h in rows]
    lp = buffer.list_posts(bc, organization_id=org_id, channel_id=channel_id, start=min(ts) - WINDOW,
                           end=max(ts) + WINDOW + timedelta(seconds=1))
    if lp["result"] != "ok":
        at = _p(paused.get("at")) if paused.get("at") else None
        if at and now - at >= timedelta(minutes=30) and store.mark_paused_notice(conn, "posts_unread"):
            notifier(M.N_CANT_READ_POSTS)  # 止めてから 30 分を過ぎた最初の失敗だけ（止め直すと印は消える）
        return "unreadable"
    for h0 in rows:
        h = store.get_handoff(conn, h0["id"])
        if h["state"] != h0["state"]:
            continue  # ほかの処理が先に変えた。止めている限り次の回に導き直される
        own, others, ok = _related(conn, h, lp["posts"], bc)
        if not ok:
            return "unreadable"
        items = ([own] if own else []) + others
        _keep_traces(conn, h, items, now)
        h = store.get_handoff(conn, h["id"])
        t = store._parse(h["scheduled_at"])
        if h["state"] in ("unknown", "error"):  # W5
            if not _delete_all(bc, items):
                store.set_handoff_cols(conn, h["id"], h["state"], now=now, detail=_append(h["detail"], M.D_WITHDRAW_FAILED))
            continue
        past = t <= now
        if past and own and not others and own.get("status") == "sent":  # W1
            _apply_read(conn, h, {"result": "ok", "post": own, "kind": "ok"}, notifier, now)
            continue
        if past and own and not others and own.get("status") == "sending":  # W2
            continue
        w3 = (not past and own is not None and all(p.get("status") in SAFE and not p.get("externalLink") and not p.get("sentAt")
                                                     for p in items))
        if not store.move(conn, h["id"], "handed", "withdrawing", now=now):
            continue
        all_ok = _delete_all(bc, items)
        errs = [p.get("error") for p in items if p.get("status") == "error" and p.get("error")]
        if w3 and all_ok:
            store.move(conn, h["id"], "withdrawing", "withdrawn", now=now, why="pause")
        else:
            note = M.D_WITHDRAWN_CHECK if all_ok else M.D_WITHDRAW_FAILED
            for e in errs:  # W4 で Buffer の error の文を残す（PLAN 5b の m3）
                note = _append(note, M.D_BUFFER_ERROR.format(message=e))
            first = (paused["reason"] or M.P_MANUAL).split(" / ")[0]  # 既にある理由を渡す（全文を渡すと重なる。交差審査 Claude F4）
            _move_and_pause(conn, h["id"], "withdrawing", "unknown", first, now, None,
                            detail=_append(store.get_handoff(conn, h["id"])["detail"], note))
    return "done"


def open_buffer(conn, data_dir, call_buffer, key_path, now):
    """(呼び出し口, 組織の id, チャンネルの id)。キーか buffer.json が読めなければ None。"""
    cfg = _read_settings_file(data_dir)
    try:
        key = buffer.read_key(key_path)
    except buffer.KeyFileError:
        return None
    if cfg is None:
        return None
    return _Buffer(conn, call_buffer, key, now), cfg["organization_id"], cfg["channel_id"]


def pause_and_withdraw(*, data_dir, now, reason, call_buffer, key_path, notifier, wait_s=SEND_LOCK_WAIT_S) -> dict:
    """確認画面の「投稿を止める」と send --pause（3.5）。印を書き、send.lock が取れれば取り下げを 1 回行う。"""
    data_dir = Path(data_dir)
    conn = _conn(data_dir)
    try:
        pause(conn, reason, now, notifier)
        try:
            with flock(data_dir / "send.lock", wait_s):
                ob = open_buffer(conn, data_dir, call_buffer, key_path, now)
                if ob is None:
                    notifier(_paused_text(reason, left=True))
                    return {"paused": True, "withdraw": "no_settings"}
                return {"paused": True, "withdraw": withdraw_once(conn, now, ob[0], ob[1], ob[2], notifier)}
        except Locked:
            return {"paused": True, "withdraw": "locked"}
    finally:
        conn.close()


def check_count(conn, now) -> int:
    """確認が必要の候補の数（3.4.2）。"""
    return sum(1 for c in conn.execute("select id from candidates") if store.state_of(conn, c["id"], now) == M.ST_CHECK)


def resume(conn, now: datetime) -> dict:
    """再開（確認画面だけ。3.5）。確認が必要が残れば Conflict。確かめと書き込みは 1 つのトランザクション。"""
    with store._tx(conn):
        if check_count(conn, now):
            raise store.Conflict(M.R_CHECK_LEFT)
        store.set_setting(conn, "send_paused", {"paused": False, "reason": "", "at": None}, now)
    return {"paused": False}


class EnableError(Exception):
    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason


def check_account(bc) -> dict:
    """チャンネルがアカウント全体で X の 1 つだけかを確かめ、{organization_id, channel_id, limits} を返す（3.9）。"""
    r = buffer.account_channels(bc)
    if r["result"] != "ok":
        raise EnableError(M.P_BAD_KEY if r["result"] == "unauthorized" else M.R_UNREADABLE)
    chans = [(o, c) for o in r["organizations"] for c in o["channels"]]
    if len(chans) != 1 or chans[0][1].get("service") != "twitter":
        raise EnableError(M.E_CHANNELS)
    o, c = chans[0]
    return {"organization_id": o["id"], "channel_id": c["id"], "limits": o.get("limits") or {}}


def enable(conn, now: datetime, bc) -> dict:
    """send --enable（3.5・3.9）。2 回目は何もしない。チャンネルと組織の上限を確かめてから send_enabled_at を書き、
    今より後の予約済みの候補（試運転の予約になる）を返す。"""
    if store.get_send_settings(conn)["send_enabled_at"]:
        return {"already": True, "dry_run": []}
    acc = check_account(bc)
    for k in ("scheduledThreadsPerChannel", "scheduledPosts"):
        v = acc["limits"].get(k)
        if v is not None and v < 9:  # null は上限なし
            raise EnableError(M.P_PLAN_LIMIT)
    future = sorted((t, c) for c, t in store._scheduled_all(conn, now).items() if t > now)
    store.set_setting(conn, "send_enabled_at", _utc(now), now)
    return {"already": False, "dry_run": [{"candidate_id": c, "scheduled_at": store.jst_minute(_utc(t))} for t, c in future]}


# ── 予約の更新と取り消し（3.3） ──────────────────────────

def change(conn, cid: int, action: str, *, base_version: int, text=None, reply=None, when_str=None, number_fix=0,
           now: datetime, data_dir, call_buffer, key_path, notifier, wait_s=SEND_LOCK_WAIT_S) -> dict:
    """出す機能が有効な間の予約の更新（schedule）と取り消し（unschedule）。渡した予約は Buffer から取り下げてから書く。"""
    data_dir = Path(data_dir)
    conn.execute("begin immediate")
    try:
        ref = store.check_change(conn, cid, action, base_version=base_version, text=text, reply=reply, when_str=when_str, now=now)
        if ref is None:
            res = store.apply_change(conn, cid, action, base_version=base_version, text=text, reply=reply, when_str=when_str,
                                     number_fix=number_fix, now=now, data_dir=data_dir, ref=None)
            conn.execute("commit")
            return res
        conn.execute("rollback")
    except BaseException:
        if conn.in_transaction:
            conn.execute("rollback")
        raise
    try:
        with flock(data_dir / "send.lock", wait_s):
            ob = open_buffer(conn, data_dir, call_buffer, key_path, now)
            _withdraw_handed(conn, ref["hid"], ob[0] if ob else None, cid, now, notifier)
            conn.execute("begin immediate")
            try:
                res = store.apply_change(conn, cid, action, base_version=base_version, text=text, reply=reply,
                                         when_str=when_str, number_fix=number_fix, now=now, data_dir=data_dir, ref=ref)
                conn.execute("commit")
            except BaseException:
                conn.execute("rollback")
                raise
            if "conflict" in res:
                raise store.Conflict(res["conflict"], cid)
            return res
    except Locked:
        raise store.Conflict(M.R_BUSY, cid)


def _withdraw_handed(conn, hid: int, bc, cid: int, now: datetime, notifier) -> None:
    """渡した予約を Buffer から取り下げ、行を withdrawing にする（3.3 の 2〜3）。send.lock の中で呼ぶ。外れたら Conflict。"""
    h = store.get_handoff(conn, hid)
    if h["state"] != "handed":
        raise store.Conflict(store.R_STATE, cid)
    r = buffer.get_post(bc, h["buffer_post_id"]) if bc else {"result": "unreadable", "post": None, "kind": "no_key"}
    if r["result"] != "ok" or (r["post"] or {}).get("status") != "scheduled":
        _move_and_pause(conn, h["id"], "handed", "unknown", M.R_WITHDRAW_FAILED, now, notifier,
                        detail=_append(h["detail"], M.D_BEFORE_CANCEL.format(result=r["result"], status=(r["post"] or {}).get("status"))))
        raise store.Conflict(M.R_WITHDRAW_FAILED, cid)
    if not store.move(conn, h["id"], "handed", "withdrawing", now=now):
        raise store.Conflict(store.R_STATE, cid)
    if buffer.delete_post(bc, h["buffer_post_id"])["result"] != "ok":
        _move_and_pause(conn, h["id"], "withdrawing", "unknown", M.R_WITHDRAW_UNKNOWN, now, notifier,
                        detail=_append(h["detail"], M.D_DELETE_UNCLEAR))
        raise store.Conflict(M.R_WITHDRAW_UNKNOWN, cid)


# ── 今すぐ投稿（2026-12-03 清水さん。WORKS/post-now/SPEC-draft.md） ─────────

def _ceil_minute(t: datetime) -> datetime:
    t = t.astimezone(timezone.utc)
    m = t.replace(second=0, microsecond=0)
    return m if m == t else m + timedelta(minutes=1)


def post_now(conn, cid: int, *, base_version: int, now: datetime, data_dir, call_buffer, key_path, notifier,
             wait_s=SEND_LOCK_WAIT_S) -> dict:
    """候補（未確認）・採用済み・予約済みを、今から 2 分後の予約として押した場で Buffer へ渡す。日と月の上限には数えない。
    渡し済みの予約は取り下げを確かめてから渡す（二重に出さない）。止めている間は断る。"""
    data_dir = Path(data_dir)
    when = _ceil_minute(now) + store.NOW_DELAY
    try:
        with flock(data_dir / "send.lock", wait_s):
            st = store.get_send_settings(conn)
            if not st["send_enabled_at"]:
                raise store.Conflict(store.R_STATE, cid)
            if st["send_paused"]["paused"]:
                raise store.Conflict(M.R_PAUSED_NOW, cid)
            _, hid0 = store.check_post_now(conn, cid, base_version, now)
            ob = open_buffer(conn, data_dir, call_buffer, key_path, now)
            if ob is None:
                raise store.Conflict(M.P_NO_SETTINGS, cid)
            bc, _, ch = ob
            if hid0 is not None:
                _withdraw_handed(conn, hid0, bc, cid, now, notifier)
            conn.execute("begin immediate")
            try:
                if hid0 is not None and not store.move(conn, hid0, "withdrawing", "withdrawn", now=now, why="update"):
                    raise store.Conflict(store.R_STATE, cid)
                try:
                    latest, again = store.check_post_now(conn, cid, base_version, now)
                    if again is not None:
                        raise store.Conflict(store.R_STATE, cid)
                except store.Conflict:
                    if hid0 is None:
                        raise
                    v = store.latest_draft(conn, cid)  # Buffer の予約は消えたので、採用済みに戻す（予約の更新と同じ）
                    store._insert_decision(conn, cid, v["version"], v["digest"], "unschedule", None, now)
                    conn.execute("commit")
                    raise store.Conflict(M.R_WITHDRAWN_REPICK, cid)
                hid = store.write_post_now(conn, cid, latest, when, now)
                conn.execute("commit")
            except BaseException:
                if conn.in_transaction:
                    conn.execute("rollback")
                raise
            r = buffer.create_post(bc, channel_id=ch, text=latest["text"], reply=draft.strip_tracking(latest["reply"]), due_at=when)
            got = _after_create(conn, hid, r, notifier, now)
    except Locked:
        raise store.Conflict(M.R_BUSY, cid)
    if got == "handed":
        return {"result": "handed", "scheduled_at": store.jst_minute(_utc(when))}
    if got == "retry":
        raise store.Conflict(M.R_BUSY, cid)
    if got == "rejected":
        raise store.Conflict(M.N_REJECTED.format(reason=r.get("message") or r.get("kind")), cid)
    raise store.Conflict(M.P_UNKNOWN, cid)


# ── 照合（3.6） ────────────────────────────────────

LINK_RE = re.compile(r"https://(x|twitter)\.com/[A-Za-z0-9_]+/status/\d+")


def _read_related(conn, h, ob) -> tuple[dict | None, list[dict], list[dict]]:
    """照合の材料：(自分の投稿, ほかの関係する投稿, 知らない予約)。読めなければ Conflict（Buffer を読めませんでした）。"""
    bc, org, ch = ob
    t = store._parse(h["scheduled_at"])
    lp = buffer.list_posts(bc, organization_id=org, channel_id=ch, start=t - WINDOW, end=t + WINDOW + timedelta(seconds=1))
    if lp["result"] != "ok":
        raise store.Conflict(M.R_UNREADABLE)
    own, others, ok = _related(conn, h, lp["posts"], bc)
    if not ok:
        raise store.Conflict(M.R_UNREADABLE)
    known = _known_ids(conn)
    vt = _version_text(conn, h)
    want = buffer.norm_text(vt) if vt is not None else None
    foreign = [p for p in lp["posts"] if p["id"] not in known and buffer.norm_text(p.get("text") or "") != want]
    return own, others, foreign


def related_posts(conn, hid: int, *, data_dir, call_buffer, key_path, now) -> dict:
    """GET /api/handoff の材料（読み取りだけ）。"""
    h = store.get_handoff(conn, hid)
    if h is None:
        raise store.BadInput("no such handoff")
    ob = open_buffer(conn, Path(data_dir), call_buffer, key_path, now)
    if ob is None:
        raise store.Conflict(M.R_UNREADABLE)
    own, others, foreign = _read_related(conn, h, ob)
    pick = lambda p: {"id": p["id"], "status": p.get("status"), "dueAt": p.get("dueAt"), "externalLink": p.get("externalLink")}  # noqa: E731
    return {"handoff": {k: h[k] for k in ("id", "candidate_id", "state", "scheduled_at", "buffer_post_id", "external_link",
                                          "sent_at", "detail")},
            "related": [pick(p) for p in ([own] if own else []) + others],
            "foreign": [{"status": p.get("status"), "dueAt": p.get("dueAt"), "head": (p.get("text") or "")[:40]} for p in foreign],
            "choices": dict(M.CHOICES)}


def resolve(conn, hid: int, choice: str, external_link: str | None, *, data_dir, call_buffer, key_path, now,
            wait_s=SEND_LOCK_WAIT_S) -> dict:
    """確認が必要な受け渡しの照合（3.6）。機械は、関係する Buffer の投稿に出うるものを 1 件も残さずに閉じる。"""
    if choice not in M.CHOICES:
        raise store.BadInput("choice")
    if external_link is not None and not LINK_RE.fullmatch(external_link):
        raise store.BadInput("external_link")
    data_dir = Path(data_dir)
    try:
        with flock(data_dir / "send.lock", wait_s):
            h = store.get_handoff(conn, hid)
            if h is None:
                raise store.BadInput("no such handoff")
            ob = open_buffer(conn, data_dir, call_buffer, key_path, now)
            if ob is None:
                raise store.Conflict(M.R_UNREADABLE)
            own, others, _ = _read_related(conn, h, ob)
            h = store.get_handoff(conn, hid)
            if h["state"] not in ("unknown", "error", "rejected"):
                raise store.Conflict(store.R_STATE)
            items = ([own] if own else []) + others
            if choice == "not_posted":
                if any(_traced(p) for p in items):
                    _keep_traces(conn, h, items, now)
                    raise store.Conflict(M.R_POSTED_FOUND)
                if h["sent_at"] or h["external_link"]:
                    raise store.Conflict(M.R_POSTED_FOUND)
                if (not h["buffer_post_id"] and h["state"] in ("unknown", "error")
                        and now < store._parse(h["scheduled_at"]) + timedelta(minutes=30)):
                    raise store.Conflict(M.R_NOT_YET)
            _keep_traces(conn, h, items, now)
            if not _delete_all(ob[0], items):
                raise store.Conflict(M.R_DELETE_FAILED)
            with store._tx(conn):
                h = store.get_handoff(conn, hid)  # 消す間に読み戻しが出た形跡を書いていれば戻さない（3.6）
                if h["state"] not in ("unknown", "error", "rejected"):
                    raise store.Conflict(store.R_STATE)
                if choice == "not_posted" and (h["sent_at"] or h["external_link"]):
                    raise store.Conflict(M.R_POSTED_FOUND)
                if choice == "not_posted":
                    if not store.move(conn, hid, h["state"], "withdrawn", now=now, why="unschedule"):
                        raise store.Conflict(store.R_STATE)
                    v = store.latest_draft(conn, h["candidate_id"])
                    store._insert_decision(conn, h["candidate_id"], v["version"], v["digest"], "unschedule", None, now)
                else:
                    link = external_link or h["external_link"] or next(
                        (p.get("externalLink") for p in items if p.get("status") == "sent" and p.get("externalLink")), None)
                    sent_at = h["sent_at"] or next((p.get("sentAt") for p in items if p.get("sentAt")), None)
                    if link and not sent_at:
                        sent_at = _utc(now)  # 反応の取得の起点（出た時刻が分からないときは照合の時刻）
                    detail = _append(h["detail"], M.D_REPLY_BY_HAND) if choice == "posted_no_reply" else h["detail"]
                    if not store.move(conn, hid, h["state"], "sent", now=now, external_link=link, sent_at=sent_at,
                                      readback="unavailable", reply_readback="unavailable", detail=detail):
                        raise store.Conflict(store.R_STATE)
            return {"state": store.get_handoff(conn, hid)["state"]}
    except Locked:
        raise store.Conflict(M.R_BUSY)


# ── tick（3.2） ─────────────────────────────────────

def tick(*, data_dir, now: datetime, call_buffer, fetch_fx, notifier, key_path, time_limit_s: float = TICK_LIMIT_S,
         send_lock_wait_s: float = SEND_LOCK_WAIT_S, use_tick_lock: bool = True) -> dict:
    """send --tick の 1 回。返り値の result が終わり方（locked・disabled・no_settings・paused・nothing・done・timeout）。
    use_tick_lock は B2 の対照の試験のためだけの口（本物の命令は常に真）。"""
    data_dir = Path(data_dir)
    try:
        cm = flock(data_dir / "tick.lock", 0) if use_tick_lock else _null()
        with cm:
            with _alarm(time_limit_s):
                return _tick_body(data_dir, now, call_buffer, fetch_fx, notifier, Path(key_path), send_lock_wait_s)
    except Locked:
        return {"result": "locked"}
    except TickTimeout:
        return {"result": "timeout"}


@contextmanager
def _null():
    yield


@contextmanager
def _alarm(seconds: float):
    """1 回の tick の打ち切り（signal.setitimer）。主のスレッドでだけ効く（試験で別のスレッドから流すときは効かない）。"""
    if not seconds or threading.current_thread() is not threading.main_thread():
        yield
        return

    def _raise(signum, frame):
        raise TickTimeout()
    old = signal.signal(signal.SIGALRM, _raise)
    signal.setitimer(signal.ITIMER_REAL, seconds)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, old)


def _tick_body(data_dir, now, call_buffer, fetch_fx, notifier, key_path, wait_s) -> dict:
    conn = _conn(data_dir)
    try:
        if conn.in_transaction:
            conn.execute("rollback")
        # 1. 落ちた受け渡しの後始末
        try:
            with flock(data_dir / "send.lock", wait_s):  # 30 秒待つ（PLAN 5b の m2）。取れなければこの手順を飛ばす
                # sending の行は「今すぐ投稿」も send.lock の中で作るので、取れたときだけ後始末する（2026-12-03）
                for h in conn.execute("select id from handoffs where state='sending'").fetchall():
                    _move_and_pause(conn, h["id"], "sending", "unknown", M.P_INTERRUPTED, now, notifier, detail=M.P_INTERRUPTED)
                for h in conn.execute("select id from handoffs where state='withdrawing'").fetchall():
                    _move_and_pause(conn, h["id"], "withdrawing", "unknown", M.P_INTERRUPTED, now, notifier,
                                    detail=M.P_INTERRUPTED)
        except Locked:
            pass
        # 2. 無効なら終わる
        settings = store.get_send_settings(conn)
        if not settings["send_enabled_at"]:
            return {"result": "disabled"}
        # 3. キーと buffer.json
        cfg = _read_settings_file(data_dir)
        try:
            key = buffer.read_key(key_path)
        except buffer.KeyFileError:
            key = None
        if key is None or cfg is None:
            pause(conn, M.P_NO_SETTINGS, now, notifier, left=True)
            return {"result": "no_settings"}
        bc = _Buffer(conn, call_buffer, key, now)
        org, ch = cfg["organization_id"], cfg["channel_id"]
        # 4. 読み戻し・時刻切れ・止めていれば取り下げ
        _readback(conn, bc, fetch_fx, notifier, now)
        _expire(conn, notifier, now)
        if bc.unauthorized:
            pause(conn, M.P_BAD_KEY, now, notifier, left=True)
        if store.get_send_settings(conn)["send_paused"]["paused"]:
            try:
                with flock(data_dir / "send.lock", wait_s):
                    withdraw_once(conn, now, bc, org, ch, notifier)
            except Locked:
                pass
            return {"result": "paused"}
        # 6. 渡す対象と Buffer の posts
        targets = _targets(conn, now)
        if not targets:
            return {"result": "nothing"}
        ds, _ = _day_range(conn, now)
        _, de = _day_range(conn, now + HAND_AHEAD)
        lp = buffer.list_posts(bc, organization_id=org, channel_id=ch, start=ds, end=de)
        if lp["result"] == "unauthorized":
            pause(conn, M.P_BAD_KEY, now, notifier, left=True)
            return {"result": "paused"}
        if lp["result"] != "ok":
            return {"result": "posts_unreadable", "kind": lp["kind"]}
        if any(w.get("remaining", RL_MIN_TO_HAND) < RL_MIN_TO_HAND for w in (lp["ratelimit"] or {}).values()):
            return {"result": "ratelimit_low"}
        posts = lp["posts"]
        handed = 0
        t0 = _elapsed_clock()
        for tg in targets:
            cur = now + timedelta(seconds=_elapsed_clock() - t0)  # 遅い tick の後ろの対象は、進んだ時刻で 5 分の条件を確かめる（交差審査 Claude F8）
            try:
                with flock(data_dir / "send.lock", wait_s):
                    r = _hand_one(conn, tg, posts, bc, ch, notifier, cur)
                    if r == "handed":
                        handed += 1
                    if store.get_send_settings(conn)["send_paused"]["paused"]:  # 8 の 4
                        withdraw_once(conn, now, bc, org, ch, notifier)
                        return {"result": "paused", "handed": handed}
                    if r == "retry":
                        return {"result": "retry", "handed": handed}
            except Locked:
                return {"result": "send_locked", "handed": handed}
        return {"result": "done", "handed": handed}
    finally:
        if conn.in_transaction:
            conn.execute("rollback")
        conn.close()


def _hand_one(conn, tg, posts, bc, channel_id, notifier, now) -> str:
    """3.2 の 8 の 2〜3。返り値は handed・skipped・rejected・paused・retry・unknown。"""
    conn.execute("begin immediate")
    try:
        if store.get_send_settings(conn)["send_paused"]["paused"] or not _still_target(conn, tg, now):
            conn.execute("rollback")
            return "skipped"
        # 日と月の本数の上限は外した（2026-12-03 13:33 清水さん「投稿数の上限を撤廃」）。Buffer の側の上限は回数の窓の残り（6）と応答で守る
        v = store.latest_draft(conn, tg["cid"])
        base = dict(candidate_id=tg["cid"], decision_id=tg["decision_id"], url_key=tg["url_key"], draft_version=v["version"],
                    digest=v["digest"], scheduled_at=_utc(tg["scheduled_at"]))
        if draft.length(v["text"]) > draft.MAX_LEN or not store._reply_ok(v["reply"]):
            why = M.D_OVER_700 if draft.length(v["text"]) > draft.MAX_LEN else M.D_REPLY_NOT_URL
            store.add_handoff(conn, now=now, state="rejected", detail=why, **base)
            conn.execute("commit")
            notifier(M.N_REJECTED.format(reason=why))
            return "rejected"
        hid = store.add_handoff(conn, now=now, state="sending", **base)
        conn.execute("commit")
    except BaseException:
        if conn.in_transaction:
            conn.execute("rollback")
        raise
    text, reply = v["text"], draft.strip_tracking(v["reply"])  # 前に作った下書きの返信の utm_* も渡す時に外す（2026-12-03 清水さん）
    r = buffer.create_post(bc, channel_id=channel_id, text=text, reply=reply, due_at=tg["scheduled_at"])
    return _after_create(conn, hid, r, notifier, now)


def _after_create(conn, hid: int, r: dict, notifier, now: datetime) -> str:
    """createPost の結果を 3.2 の 8 の 3 の分け方で書く。返り値は handed・retry・rejected・unknown。"""
    post_id = (r.get("post") or {}).get("id")
    if r["result"] == "ok":
        store.move(conn, hid, "sending", "handed", now=now, buffer_post_id=post_id)
        return "handed"
    if r["result"] == "retry":
        store.move(conn, hid, "sending", "withdrawn", now=now, why="retry", detail=M.D_RETRY_429)
        return "retry"
    if r["result"] == "rejected":
        _move_and_pause(conn, hid, "sending", "rejected", M.N_REJECTED.format(reason=r.get("message") or r.get("kind")),
                        now, notifier, detail=(r.get("message") or r.get("kind") or "")[:200])
        return "rejected"
    cols = {"buffer_post_id": post_id} if post_id else {}
    detail = M.D_RESPONSE_DIFFERS if post_id else M.D_RESPONSE_UNKNOWN.format(kind=r.get("kind"))
    _move_and_pause(conn, hid, "sending", "unknown", M.P_UNKNOWN, now, notifier, detail=detail, **cols)
    return "unknown"
