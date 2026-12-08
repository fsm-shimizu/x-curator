"""情報源の読み手（SPEC 3.1・S10、docs/CONTRACT.md 1・2 節）。

応答の `raw` を読んで、時間の範囲の内の記事を 7 つの鍵の `dict` で返す。範囲の外の記事も形の壊れた記事も黙って捨て、
応答全体が解析できないときだけ `ValueError` を投げる。ネットワークには出ない（TLDR の号のページは `fetch_page` で受ける）。
"""
import html
import json
import re
import xml.etree.ElementTree as ET
from datetime import datetime, time, timedelta, timezone
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit

UTC = timezone.utc
JST = timezone(timedelta(hours=9))

_ATOM = "http://www.w3.org/2005/Atom"
_DC = "http://purl.org/dc/elements/1.1/"
_CONTENT = "http://purl.org/rss/1.0/modules/content/"
_HATENA = "http://www.hatena.ne.jp/info/xmlns#"
_RSS = ("", "http://purl.org/rss/1.0/")  # RSS 2.0 と RSS 1.0（はてなの RDF）の要素の名前空間
_TAG = re.compile(r"<[^>]*>")
_EXCERPT_MAX = 300


# --- 共通 --------------------------------------------------------------------


def _check_now(now):
    if not isinstance(now, datetime) or now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("now は timezone 付きの datetime で渡す")


def _window(entry, now):
    """時間の範囲 [lo, hi)。`24-72h` は掲載から 24〜72 時間、`prev_day` は日本時間の前日 0:00〜24:00。"""
    window = entry.get("window")
    if window == "24-72h":
        return now - timedelta(hours=72), now - timedelta(hours=24)
    if window == "prev_day":
        day = now.astimezone(JST).date() - timedelta(days=1)
        lo = datetime.combine(day, time(0), tzinfo=JST)
        return lo, lo + timedelta(days=1)
    raise ValueError(f"window が分からない: {window!r}")


def _parse_date(value):
    """ISO 8601 か RFC 822 の日時を UTC・秒までの datetime にする。読めなければ None。"""
    if not isinstance(value, str):
        return None
    s = value.strip()
    try:
        d = datetime.fromisoformat(s)
    except ValueError:
        try:
            d = parsedate_to_datetime(s)
        except (TypeError, ValueError, IndexError, OverflowError):
            return None
    if d.tzinfo is None:
        d = d.replace(tzinfo=UTC)
    return d.astimezone(UTC).replace(microsecond=0)


def _url_ok(url):
    if not isinstance(url, str):
        return None
    u = url.strip()
    try:
        p = urlsplit(u)
    except ValueError:
        return None
    return u if p.scheme in ("http", "https") and p.netloc else None


def _title(value):
    if not isinstance(value, str):
        return None
    t = html.unescape(value).strip()
    return t or None


def _excerpt(value):
    if not value:
        return ""
    return re.sub(r"\s+", " ", html.unescape(_TAG.sub("", value))).strip()[:_EXCERPT_MAX]


def _content_len(value):
    """タグを外した字数（コードポイント）。中身が無ければ None。"""
    if not value or not value.strip():
        return None
    return len(_TAG.sub("", value))


def _int(value):
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _article(url, title, source_id, score, published, excerpt="", content_len=None):
    return {
        "source_url": url,
        "title": title,
        "source_id": source_id,
        "score": score,
        "published_at": published.isoformat(),
        "excerpt": excerpt,
        "content_len": content_len,
    }


def _load_json(raw):
    try:
        return json.loads(raw)
    except (ValueError, RecursionError) as e:
        raise ValueError(f"JSON を解析できない: {e}") from e


# --- HN・Lobsters -----------------------------------------------------------------


def _read_hn(entry, raw, lo, hi):
    data = _load_json(raw)
    if not isinstance(data, dict) or not isinstance(data.get("hits"), list):
        raise ValueError("HN の応答に hits の配列が無い")
    out = []
    for h in data["hits"]:
        if not isinstance(h, dict):
            continue
        url, title = _url_ok(h.get("url")), _title(h.get("title"))
        points, created = _int(h.get("points")), _int(h.get("created_at_i"))
        if not (url and title) or points is None or created is None:
            continue
        try:
            published = datetime.fromtimestamp(created, UTC)
        except (OverflowError, OSError, ValueError):
            continue
        if lo <= published < hi:
            out.append(_article(url, title, entry["id"], points, published))
    return out


def _read_lobsters(entry, raw, lo, hi):
    data = _load_json(raw)
    if not isinstance(data, list):
        raise ValueError("Lobsters の応答が配列でない")
    out = []
    for s in data:
        if not isinstance(s, dict):
            continue
        url, title = _url_ok(s.get("url")), _title(s.get("title"))
        score, published = _int(s.get("score")), _parse_date(s.get("created_at"))
        if not (url and title) or score is None or published is None:
            continue
        if lo <= published < hi:
            out.append(_article(url, title, entry["id"], score, published))
    return out


# --- RSS・Atom・はてな（RDF）------------------------------------------------------------


def _local(tag):
    return tag.rsplit("}", 1)[-1]


def _tags(name, namespaces):
    return {f"{{{ns}}}{name}" if ns else name for ns in namespaces}


def _child(el, name, namespaces):
    wanted = _tags(name, namespaces)
    for c in el:
        if c.tag in wanted:
            return c
    return None


def _child_text(el, name, namespaces):
    c = _child(el, name, namespaces)
    return None if c is None else "".join(c.itertext())


def _parse_xml(raw):
    # 実体の宣言を含む応答は解析の前に断る。expat 2.7.4 は実体の爆弾を増幅の上限で止め、外部実体も読まないが、
    # その守りを expat の版に頼らないため（18 の情報源はどれも実体を宣言しない。2026-12-01 に実測）
    data = raw if isinstance(raw, bytes) else raw.encode()
    probe = data
    if data[:2] in (b"\xff\xfe", b"\xfe\xff") or b"\x00" in data[:4]:  # UTF-16 の XML は文字にしてから見る
        probe = data.decode("utf-16", errors="ignore").encode("utf-8", errors="ignore")
    if b"<!ENTITY" in probe:
        raise ValueError("XML の実体の宣言を含む応答は読まない")
    try:
        root = ET.fromstring(raw)
    except (ET.ParseError, ValueError, RecursionError) as e:
        raise ValueError(f"XML を解析できない: {e}") from e
    if _local(root.tag) not in ("rss", "feed", "RDF"):
        raise ValueError(f"RSS・Atom でない（根の要素が {_local(root.tag)}）")
    return root


def _atom_link(entry_el):
    for c in entry_el:
        if c.tag == f"{{{_ATOM}}}link" and c.get("rel") in (None, "", "alternate"):
            return c.get("href")
    return None


def _feed_entries(raw):
    """応答の項目を、読み手に共通の欄（title・link・date・summary・content・bookmark）にそろえて返す。"""
    root = _parse_xml(raw)
    entries = []
    for el in root.iter():
        name = _local(el.tag)
        if name == "item":
            ns = _RSS
            date = None
            for field, nss in (("pubDate", _RSS), ("published", _RSS), ("date", (_DC,)), ("updated", _RSS)):
                text = _child_text(el, field, nss)
                date = _parse_date(text) if text else None
                if date is not None:
                    break
            link = _child_text(el, "link", ns)
            summary = _child_text(el, "description", ns)
            content = _child_text(el, "encoded", (_CONTENT,))
            bookmark = _child_text(el, "bookmarkcount", (_HATENA,))
        elif name == "entry" and el.tag == f"{{{_ATOM}}}entry":
            ns = (_ATOM,)
            date = None
            for field in ("published", "updated"):
                text = _child_text(el, field, ns)
                date = _parse_date(text) if text else None
                if date is not None:
                    break
            link = _atom_link(el)
            summary = _child_text(el, "summary", ns)
            content = _child_text(el, "content", ns)
            bookmark = None
        else:
            continue
        entries.append(
            {
                "title": _title(_child_text(el, "title", ns)),
                "link": _url_ok(link),
                "date": date,
                "summary": summary,
                "content": content,
                "bookmark": bookmark,
            }
        )
    return entries


def _read_feed(entry, raw, lo, hi, with_bookmark):
    out = []
    for e in _feed_entries(raw):
        if not (e["title"] and e["link"]) or e["date"] is None or not lo <= e["date"] < hi:
            continue
        score = None
        if with_bookmark:  # はてな: ブックマーク数が無い・数でない項目は形が壊れているので捨てる
            try:
                score = int(e["bookmark"].strip())
            except (AttributeError, ValueError):
                continue
        out.append(
            _article(e["link"], e["title"], entry["id"], score, e["date"], _excerpt(e["summary"]), _content_len(e["content"]))
        )
    return out


# --- TLDR ----------------------------------------------------------------------------


class _IssueLinks(HTMLParser):
    """号のページから、見出し（h3）を持つ `<a>` の (href, 見出しの文字) を集める。"""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.links = []
        self._href = None
        self._title = None
        self._head = None

    def handle_starttag(self, tag, attrs):
        if tag == "a":
            self._href, self._title, self._head = dict(attrs).get("href"), None, None
        elif tag == "h3" and self._href is not None and self._title is None:
            self._head = []

    def handle_data(self, data):
        if self._head is not None:
            self._head.append(data)

    def handle_endtag(self, tag):
        if tag == "h3" and self._head is not None:
            self._title = re.sub(r"\s+", " ", "".join(self._head)).strip()
            self._head = None
        elif tag == "a":
            if self._href and self._title:
                self.links.append((self._href, self._title))
            self._href = self._title = self._head = None


def _is_tldr_host(url):
    host = (urlsplit(url).hostname or "").lower()
    return host == "tldr.tech" or host.endswith(".tldr.tech")


def _read_tldr(entry, raw, lo, hi, fetch_page):
    out = []
    for issue in _feed_entries(raw):
        if issue["link"] is None or issue["date"] is None or not lo <= issue["date"] < hi:
            continue
        if fetch_page is None:
            raise ValueError("TLDR の読み手には fetch_page が要る")
        page = fetch_page(issue["link"])
        parser = _IssueLinks()
        parser.feed(page.decode("utf-8", "replace") if isinstance(page, (bytes, bytearray)) else page)
        parser.close()
        for href, title in parser.links:
            url = _url_ok(urljoin(issue["link"], href.strip()))
            if url is None or _is_tldr_host(url) or "Sponsor" in title:
                continue
            out.append(_article(url, title, entry["id"], None, issue["date"]))
    return out


# --- 入口 ----------------------------------------------------------------------------


def source_url_for(entry: dict, now: datetime) -> str:
    """HN の URL の `{start}`・`{end}` を `now-72h`・`now-24h` の UNIX 秒で埋める。ほかの kind は `url` のまま。"""
    _check_now(now)
    if entry["kind"] != "hn":
        return entry["url"]
    start = int((now - timedelta(hours=72)).timestamp())
    end = int((now - timedelta(hours=24)).timestamp())
    return entry["url"].replace("{start}", str(start)).replace("{end}", str(end))


def read_source(entry: dict, raw: bytes, now: datetime, fetch_page=None) -> list:
    _check_now(now)
    lo, hi = _window(entry, now)
    kind = entry["kind"]
    if kind == "hn":
        return _read_hn(entry, raw, lo, hi)
    if kind == "lobsters":
        return _read_lobsters(entry, raw, lo, hi)
    if kind == "hatena":
        return _read_feed(entry, raw, lo, hi, with_bookmark=True)
    if kind == "feed":
        return _read_feed(entry, raw, lo, hi, with_bookmark=False)
    if kind == "tldr":
        return _read_tldr(entry, raw, lo, hi, fetch_page)
    raise ValueError(f"kind が分からない: {kind!r}")


_DROPPED_PARAM = re.compile(r"^(utm_.*|ref|source)$", re.I)


def url_key(url: str) -> str:
    """URL の鍵（SPEC 3.1）。スキームを https に、ホストを小文字に、末尾の `/` と `utm_*`・`ref`・`source` のクエリを外す。"""
    p = urlsplit(url.strip())
    query = "&".join(kv for kv in p.query.split("&") if kv and not _DROPPED_PARAM.match(kv.split("=", 1)[0]))
    key = "https://" + p.netloc.lower() + p.path.rstrip("/")
    if query:
        key += "?" + query
    if p.fragment:
        key += "#" + p.fragment
    return key
