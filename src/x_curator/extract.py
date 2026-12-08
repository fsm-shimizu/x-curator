"""元記事の HTML から本文を取り出し、本文の状態を決める（SPEC S9・3.4.1、docs/CONTRACT.md 4 節）。

取り出しの規則は WORKS/spike/k2_s9.py の `extract` と同じ。
- `article` か `main` の中を優先する。`img` の `alt` と `figcaption` も含める。
  いちばん外の `article`・`main` を 1 つずつ別の塊として集め、いちばん長い塊を使う（2026-12-04。
  関連記事のカードが `article` を 1 枚ずつ持ち、本文は `article` の外にあるページで、カードを全部つないだ文を本文と
  取り違えた。webdesignerdepot.com）。
- nav・header・footer・aside・form・script・style・noscript・svg・button の中は捨てる。
- 優先した範囲が 1,500 字未満なら、ページ全体の文字に切り替える。
"""
import re
from html.parser import HTMLParser

MIN_BODY_CHARS = 1500

_SKIP = {"script", "style", "nav", "header", "footer", "aside", "form", "noscript", "svg", "button"}
_BLOCK = ("p", "li", "h1", "h2", "h3", "h4", "br", "tr", "figcaption", "div", "blockquote", "pre")

# Substack の有料の壁の印（取り出す前の HTML で見る。JSON が JS の文字列に包まれて引用符が \" になっていても当てる）。
# `write_comment_permissions` など別の欄の only_paid には当てない（無料の記事にも出る）。
_PAID = re.compile(r'"audience\\*"\s*:\s*\\*"only_paid\\*"')


class _Collector(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.skip = 0
        self.in_main = 0
        self.all = []
        self.blocks = []  # いちばん外の article・main ごとの文の断片

    def _add(self, s):
        self.all.append(s)
        if self.in_main:
            self.blocks[-1].append(s)

    def handle_starttag(self, tag, attrs):
        if tag in _SKIP:
            self.skip += 1
        if tag in ("article", "main"):
            if not self.in_main:
                self.blocks.append([])
            self.in_main += 1
        if self.skip:
            return
        if tag == "img":
            self._add(" " + (dict(attrs).get("alt") or "") + " ")
        if tag in _BLOCK:
            self._add("\n")

    def handle_endtag(self, tag):
        if tag in _SKIP and self.skip:
            self.skip -= 1
        if tag in ("article", "main") and self.in_main:
            self.in_main -= 1

    def handle_data(self, data):
        if not self.skip:
            self._add(data)


def _clean(parts):
    text = re.sub(r"\n\s*\n+", "\n", "".join(parts))
    return re.sub(r"[ \t ]+", " ", text).strip()


def extract(html: str) -> str:
    p = _Collector()
    p.feed(html)
    p.close()
    main = max((_clean(b) for b in p.blocks), key=len, default="")
    return main if len(main) >= MIN_BODY_CHARS else _clean(p.all)


_EXCERPT_END = ("…", "...")
EXCERPT_LINES = 3  # 末尾が「…」で切れた行がこの数以上あれば、関連記事のカードの一覧の形とみる


def substantive_len(text: str) -> int:
    """本文らしい字数。カードの一覧の形（末尾が「…」で切れた抜粋の行が EXCERPT_LINES 行以上）なら、抜粋の行と
    2 回目以降に出た同じ行（カードの題は 2 回出る）を数えない。そうでなければ len(text) のまま。
    2026-12-04：本番の ok の本文 133 本で、2 行以下に絞らないと本物の短い記事（uxdesign.cc、1 行だけ「…」）も落ちた。"""
    lines = [x.strip() for x in text.split("\n")]
    if sum(x.endswith(_EXCERPT_END) for x in lines) < EXCERPT_LINES:
        return len(text)
    seen, n = set(), 0
    for line in lines:
        if not line or line in seen or line.endswith(_EXCERPT_END):
            continue
        seen.add(line)
        n += len(line) + 1  # 改行の分も数える（len(text) とそろえる）
    return n


def body_status(html: str, text: str, content_len, source_id: str):
    """("ok", None)・("none", "短い")・("none", "有料") のどれかを返す。

    有料の印を先に見て、次に字数を見る。`content_len` と `source_id` は、有料の印が無い
    情報源の暫定の規則を足すときのために受け取る（今は使わない）。
    取得の失敗は決めない（呼び出し側が `fetch_article` の `ok=False` から決める）。
    """
    if _PAID.search(html):
        return ("none", "有料")
    if len(text) < MIN_BODY_CHARS or substantive_len(text) < MIN_BODY_CHARS:
        return ("none", "短い")
    return ("ok", None)
