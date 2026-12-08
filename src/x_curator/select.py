"""記事を選ぶ段（SPEC 3.2・3.3）。1 段目は規則、2 段目は LLM の判定。"""
import hashlib
import json
import re
from pathlib import Path

from x_curator import llm, profile, store
from x_curator.sources import url_key

CUT = 200  # 1 回の呼び出しの入力の大きさを守る。1 日に集まるのは 150 本前後で、全部を判定に回して上位を選ぶ
PICK = 30  # REQUIREMENT R2：上位 30 本（2026-12-04 23:18 清水さん「やっぱ候補30件まででいいや」。12/1 に 20→50 本）
CALLS_PER_DAY = 40  # 選ぶ段 1 回・追加の判定 1 回（run --more）・下書き 30 回・URL を渡して足す候補の下書きの余裕 8 回（SPEC 3.4.2）
AREAS = ["開発", "マーケティング", "デザイン", "データ", "対象外"]
REASONS = ["資金調達", "AI と無関係", "個人の感想", "基盤の内部"]  # 2026-12-07 清水さん「速報・画像動画生成を対象内にして」＋却下の記録から 2 つ追加。記録に残る古い値は読むだけ
SCHEMA = {
    "type": "object",
    "properties": {"items": {"type": "array", "items": {
        "type": "object",
        "properties": {"url_key": {"type": "string"}, "area": {"type": "string", "enum": AREAS},
                       "excluded_reason": {"type": ["string", "null"], "enum": REASONS + [None]},
                       "rank": {"type": ["integer", "null"]}},
        "required": ["url_key", "area", "excluded_reason", "rank"], "additionalProperties": False}}},
    "required": ["items"], "additionalProperties": False,
}
SYSTEM = profile.build_select_system(profile.DEFAULT_PROFILE, pick=PICK)

# 題の型（決定的な規則で数える。2026-12-01〜12-03 の採否で、採用が 1 本以下・却下が 4 本以上だった型だけ）
TITLE_TYPES = {
    "対談・配信・まとめ号": re.compile(r"podcast|interview|🎙|\bft\.|ainews|weekly|week progress|live session| — ", re.I),
    "製品のページ・催しの案内": re.compile(r"\((website|webinar|github repo|[0-9]+ minute video)\)|\bshow hn\b", re.I),
    # 2026-12-07 修理：crypt（cryptography・encryption の研究記事に当たる）・steal（データの「盗まれ方」を論じる
    # 採用の記事に当たる）・lawsuit（AI と著作権の論考に当たる）を外し、pirat（Inspiration に当たっていた）を
    # 単語の境界付きへ変えた。
    "事件・安全・訴訟": re.compile(r"malware|backdoor|banned|suspend|sabotag|alleg|hacker|advisory|\bpirac|\bpirated\b|victim", re.I),
}
HISTORY_MIN, HISTORY_TITLES = 3, 30  # 数を出すのは 3 本以上の区分だけ。題は採用・却下それぞれ新しい順に 30 本まで


def history(conn) -> list[dict]:
    """採否の記録（候補ごとの最後の操作）。新しく決めた順。reject は却下、adopt・schedule・unschedule は採用。
    最後が undo の候補は未確認に戻っている（store._ACTIONS）ので数えない。本文なしの候補は記事の好みを表さないので数えない。"""
    rows = conn.execute(
        "select c.area, a.title, a.sources, d.action, d.id from decisions d join candidates c on c.id=d.candidate_id"
        " join articles a on a.url_key=c.url_key where d.action!='undo' and c.body_status!='none'"
        " and d.id=(select max(id) from decisions d2 where d2.candidate_id=d.candidate_id)"
        " order by d.id desc").fetchall()
    return [{"area": r["area"], "title": r["title"], "source": (json.loads(r["sources"]) or ["?"])[0],
             "adopted": r["action"] != "reject"} for r in rows]


def _tally(hist: list[dict], key) -> list[str]:
    t: dict[str, list[int]] = {}
    for h in hist:
        for k in key(h):
            t.setdefault(k, [0, 0])[0 if h["adopted"] else 1] += 1
    rows = sorted(((k, a, r) for k, (a, r) in t.items() if a + r >= HISTORY_MIN), key=lambda x: (-(x[1] + x[2]), x[0]))
    return [f"- {k}：採用 {a}・却下 {r}" for k, a, r in rows]


def history_block(conn) -> str:
    """選ぶ段の入力の先頭に置く、採否の記録の要約。数はここで数え、LLM には数えさせない。記録が無ければ空の文字列。"""
    hist = history(conn)
    if not hist:
        return ""
    auto = [h for h in hist if h["area"] != "指定"]  # 手動で URL を渡して足した候補は、領域・情報源・型の数に入れない
    parts = [f"[採否の記録]（採用 {sum(h['adopted'] for h in hist)} 本・却下 {sum(not h['adopted'] for h in hist)} 本）"]
    for name, key in (("領域ごと", lambda h: [h["area"]]), ("情報源ごと", lambda h: [h["source"]]),
                      ("題の型ごと", lambda h: [k for k, rx in TITLE_TYPES.items() if rx.search(h["title"])])):
        lines = _tally(auto, key)
        if lines:
            parts.append(f"{name}（{HISTORY_MIN} 本以上の区分）：\n" + "\n".join(lines))
    for label, want in (("採用した記事の題", True), ("却下した記事の題", False)):
        titles = [h["title"] + ("（URL を渡して足した）" if h["area"] == "指定" else "") for h in hist if h["adopted"] == want]
        if titles:
            parts.append(f"{label}（新しい順に {HISTORY_TITLES} 本まで）：\n" + "\n".join(f"- {t}" for t in titles[:HISTORY_TITLES]))
    return "\n\n".join(parts)


class SelectFailed(Exception):
    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason


def rule_stage(conn, articles: list[dict], min_scores: dict, run_id: int, day: str) -> list[dict]:
    """記事を入れ、規則で絞った残りを返す。捨てた記事は drops に理由と一緒に残す（R6）。"""
    merged: dict[str, dict] = {}
    for a in articles:
        k = url_key(a["source_url"])
        store.add_article(conn, a, run_id, k)
        if k in merged:
            m = merged[k]
            m["sources"] = sorted(set(m["sources"]) | {a["source_id"]})
            if a["score"] is not None and (m["score"] is None or a["score"] > m["score"]):
                m["score"], m["min_ok"] = a["score"], m["min_ok"] or _score_ok(a, min_scores)
            m["min_ok"] = m["min_ok"] or _score_ok(a, min_scores)
        else:
            merged[k] = {"url_key": k, "title": a["title"], "sources": [a["source_id"]], "score": a["score"],
                         "excerpt": a.get("excerpt", "")[:300], "order": len(merged), "min_ok": _score_ok(a, min_scores)}
    # 前の日の候補と、同じ日に URL を渡して先に足した候補（2026-12-04。同じ日・同じ記事は候補の表で 1 行に限る）
    seen = {r["url_key"] for r in conn.execute("select distinct url_key from candidates where day <= ?", (day,))}
    kept, drops = [], []
    for m in merged.values():
        if not m["min_ok"]:
            drops.append((m["url_key"], "点数"))
        elif m["url_key"] in seen:
            drops.append((m["url_key"], "既出"))
        else:
            kept.append(m)
    if len(kept) > CUT:
        scored = sorted((m for m in kept if m["score"] is not None), key=lambda m: (-m["score"], m["order"]))
        unscored = [m for m in kept if m["score"] is None]
        ordered = scored + unscored
        kept, cut = ordered[:CUT], ordered[CUT:]
        drops += [(m["url_key"], "上限") for m in cut]
    conn.executemany("insert into drops(run_id, url_key, reason) values (?,?,?)", [(run_id, k, r) for k, r in drops])
    return [{k: m[k] for k in ("url_key", "title", "sources", "score", "excerpt")} for m in kept]


def _score_ok(a: dict, min_scores: dict) -> bool:
    need = min_scores.get(a["source_id"])
    return need is None or (a["score"] is not None and a["score"] >= need)


MIN_JUDGED = 0.5  # 判定できた記事が入力の半分に満たなければ、出力が壊れたとみて全体を失敗にする


def _validate(kept: list[dict], items) -> tuple[list[dict], dict]:
    """LLM の判定を検める。記事 1 本ごとのずれ（入力に無い url_key・重複・欄の誤り・欠け）はその記事だけを捨て、
    ずれの内訳を返す。全体を失敗にするのは、形が配列でないときと、判定できた記事が入力の半分に満たないときだけ。
    2026-12-05：url_key の集合が 1 本ずれただけで、その日の候補が 0 本になった（run 18）。"""
    if not isinstance(items, list):
        raise SelectFailed("出力の形")
    want = {k["url_key"] for k in kept}
    seen, good = set(), []
    issues = {"extra": [], "dup": [], "invalid": [], "missing": []}
    for it in items:
        k = it.get("url_key") if isinstance(it, dict) else None
        if k not in want:
            issues["extra"].append(k)
            continue
        if k in seen:
            issues["dup"].append(k)
            continue
        seen.add(k)
        area, reason, rank = it.get("area"), it.get("excluded_reason"), it.get("rank")
        if area == "対象外":
            ok = reason in REASONS and rank is None
        else:
            ok = area in AREAS and reason is None and isinstance(rank, int) and not isinstance(rank, bool)
        if not ok:
            issues["invalid"].append(k)
            continue
        good.append(it)
    judged = {it["url_key"] for it in good}
    issues["missing"] = [k["url_key"] for k in kept if k["url_key"] not in seen]
    if len(judged) < len(want) * MIN_JUDGED:
        raise SelectFailed("判定の欠けが多い")
    # 順位は飛びや重複があっても、出力の順位・出力の並びの順に 1 から振り直す
    ranked = sorted((i for i, it in enumerate(good) if it["area"] != "対象外"), key=lambda i: (good[i]["rank"], i))
    out = [dict(it) for it in good]
    for n, i in enumerate(ranked, 1):
        out[i]["rank"] = n
    return out, {k: v for k, v in issues.items() if v}


def judge_stage(conn, kept: list[dict], run_id: int, day: str, runner, logs_dir, cwd, llm_config: dict | None = None,
                pick: int = PICK, rank_from: int = 0, counts: dict | None = None, feedback: str | None = None) -> list[int]:
    """LLM で判定し、上位 PICK 本を候補にする。判定と候補は 1 回のトランザクションで入る（store.add_candidates）。
    判定のずれは counts["select_issues"] に件数を、logs_dir の select-run{run_id}.json に url_key ごとに残す。
    判定から漏れた記事と、欄が誤っていた記事は drops に「判定漏れ」で残す（R6）。"""
    if not kept:
        return []
    if llm.calls_today(conn, day) >= CALLS_PER_DAY:
        raise SelectFailed("呼び出しの上限")
    payload = json.dumps([{"url_key": k["url_key"], "title": k["title"], "sources": k["sources"], "score": k["score"],
                           "excerpt": k["excerpt"]} for k in kept], ensure_ascii=False)
    block, sha = history_block(conn), None
    if block:  # 採否の記録があれば先頭に置く
        sha = hashlib.sha256(block.encode()).hexdigest()
    heads = [b for b in (block, feedback) if b]  # 実績の塊（feedback.select_block）は採否の記録の後ろ（SPEC_feedback 2.2）
    if heads:
        payload = "\n\n".join(heads) + f"\n\n[記事]（{len(kept)} 本。items にもこの {len(kept)} 本をちょうど 1 回ずつ返す）\n{payload}"
    prof = profile.load_profile(conn=conn)
    sys_prompt = profile.build_select_system(prof, pick=pick)
    res = llm.call("select", "sonnet", sys_prompt, SCHEMA, payload, runner=runner, conn=conn, run_id=run_id, day=day,
                   logs_dir=logs_dir, cwd=cwd, examples_sha256=sha, config=llm_config)
    if res["result"] != "ok":
        raise SelectFailed("呼び出しの上限" if res["result"] == "limit" else "呼び出しの失敗")
    raw = (res["output"] or {}).get("items")

    def dump(issues):  # 出力は url_key・領域・順位だけで、元記事の本文は入らない
        logs = Path(logs_dir)
        logs.mkdir(parents=True, exist_ok=True)
        (logs / f"select-run{run_id}.json").write_text(json.dumps(
            {"issues": issues, "items": raw}, ensure_ascii=False, indent=1, default=str), encoding="utf-8")

    try:
        items, issues = _validate(kept, raw)
    except SelectFailed as e:
        dump({"failed": e.reason})  # 全体を失敗にする回も、何がずれたかを後で読めるように残す
        raise
    if issues:
        dump(issues)
        lost = issues.get("missing", []) + issues.get("invalid", [])
        conn.executemany("insert into drops(run_id, url_key, reason) values (?,?,?)", [(run_id, k, "判定漏れ") for k in lost])
        if counts is not None:
            counts["select_issues"] = {k: len(v) for k, v in issues.items()}
    picked = sorted((it for it in items if it["area"] != "対象外"), key=lambda it: it["rank"])[:pick]
    return store.add_candidates(conn, day, [{"url_key": it["url_key"], "area": it["area"], "rank": it["rank"] + rank_from} for it in picked],
                                run_id, judgments=items)
