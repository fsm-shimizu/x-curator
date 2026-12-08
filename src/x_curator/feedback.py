"""出た投稿の実績の要約（SPEC_feedback 2.1〜2.4、REQUIREMENT R8・R10）。

毎朝の選ぶ段と下書きの入力に添える 2 つの塊を、記録から決定的に組む。数はここで数え、LLM には数えさせない。
塊は実行の最初に 1 回だけ組み、選ぶ段と下書きで同じものを使う（run.py）。"""
import hashlib
import json
import re
import statistics as st
from datetime import datetime, timezone

from x_curator.select import TITLE_TYPES

WINDOW = 60       # 出た時刻の新しい順に 60 本（古い決まりで作った投稿が混ざり続けないように）
GROUP_MIN = 5     # 区分を出す本数の下限。採否の記録（3 本）より多い（インプレッションの方がぶれが大きい。REQUIREMENT U11）
TITLES = 5        # 選ぶ段へ渡す、伸びた記事の題の本数
TEXTS = 3         # 下書きへ渡す、伸びた投稿の全文の本数
KEY = "feedback"  # settings の鍵。値は JSON の "on"・"off"。無い・読めないときは on


def enabled(conn) -> bool:
    row = conn.execute("select value from settings where key=?", (KEY,)).fetchone()
    try:
        return json.loads(row[0]) != "off" if row else True
    except (ValueError, TypeError):
        return True


def set_enabled(conn, on: bool, now: datetime) -> None:
    conn.execute("insert into settings(key, value, updated_at) values (?, ?, ?) on conflict(key) do update"
                 " set value=excluded.value, updated_at=excluded.updated_at",
                 (KEY, json.dumps("on" if on else "off"), now.astimezone(timezone.utc).isoformat(timespec="seconds")))


def window(conn) -> list[dict]:
    """実績の窓：1 日後の数字（kind='1d'・ok=1・インプレッションあり）がある出た投稿を、出た時刻の新しい順に WINDOW 本まで。
    数字の取り込みは impression_count の無い応答も ok=1 で書く（metrics._values）ので、インプレッションの無い行は数えない。"""
    rows = conn.execute(  # 1 本の select なので、数字の取り込みの書き込みが途中に入っても 1 つの断面で読む
        "select h.id, h.scheduled_at, c.area, a.title, a.sources, d.text, m.impressions, h1.impressions as imp_1h"
        " from handoffs h join candidates c on c.id=h.candidate_id join articles a on a.url_key=h.url_key"
        " join drafts d on d.candidate_id=h.candidate_id and d.version=h.draft_version"
        " join post_metrics m on m.handoff_id=h.id and m.kind='1d' and m.ok=1 and m.impressions is not null"
        # 1 時間後の数字は併記するだけ。
        # 伸びたかどうかの線は 1 日後で引く。1 時間後は欠けうるので left join で足す
        " left join post_metrics h1 on h1.handoff_id=h.id and h1.kind='1h' and h1.ok=1 and h1.impressions is not null"
        " where h.state='sent' order by h.scheduled_at desc, h.id desc limit ?", (WINDOW,)).fetchall()
    return [{"id": r["id"], "at": r["scheduled_at"], "area": r["area"], "title": " ".join(r["title"].split()),
             "source": (json.loads(r["sources"]) or ["?"])[0], "text": r["text"], "impressions": r["impressions"],
             "impressions_1h": r["imp_1h"]}
            for r in rows]  # 題は改行と連続する空白を 1 つの空白に畳む（題で見出しや区切りを装えないように）


def ranked(posts: list[dict]) -> list[dict]:
    """インプレッションの多い順。同じ数なら出た時刻の新しい方を先にする。"""
    newest = sorted(posts, key=lambda p: (p["at"], p["id"]), reverse=True)
    return sorted(newest, key=lambda p: -p["impressions"])  # sorted は安定なので、同じ数の中は新しい順のまま


def above_median(posts: list[dict]) -> list[dict]:
    """伸びた投稿だけ（インプレッションが窓の中央値より多いもの）を、多い順に返す。どこからが伸びたかの線は窓の全部から出した中央値で、
    中央値そのものは残す（線が無いと「伸びた」が決まらない）。同じ数が並ぶ窓では空になりうる。"""
    if not posts:
        return []
    med = st.median(p["impressions"] for p in posts)
    return [p for p in ranked(posts) if p["impressions"] > med]


def _g(x: float) -> str:
    return str(int(x)) if x == int(x) else f"{x:.1f}"  # 中央値は整数か .5。指数の表記（1e+06）にしない


def _pair(p: dict) -> str:
    """1 日後のインプレッションと、あれば 1 時間後のインプレッション（2026-12-07 の裁定で定点を併記する）。"""
    one = p.get("impressions_1h")
    return f"{p['impressions']}" + (f"／1 時間後 {one}" if one is not None else "")


def _head_1h(posts: list[dict]) -> str:
    """1 時間後の数字の中央値（取れている本数が分母）。伸びたかどうかの線は 1 日後で引く。"""
    vals = [p["impressions_1h"] for p in posts if p.get("impressions_1h") is not None]
    return f"1 時間後の数字がある {len(vals)} 本の中央値は {_g(st.median(vals))}。" if vals else ""


def select_block(posts: list[dict]) -> str | None:
    if not posts:
        return None
    parts = [f"[出た投稿の読み手の反応]（1 日後。{len(posts)} 本、インプレッションの中央値 {_g(st.median(p['impressions'] for p in posts))}。"
             + _head_1h(posts)
             + "採否の記録より弱い手がかりとして、採用する型の中での並べ方にだけ使う。却下の型を前に出す理由にしない）"]
    for name, key in (("領域ごと", lambda p: [p["area"]]), ("情報源ごと", lambda p: [p["source"]]),
                      ("題の型ごと", lambda p: [k for k, rx in TITLE_TYPES.items() if rx.search(p["title"])])):
        g: dict[str, list[int]] = {}
        for p in posts:
            for k in key(p):
                g.setdefault(k, []).append(p["impressions"])
        lines = [f"- {k}：{len(v)} 本・中央値 {_g(st.median(v))}"
                 for k, v in sorted(g.items(), key=lambda x: (-len(x[1]), x[0])) if len(v) >= GROUP_MIN]
        parts.append(f"{name}（{GROUP_MIN} 本以上の区分）：\n" + ("\n".join(lines) if lines else "- （まだ無い）"))
    top = above_median(posts)[:TITLES]
    if top:
        parts.append(f"伸びた記事の題（中央値より多い上位 {len(top)} 本）：\n"
                     + "\n".join(f"- {p['title']}（{_pair(p)}）" for p in top))
    return "\n\n".join(parts)


_LINE_HEAD = re.compile(r"(^|\r\n|\r|\n|\u2028|\u2029)([ \t\u3000]*)\[")


def _defuse(text: str) -> str:
    """出た版の本文で、行頭（空白の後を含む。改行は \n・\r・U+2028・U+2029）の [ を全角にし、
    入力の見出し（[元記事]・[直し方の例] など）を装えなくする。行の途中の括弧は変えない。"""
    return _LINE_HEAD.sub(lambda m: m.group(1) + m.group(2) + "［", text)


def draft_block(posts: list[dict]) -> str | None:
    top = above_median(posts)[:TEXTS]
    if len(top) < TEXTS:  # 伸びた投稿が TEXTS 本に足りない窓では添えない
        return None
    head = ("[出た投稿と読み手の反応]\n出した版（多くは編集後の版）のうち、1 日後のインプレッションが"
            "窓の中央値より多かったもの。この 1 行の要旨と意見の書き方を倣う。内容・数字・固有名詞・本人の体験は使わない。")
    blocks = [f"[伸びた {i}]（インプレッション {_pair(p)}）\n{_defuse(p['text'])}" for i, p in enumerate(top, 1)]
    return head + "\n\n" + "\n\n".join(blocks)


def _sha(text: str | None) -> str | None:
    return hashlib.sha256(text.encode()).hexdigest() if text else None


def build(conn) -> dict:
    """実行の最初に 1 回だけ呼ぶ。失敗しても例外を出さず、塊なし（今日までと同じ入力）で返し、理由を error に残す。"""
    try:
        if not enabled(conn):
            return {"on": False, "select": None, "draft": None}
        posts = window(conn)
        sel, drf = select_block(posts), draft_block(posts)
    except Exception as e:  # 手がかりが無くても候補と下書きは作れる。毎朝の実行を止めない（SPEC_feedback 0 節）
        return {"on": True, "select": None, "draft": None, "error": f"{type(e).__name__}: {e}"[:200]}
    return {"on": True, "posts": len(posts), "select": sel, "draft": drf, "select_sha256": _sha(sel), "draft_sha256": _sha(drf)}


def record(b: dict) -> dict:
    """runs.counts.feedback に書く形（塊の本文は入れない）。"""
    return {k: v for k, v in b.items() if k not in ("select", "draft")}
