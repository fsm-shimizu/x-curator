"""投稿の数字の読み出し（GET /api/metrics・GET /api/analytics。形の正本は docs/CONTRACT.md 7.2）。読み取りだけ。"""
from datetime import datetime, timedelta

from x_curator import metrics, store

DAYS = (7, 28, 90)
NUMS = ("impressions", "likes", "reposts", "replies", "bookmarks", "link_clicks", "profile_clicks", "engagements")


def _link_clicks(r: dict):
    """本体と返信のリンクのクリックの和。両方 null なら null（CONTRACT 7.1）。"""
    a, b = r.get("url_clicks"), r.get("reply_url_clicks")
    return None if a is None and b is None else (a or 0) + (b or 0)


def _nums(r: dict | None) -> dict:
    if r is None:
        return {k: None for k in NUMS}
    return {**{k: r.get(k) for k in NUMS if k != "link_clicks"}, "link_clicks": _link_clicks(r)}


def latest_nums(conn, hid: int) -> dict:
    """記事の最新の数字（投稿済みの行に載せる。数字がまだ無ければすべて null）。"""
    return _nums(store.latest_post_metric(conn, hid))


def metrics_of(conn, hid: int) -> dict:
    rows = [{"kind": r["kind"], "ok": r["ok"], "fetched_at": r["fetched_at"], **_nums(r)} for r in store.post_metrics_of(conn, hid)]
    return {"handoff_id": hid, "rows": rows}


def summary(conn, days: int, now: datetime, *, connected: bool) -> dict:
    """期間（今日を含む days 日。出た時刻の日本時間の日で数える）の合計・出た日ごとの表示回数の和・記事ごとの最新の数字。"""
    if days not in DAYS:
        raise store.BadInput("days は 7・28・90")
    last_ok = store.get_metrics_settings(conn)["metrics_last_ok_at"]
    out = {"connected": connected, "last_ok_at": last_ok, "days": days, "totals": {}, "by_day": [], "posts": []}
    if not connected:
        return out
    today = now.astimezone(store.JST).date()
    first = today - timedelta(days=days - 1)
    by_day = {(first + timedelta(days=i)).isoformat(): 0 for i in range(days)}
    posts = []
    for h in conn.execute("select * from handoffs where state='sent' and external_link is not null order by id"):
        m = metrics._STATUS.search(h["external_link"] or "")
        if not m:
            continue
        t = metrics.posted_at(m.group(1)).astimezone(store.JST)
        if not (first <= t.date() <= today):
            continue
        c = conn.execute("select area from candidates where id=?", (h["candidate_id"],)).fetchone()
        v = conn.execute("select text from drafts where candidate_id=? and version=?", (h["candidate_id"], h["draft_version"])).fetchone()
        latest = store.latest_post_metric(conn, h["id"])
        nums = _nums(latest)
        if nums["impressions"]:
            by_day[t.date().isoformat()] += nums["impressions"]
        posts.append({"handoff_id": h["id"], "candidate_id": h["candidate_id"], "posted_at": t.strftime("%Y-%m-%dT%H:%M"),
                      "category": c["area"] if c else None, "head": v["text"].split("\n")[0] if v else None,
                      "url": h["external_link"], "kind": latest["kind"] if latest else None, **nums})
    posts.sort(key=lambda p: (p["posted_at"], p["handoff_id"]), reverse=True)
    out["totals"] = {k: sum(p[k] or 0 for p in posts) for k in NUMS}
    out["by_day"] = [{"date": d, "impressions": n} for d, n in by_day.items()]
    out["posts"] = posts
    # フォロワー数（SPEC_analytics 7 節）。期間の前の最後の 1 行は増減の起点（base）。取っていない日は by_day に載せない
    rows = store.follower_counts(conn, first.isoformat())
    base = rows[0] if rows and rows[0]["day"] < first.isoformat() else None
    out["followers"] = {"base": base, "by_day": [r for r in rows if r is not base]}
    return out
