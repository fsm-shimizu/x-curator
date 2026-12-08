"""Web サイトの RSS / Atom フィード自動検出と即時検証（SPEC_oss 2.2）。

- すべての取得は fetch.fetch（SSRF 防御：http/https 限定・プライベート IP 拒否）を通す。
- 見つからない場合は即時に DiscoveryError（status=422）を投げ、DB にゴミを登録しない。
"""
import html
import re
from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit

from x_curator import fetch, sources

FEED_TYPES = {
    "application/rss+xml",
    "application/atom+xml",
    "application/rdf+xml",
    "application/xml",
    "text/xml",
}
COMMON_PATHS = ("/feed", "/rss.xml", "/atom.xml", "/feed.xml", "/index.xml")
MAX_LINK_PROBES = 3
DEFAULT_UA = "Mozilla/5.0 (compatible; x-curator/1.0)"


class DiscoveryError(Exception):
    def __init__(self, message: str, *, status: int = 422):
        super().__init__(message)
        self.message = message
        self.status = status


class _FeedLinkParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.links: list[str] = []
        self._in_title = False
        self._title_parts: list[str] = []

    def handle_starttag(self, tag, attrs):
        t = tag.lower()
        if t == "link":
            a = {k.lower(): (v or "") for k, v in attrs}
            rels = {r.lower() for r in a.get("rel", "").split()}
            typ = a.get("type", "").split(";", 1)[0].strip().lower()
            href = a.get("href", "").strip()
            if "alternate" in rels and typ in FEED_TYPES and href:
                self.links.append(href)
        elif t == "title" and not self._title_parts:
            self._in_title = True

    def handle_data(self, data):
        if self._in_title:
            self._title_parts.append(data)

    def handle_endtag(self, tag):
        if tag.lower() == "title":
            self._in_title = False

    @property
    def page_title(self) -> str:
        return re.sub(r"\s+", " ", "".join(self._title_parts)).strip()


def _extract_feed_title(raw: bytes, fallback: str) -> str:
    root = sources._parse_xml(raw)
    for el in root.iter():
        if sources._local(el.tag) == "title":
            t = html.unescape("".join(el.itertext())).strip()
            if t:
                return re.sub(r"\s+", " ", t)[:120]
    return fallback[:120]


def _default_fetcher(url: str) -> tuple[bytes, str]:
    r = fetch.fetch_article(url, user_agent=DEFAULT_UA, timeout=8)
    if not r["ok"]:
        err = str(r.get("error") or "取得に失敗しました")
        status = 400 if any(k in err for k in ("address", "scheme", "スキーム", "プライベート", "loopback", "許していない", "IP", "ホスト", "不許可", "接続先")) else 422
        raise DiscoveryError(
            "この URL には接続できません（安全のため拒否されました）" if status == 400 else f"サイトに接続できませんでした（{err}）",
            status=status,
        )
    return r["text"].encode("utf-8"), r["final_url"]


def _try_parse_feed(raw: bytes) -> bool:
    try:
        sources._parse_xml(raw)
        return True
    except ValueError:
        return False


def make_source_id(feed_url: str, existing_ids: set[str]) -> str:
    p = urlsplit(feed_url)
    host = (p.hostname or "site").lower().removeprefix("www.")
    base = re.sub(r"[^a-z0-9]+", "-", host).strip("-") or "site"
    if base not in existing_ids:
        return base
    n = 2
    while f"{base}-{n}" in existing_ids:
        n += 1
    return f"{base}-{n}"


def discover_feed(url: str, *, fetcher=None, max_probe: int = 5) -> dict:
    """URL から RSS / Atom フィードを即時検出・検証して返す。見つからなければ DiscoveryError。"""
    if not isinstance(url, str) or not url.strip():
        raise DiscoveryError("URL を入力してください", status=400)
    u = url.strip()
    p = urlsplit(u)
    if p.scheme not in ("http", "https") or not p.netloc:
        raise DiscoveryError("http:// または https:// で始まる URL を入力してください", status=400)
    get = fetcher or _default_fetcher
    try:
        raw, final_url = get(u)
    except DiscoveryError:
        raise
    except Exception as e:
        raise DiscoveryError(f"サイトに接続できませんでした（{type(e).__name__}）", status=422) from None

    fallback_name = (urlsplit(final_url).hostname or p.hostname or "site").removeprefix("www.")
    if _try_parse_feed(raw):
        return {
            "site_url": u,
            "feed_url": final_url,
            "name": _extract_feed_title(raw, fallback_name),
            "kind": "feed",
            "window": "prev_day",
        }

    # HTML から <link rel="alternate"> を探す
    parser = _FeedLinkParser()
    try:
        parser.feed(raw.decode("utf-8", errors="replace"))
        parser.close()
    except Exception:
        pass

    tried = {u, final_url}
    link_candidates = []
    for href in parser.links:
        cand = urljoin(final_url, href)
        cp = urlsplit(cand)
        if cp.scheme in ("http", "https") and cp.netloc and cand not in tried:
            link_candidates.append(cand)
            tried.add(cand)

    for cand in link_candidates[:MAX_LINK_PROBES]:
        try:
            fraw, ffinal = get(cand)
        except Exception:
            continue
        if _try_parse_feed(fraw):
            name = _extract_feed_title(fraw, parser.page_title or fallback_name)
            return {
                "site_url": u,
                "feed_url": ffinal,
                "name": name,
                "kind": "feed",
                "window": "prev_day",
            }

    # <link> で見つからなければ同一オリジンの定番パスを探索
    fp = urlsplit(final_url)
    origin = f"{fp.scheme}://{fp.netloc}"
    for path in COMMON_PATHS[:max_probe]:
        cand = origin + path
        if cand in tried:
            continue
        tried.add(cand)
        try:
            fraw, ffinal = get(cand)
        except Exception:
            continue
        if _try_parse_feed(fraw):
            name = _extract_feed_title(fraw, parser.page_title or fallback_name)
            return {
                "site_url": u,
                "feed_url": ffinal,
                "name": name,
                "kind": "feed",
                "window": "prev_day",
            }

    raise DiscoveryError(
        "このサイトから RSS / Atom フィードが見つかりませんでした。フィードの URL を直接入力してください。",
        status=422,
    )
