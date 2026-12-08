"""下書きの文の正規化・文字数・機械の検査（SPEC 3.4.2・3.4.3）。記録を読まない純粋な関数だけを置く。

store は保存の前にここの関数を呼ぶ（store → draft の一方向。PLAN 3 節）。
"""
import difflib
import hashlib
import re
import unicodedata
from pathlib import Path

from x_curator import profile

MAX_LEN = 700
_SPAN = re.compile(r"[0-9０-９][0-9０-９,，.．]*")
_NUM = re.compile(r"\d+(?:\.\d+)?")
_COUNT = re.compile(r"\s*(月|日|年|時|分|つ|回目|通り|本)")
_REPLY = re.compile(r"https?://\S+")


def normalize(s: str) -> str:
    """改行を \\n にそろえ、全体の前後の空白を外す。Unicode の正規化はしない（文を変えるため）。"""
    return s.replace("\r\n", "\n").replace("\r", "\n").strip()


def length(s: str) -> int:
    """文字数はコードポイントの数（画面の JavaScript の [...s].length と同じ）。"""
    return len(s)


def _norm_num(s: str) -> str:
    return unicodedata.normalize("NFKC", s).replace(",", "")


def numbers(text: str) -> list[dict]:
    """投稿の数字を、正規化する前の文での位置（コードポイントの番号）と一緒に返す。"""
    out = []
    for m in _SPAN.finditer(text):
        seg = m.group(0)
        hit = _NUM.match(_norm_num(seg))
        if not hit:
            continue
        value = hit.group(0)
        # 正規化で消える「,」を数えながら、値が元の文のどこで終わるかを求める
        need, end = len(value), m.start()
        for ch in seg:
            if need == 0:
                break
            end += 1
            if _norm_num(ch) != "":
                need -= len(_norm_num(ch))
        out.append({"value": value, "start": m.start(), "end": end})
    return out


def _quotes(text: str) -> list[str]:
    q = [line[1:].strip() for line in text.split("\n") if line.startswith(">")]
    q += re.findall(r"“([^”]*)”", text)
    q += [x for x in re.findall(r"「([^」]*)」", text) if len(x) >= 20]
    return q


def checks(text: str, reply: str, body: str | None, derived: list[str]) -> dict:
    """SPEC 3.4.3 の 5 つの検査。body が None（本文の保存が無い）なら数字の照合はすべて赤にする。"""
    b = " " + re.sub(r"\s+", " ", _norm_num(body or "")) + " "
    derived_set = {n for d in derived for n in _NUM.findall(_norm_num(d))}
    red, der = [], []
    for n in numbers(text):
        v = n["value"]
        # 後ろに数字も「. と数字」も続かない（12 を 12.5 に当てない。文末の 12. は当てる）
        if re.search(r"(?<![\d.])" + re.escape(v) + r"(?!\d|\.\d)", b):
            continue
        if v in derived_set:
            der.append(n)
            continue
        if "." not in v and int(v) <= 31 and _COUNT.match(text, n["end"]):
            continue
        red.append(n)
    quotes = _quotes(text)
    qchars = sum(len(x) for x in quotes)
    n = length(text)
    return {
        "length": n,
        "too_long": n > MAX_LEN,
        "red_numbers": red,
        "derived": der,
        "quotes": {"count": len(quotes), "chars": qchars, "red": qchars > 100 or len(quotes) >= 2},
        "url_in_text": "http" in text,
        "reply_ok": bool(_REPLY.fullmatch(reply.strip())),
    }


# ── 下書きの生成（SPEC 3.4.2） ──────────────────────────

SAMPLES = Path(__file__).resolve().parent / "samples.md"
EXAMPLES_MAX, EXAMPLES_CHARS, BODY_MAX = 30, 20_000, 30_000  # 例は候補ごとに 1 組（2026-12-04 23:18 に 20 組から 30 組へ）
SCHEMA = {
    "type": "object",
    "properties": {
        "head": {"type": "string"},
        "opinion": {"type": "string"},
        "points": {"type": "string"},
        "derived_numbers": {"type": "array", "items": {"type": "string"}},
        "body_insufficient": {"type": "boolean"},
    },
    "required": ["head", "opinion", "points", "derived_numbers", "body_insufficient"],
    "additionalProperties": False,
}
RULES = profile.build_draft_rules(profile.DEFAULT_PROFILE) + "\n\n以下は合意した見本 4 本の投稿の全文。見本は head と「▼ 要点」の形の手本で、見本の opinion は提言の口調の古い書き方なので倣わない（opinion は上の決まりと直し方の例に倣う）。"


def _sample_texts() -> list[str]:
    md = SAMPLES.read_text(encoding="utf-8")
    return re.findall(r"### 投稿\n\n```text\n(.*?)\n```", md, re.S)


def build_system(prof: dict | None = None) -> str:
    """固定の文と見本 4 本だけからなる system prompt（ユーザーの入力も元記事も入れない）。"""
    texts = _sample_texts()
    if len(texts) != 4:
        raise RuntimeError(f"見本の投稿が 4 本でない: {len(texts)}")
    rules = RULES if prof is None else (
        profile.build_draft_rules(prof)
        + "\n\n以下は合意した見本 4 本の投稿の全文。見本は head と「▼ 要点」の形の手本で、見本の opinion は提言の口調の古い書き方なので倣わない（opinion は上の決まりと直し方の例に倣う）。"
    )
    # 見本も文の決まりに合わせてから渡す（見本の空白と文末に引っ張られないように。samples.md は合意した版のまま残す）
    return rules + "\n\n" + "\n\n".join(f"[見本 {i}]\n{house_style(t)}" for i, t in enumerate(texts, 1))


def _changed_lines(before: str, after: str) -> list[str]:
    sm = difflib.SequenceMatcher(a=before.split("\n"), b=after.split("\n"), autojunk=False)
    out = []
    for op, i1, i2, j1, j2 in sm.get_opcodes():
        if op == "equal":
            continue
        out += ["- " + x for x in sm.a[i1:i2]] + ["+ " + x for x in sm.b[j1:j2]]
    return out


def examples(edits: list[dict]) -> list[dict]:
    """直し方の例を候補ごとに 1 組へ畳む（最初に直す前の版 → ユーザーの最後の版）。新しく直した候補の順。"""
    out: dict[int, dict] = {}
    for e in edits:  # 新しい順。最初に出会った版が最後の版、最後に出会った版の直前が最初の版
        cur = out.setdefault(e["candidate_id"], {"after": e["after"]["text"]})
        cur["before"] = e["before"]["text"]
    return list(out.values())


def build_input(edits: list[dict], title: str, url: str, body: str, feedback: str | None = None) -> tuple[str, str | None]:
    """入力（stdin）と、直し方の例の部分の sha256（無ければ None）を返す。edits は store.edits の新しい順。
    feedback は実績の塊（feedback.draft_block）。直し方の例の後ろ、元記事の前に置く。None なら今までと同じ入力。"""
    blocks = []
    for e in examples(edits):
        if e["before"] == e["after"]:
            continue  # 返信だけを直した候補は例にしない
        blocks.append("\n".join(_changed_lines(e["before"], e["after"])))
        if len(blocks) == EXAMPLES_MAX:
            break
    while blocks and sum(len(b) for b in blocks) > EXAMPLES_CHARS:
        blocks.pop()  # 古い件から落とす
    parts, sha = [], None
    if blocks:
        ex = "[直し方の例]\nユーザーが AI の下書きをどう直したかの例（候補ごとに、直す前の版から最後の版への差分。" + \
             "- が消した行、+ が足した行）。特に opinion の行の直し方を倣う。書き方だけを倣い、例の内容・数字・固有名詞・本人の体験は使わない。\n" + \
             "\n".join(f"[例 {i}]\n{b}" for i, b in enumerate(blocks, 1))
        sha = hashlib.sha256(ex.encode()).hexdigest()
        parts.append(ex)
    if feedback:
        parts.append(feedback)
    parts.append(f"[元記事]\n題: {title}\nURL: {url}\n本文:\n{body[:BODY_MAX]}")
    return "\n\n".join(parts), sha


_TRACKING = re.compile(r"^utm_", re.I)


def strip_tracking(url: str) -> str:
    """返信の記事の URL から utm_* のクエリを外す。ほかのクエリと # の後は順を保って残す。URL でなければそのまま。"""
    from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
    u = url.strip()
    if not _REPLY.fullmatch(u):
        return url
    parts = urlsplit(u)
    if not parts.query:
        return u
    keep = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if not _TRACKING.match(k)]
    return urlunsplit(parts._replace(query=urlencode(keep)))


# 日本語の文字（かな・漢字・全角の記号）と、半角の英数字・記号の間の空白
_CJK = "　-ヿ㐀-鿿＀-￯"
_SP_AFTER_CJK = re.compile(rf"(?<=[{_CJK}])[  ]+(?=[!-~])")
_SP_BEFORE_CJK = re.compile(rf"(?<=[!-~])[  ]+(?=[{_CJK}])")
_END_MARKS = ("。", "！", "？", "!", "?")


def house_style(text: str) -> str:
    """投稿の文の決まり。箇条書き（「・」で始まる行）の末尾に「。」を付け、
    半角の英数字・記号と日本語の間の空白を外す。英字どうしの空白（Claude Code など）は残す。"""
    lines = []
    for line in text.split("\n"):
        line = _SP_BEFORE_CJK.sub("", _SP_AFTER_CJK.sub("", line))
        if line.startswith("・") and line.rstrip() != "・" and not line.rstrip().endswith(_END_MARKS):
            line = line.rstrip() + "。"
        lines.append(line)
    return "\n".join(lines)


NEEDS_CHECK = re.compile(r"【\s*要確認\s*】")


def unusable(out: dict, text: str) -> str | None:
    """候補に出さない下書きなら body_reason に書く理由を、出してよければ None を返す。
    モデルの申告（body_insufficient）を先に見て、次に決定的な網として「【要確認】」を見る。"""
    if out.get("body_insufficient") is True:
        return BODY_SHORT
    if NEEDS_CHECK.search(text):
        return BODY_NEEDS_CHECK
    return None


BODY_SHORT = "本文が足りない"  # モデルが body_insufficient で申告した
BODY_NEEDS_CHECK = "下書きに要確認"  # 申告は無いが、下書きに「【要確認】」が入った


def assemble(out: dict, source_url: str) -> tuple[str, str]:
    """LLM の欄をつないで投稿の全文と返信にする（SPEC 3.4.2）。文の決まり（house_style）を当て、返信の URL から utm_* を外す。"""
    head = re.sub(r"\s*\n\s*", " ", out["head"]).strip()
    text = head + "\n\n" + out["opinion"].strip() + "\n\n▼ 要点\n" + normalize(out["points"])
    return normalize(house_style(text)), normalize(strip_tracking(source_url))
