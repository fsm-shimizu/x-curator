"""段階 2 の集計（SPEC 3.8）。日ごとの表を作り、候補の無い日も 0 の行にする。

日の数え方は列ごとに違う：候補の日（候補・本文なし・下書きなし・採用済み・却下・赤い数字・数字の誤り）、
予約の操作の日（予約）、版を作った日（修正）、実行の日（捨てた数。その日の最後に選ぶ段を通った実行だけ）。
"""
import json
from collections import Counter, defaultdict
from datetime import date, timedelta

from x_curator import store


def _days(n: int, today: str) -> list[str]:
    t = date.fromisoformat(today)
    return [(t - timedelta(days=n - 1 - i)).isoformat() for i in range(n)]


def table(conn, n: int, today: str) -> list[dict]:
    days = _days(n, today)
    rows = {d: {"day": d, "candidates": 0, "body_none": 0, "draft_none": 0, "scheduled_unedited": 0, "scheduled_edited": 0,
                "adopted": 0, "rejected": 0, "red_numbers": 0, "number_errors": 0, "number_errors_red": 0,
                "number_errors_other": 0, "number_errors_after_schedule": 0, "edits": 0, "edits_with_note": 0,
                "drops": {}} for d in days}

    for c in conn.execute("select id, day from candidates"):
        r = rows.get(c["day"])
        if r is None:
            continue
        cid = c["id"]
        st = store.state_of(conn, cid)
        r["candidates"] += 1
        r["body_none"] += st == "本文なし"
        r["draft_none"] += st == "下書きなし"
        r["adopted"] += st == "採用済み"
        r["rejected"] += st == "却下"
        versions = conn.execute("select * from drafts where candidate_id=? order by version", (cid,)).fetchall()
        if versions:
            r["red_numbers"] += len(json.loads(versions[0]["checks"])["red_numbers"])
        fixes = [v for v in versions if v["number_fix"]]
        if fixes:
            r["number_errors"] += 1
            by_ver = {v["version"]: v for v in versions}
            red_in = False
            for v in fixes:
                prev = by_ver.get(v["version"] - 1)
                if prev is None:
                    continue
                now_vals = {n["value"] for n in json.loads(v["checks"])["red_numbers"]} | \
                           {n["value"] for n in store.draft.numbers(v["text"])}
                if any(n["value"] not in now_vals for n in json.loads(prev["checks"])["red_numbers"]):
                    red_in = True
            r["number_errors_red" if red_in else "number_errors_other"] += 1
            if _fixed_while_scheduled(conn, cid, fixes):
                r["number_errors_after_schedule"] += 1

    # 予約：その日に schedule を 1 回以上した候補。版の作り手は、その日の最後の schedule が結ぶ版で決める
    last_sched = {}
    for d in conn.execute("select * from decisions where action='schedule' order by id"):
        last_sched[(store._jst_day(d["decided_at"]), d["candidate_id"])] = d
    for (day, cid), d in last_sched.items():
        if day not in rows:
            continue
        author = conn.execute("select author from drafts where candidate_id=? and version=?",
                              (cid, d["draft_version"])).fetchone()["author"]
        rows[day]["scheduled_unedited" if author == "llm" else "scheduled_edited"] += 1

    for v in conn.execute("select created_at, note from drafts where author='human'"):
        day = store._jst_day(v["created_at"])
        if day in rows:
            rows[day]["edits"] += 1
            rows[day]["edits_with_note"] += bool(v["note"])

    by_day = defaultdict(list)
    for run in conn.execute("select id, day, status from runs where kind='daily' order by id"):
        by_day[run["day"]].append(run)
    for day, runs in by_day.items():
        if day not in rows:
            continue
        # 選ぶ段を通った実行：judgments か drops の行があるか、ok で終わった実行。その日の最後の 1 つを数える
        passed = [r for r in runs if r["status"] == "ok"
                  or conn.execute("select 1 from judgments where run_id=? limit 1", (r["id"],)).fetchone()
                  or conn.execute("select 1 from drops where run_id=? limit 1", (r["id"],)).fetchone()]
        pick = passed[-1] if passed else None
        if pick is not None:
            rows[day]["drops"] = dict(Counter(x["reason"] for x in
                                              conn.execute("select reason from drops where run_id=?", (pick["id"],))))
    return [rows[d] for d in days]


def _fixed_while_scheduled(conn, cid: int, fixes) -> bool:
    """予約済みのまま予約の更新（via=compose）で作られた number_fix=1 の版があるか。

    予約の更新は版と判断を同じトランザクションで書き、判断は版の後に入る。だから版の直前の判断
    （その版より古い版に結んだ最後の判断）が schedule なら、版を作った時点で予約済みだった。
    """
    for v in fixes:
        if v["via"] != "compose":
            continue
        prior = conn.execute("select action from decisions where candidate_id=? and draft_version<? order by id desc limit 1",
                             (cid, v["version"])).fetchone()
        if prior is not None and prior["action"] == "schedule":
            return True
    return False


def days_with_schedule(rows: list[dict]) -> int:
    """段階 2 の出口：予約の数えが 1 以上の日の数（REQUIREMENT 9 節）。"""
    return sum(1 for r in rows if r["scheduled_unedited"] + r["scheduled_edited"] > 0)


# ── 段階 3 の集計（SPEC_stage3 3.8） ──────────────────────────

STAGE3_COLS = ["day", "handed", "sent", "expired", "needs_check", "mismatch", "reply_missing",
               "likes_24h_sum", "likes_24h_median", "views_24h_sum", "views_24h_median", "bookmarks_24h_sum", "bookmarks_24h_median",
               "likes_7d_sum", "likes_7d_median", "views_7d_sum", "views_7d_median", "bookmarks_7d_sum", "bookmarks_7d_median"]


def stage3_table(conn, n: int, today: str) -> list[dict]:
    """日（scheduled_at の運用の日）ごとの受け渡しの集計。反応の合計と中央値は ok=1 の行だけ。"""
    from statistics import median
    days = _days(n, today)
    start = store.get_slots(conn)["start"]
    rows = {d: {c: 0 for c in STAGE3_COLS} | {"day": d} for d in days}
    vals = {d: defaultdict(list) for d in days}
    for h in conn.execute("select * from handoffs"):
        d = store.op_day(store._parse(h["scheduled_at"]), start).isoformat()
        r = rows.get(d)
        if r is None:
            continue
        ev = {e["to_state"] for e in conn.execute("select to_state from handoff_events where handoff_id=?", (h["id"],))}
        r["handed"] += "handed" in ev
        r["sent"] += h["state"] == "sent"
        r["expired"] += h["state"] == "expired"
        r["needs_check"] += bool(ev & {"unknown", "error", "rejected"})
        r["mismatch"] += h["readback"] == "mismatch"
        r["reply_missing"] += h["reply_missing"] == 1
        for x in conn.execute("select * from reactions where handoff_id=? and ok=1", (h["id"],)):
            for m in ("likes", "views", "bookmarks"):
                if x[m] is not None:
                    vals[d][f"{m}_{x['kind']}"].append(x[m])
    for d in days:
        for k, v in vals[d].items():
            rows[d][k + "_sum"] = sum(v)
            rows[d][k + "_median"] = median(v)
    return [rows[d] for d in days]
