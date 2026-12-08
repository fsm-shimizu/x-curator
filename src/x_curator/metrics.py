"""投稿の数字の取り直し（`x-curator metrics --tick`。SPEC_analytics 2.2）。

- 出す処理（send --tick）とは別の仕事で、排他も data/metrics.lock を別に持つ。X API の失敗で投稿は止めない。
- X API を呼ぶ間は state.sqlite の書き込みのトランザクションを持たない（記録は autocommit の 1 行ずつ）。
- 一覧に本体が無いことだけでは数字を消さない。締め切りを過ぎた種類は ok=0 にするだけ。
"""
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import store, xapi
from .send import Locked, flock

OFFSETS = {"1h": timedelta(hours=1), "1d": timedelta(days=1), "7d": timedelta(days=7), "29d": timedelta(days=29)}
GRACE = timedelta(hours=24)                 # 予定の時刻から締め切りまで
HARD_END = timedelta(days=29, hours=12)     # 30 日の境目の前に止める
WINDOW = (timedelta(minutes=1), timedelta(minutes=3))
LIMIT = 50
TWITTER_EPOCH_MS = 1288834974657
_STATUS = re.compile(r"/status/(\d+)")

N_AUTH = "X の許可が使えません。x-curator-x-auth をやり直してください"
N_REFUSED = "X の数字を取り込めません：{}"
N_CLIENT = "1Password から X のクライアントを読めません"
D_MISSED = "読めませんでした"


def posted_at(tweet_id: str) -> datetime:
    """X の id（snowflake）から出た時刻（UTC）を求める。"""
    return datetime.fromtimestamp(((int(tweet_id) >> 22) + TWITTER_EPOCH_MS) / 1000, tz=timezone.utc)


def deadline(posted: datetime, kind: str) -> datetime:
    return min(posted + OFFSETS[kind] + GRACE, posted + HARD_END)


def _values(main: dict, reply: dict | None) -> dict:
    pub = main.get("public_metrics") or {}
    npm = main.get("non_public_metrics") or {}
    v = {"impressions": pub.get("impression_count"), "likes": pub.get("like_count"), "reposts": pub.get("retweet_count"),
         "replies": pub.get("reply_count"), "bookmarks": pub.get("bookmark_count"), "url_clicks": npm.get("url_link_clicks"),
         "profile_clicks": npm.get("user_profile_clicks"), "engagements": npm.get("engagements"), "reply_url_clicks": None}
    if reply is not None:
        v["reply_url_clicks"] = (reply.get("non_public_metrics") or {}).get("url_link_clicks")
    return {k: (x if isinstance(x, int) else None) for k, x in v.items()}


def _reply_of(rows: list, main_id: str) -> dict | None:
    hits = [t for t in rows if any(isinstance(r, dict) and r.get("type") == "replied_to" and str(r.get("id")) == main_id
                                   for r in (t.get("referenced_tweets") or []))]
    return hits[0] if len(hits) == 1 else None


def plan(conn, now: datetime) -> tuple:
    """(読む記事の一覧, 締め切りを過ぎた (handoff_id, kind) の一覧) を返す。読む記事は予定の時刻の早い順。"""
    todo, missed = [], []
    for h in conn.execute("select id, external_link from handoffs where state='sent' and external_link is not null order by id"):
        m = _STATUS.search(h["external_link"] or "")
        if not m:
            continue
        main_id = m.group(1)
        posted = posted_at(main_id)
        # 行が無い種類は締め切りまで毎回読み直す（読めなかった回は行を書かないので、取り直しに別の仕掛けは要らない）。
        have = store.post_metric_kinds(conn, h["id"])
        due = [k for k in store.METRIC_KINDS if k not in have and now >= posted + OFFSETS[k]]
        missed += [(h["id"], k) for k in due if now >= deadline(posted, k)]
        open_ = [k for k in due if now < deadline(posted, k)]
        if open_:
            todo.append({"hid": h["id"], "main_id": main_id, "posted": posted, "kind": open_[-1], "older": open_[:-1],
                         "due": posted + OFFSETS[open_[0]]})
    todo.sort(key=lambda x: (x["due"], x["hid"]))
    return todo[:LIMIT], missed


def _notice(conn, kind: str, text: str, now, notifier) -> None:
    cur = store.get_metrics_settings(conn)["metrics_notice"]
    if cur and cur.get("kind") == kind:
        return
    store.set_metrics_setting(conn, "metrics_notice", {"kind": kind, "at": now.astimezone(timezone.utc).isoformat()}, now)
    if notifier:
        notifier(text)


def tick(*, data_dir, now: datetime, notifier=None, token_path=xapi.TOKEN_PATH, base=xapi.API,
         transport=xapi.urllib_transport, client=xapi.op_client) -> dict:
    data_dir = Path(data_dir)
    try:
        with flock(data_dir / "metrics.lock", 0):
            return _tick(data_dir, now, notifier, Path(token_path), base, transport, client)
    except Locked:
        return {"skipped": "locked"}


FOLLOWERS_FROM_HOUR = 9  # 日本時間。X の課金は UTC の日ごとに同じ資源をまとめるので、UTC の日の始まり以降に読む


def _need_followers(conn, now: datetime) -> bool:
    return now.astimezone(store.JST).hour >= FOLLOWERS_FROM_HOUR and not store.has_follower_count(conn, store.jst_day(now))


def _tick(data_dir, now, notifier, token_path, base, transport, client) -> dict:
    if not token_path.exists():
        return {"skipped": "no-token"}
    conn = store.open_db(data_dir / "state.sqlite")
    try:
        todo, missed = plan(conn, now)
        for hid, kind in missed:
            store.add_post_metric(conn, hid, kind, False, now, detail=D_MISSED)
        out = {"missed": len(missed), "read": 0, "written": 0}
        need_followers = _need_followers(conn, now)
        if not todo and not need_followers:
            return out

        def access(force=False):
            return xapi.ensure_access(path=token_path, base=base, transport=transport, now=now, client=client, force=force)

        def auth_failed(e=None):
            if isinstance(e, xapi.ClientError):
                _notice(conn, "client", N_CLIENT, now, notifier)
                return {**out, "stopped": "client"}
            _notice(conn, "auth", N_AUTH, now, notifier)
            return {**out, "stopped": "auth"}

        def failed(e):
            if e.kind in ("ratelimit", "transport"):  # 一時的な失敗は通知せず次の回にやり直す
                return {**out, "stopped": e.kind}
            return refused(e)

        def refused(e):
            _notice(conn, "refused", N_REFUSED.format(f"{e.status or e.kind}{'・' + e.title if e.title else ''}"), now, notifier)
            return {**out, "stopped": "refused"}

        try:
            tok = access()
        except (xapi.TokenFileError, xapi.ClientError, xapi.AuthExpired) as e:
            return auth_failed(e)
        except xapi.XApiError as e:
            return failed(e)

        if need_followers:
            # フォロワー数は日本時間の 9 時（UTC の日の始まり）以降に 1 日 1 回（SPEC_analytics 7 節）。失敗しても投稿の数字は取りに行く
            # どの失敗でも書かずに次の回へ回す（許可の切れは、続く投稿の読み取りが鍵の更新と通知で扱う）
            try:
                count = xapi.me(tok["access_token"], base=base, transport=transport)["followers"]
            except (xapi.AuthExpired, xapi.XApiError):
                count = None
            if count is not None and store.add_follower_count(conn, now, count):
                out["followers"] = count

        for item in todo:
            start, end = item["posted"] - WINDOW[0], item["posted"] + WINDOW[1]
            try:
                try:
                    rows = xapi.user_tweets(tok, start, end, base=base, transport=transport)
                except xapi.XApiError as e:
                    if e.kind != "unauthorized":
                        raise
                    try:
                        tok = access(force=True)
                    except (xapi.TokenFileError, xapi.ClientError, xapi.AuthExpired) as e2:
                        return auth_failed(e2)
                    rows = xapi.user_tweets(tok, start, end, base=base, transport=transport)
            except xapi.XApiError as e:
                return failed(e)
            out["read"] += 1
            store.set_metrics_setting(conn, "metrics_last_ok_at", now.astimezone(timezone.utc).isoformat(), now)
            store.set_metrics_setting(conn, "metrics_notice", None, now)
            main = next((t for t in rows if str(t.get("id")) == item["main_id"]), None)
            if main is None:
                continue
            if store.add_post_metric(conn, item["hid"], item["kind"], True, now, _values(main, _reply_of(rows, item["main_id"]))):
                out["written"] += 1
            for k in item["older"]:
                store.add_post_metric(conn, item["hid"], k, False, now, detail=D_MISSED)
        return out
    finally:
        conn.close()
