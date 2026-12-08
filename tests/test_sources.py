"""情報源の読み手（SPEC 3.1・S10、A1・A2 の読み手の部分・A3 の url_key の部分）。docs/CONTRACT.md 1・2 節に合わせる。

fixtures は 2026-12-01 に実物から保存した応答。範囲の内と外の記事がそれぞれ 1 本以上あるように、情報源ごとに
`now` を固定する（読み手は実行の時刻を引数で受ける）。各情報源の「範囲の内の本数」は、読み手とは別に、
fixtures の日付を日本時間の日にちで数えて決めた値を固定している。
"""
import json
import re
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from x_curator.sources import read_source, source_url_for, url_key

ROOT = Path(__file__).resolve().parent.parent
FIX = ROOT / "tests" / "fixtures" / "sources"
CONFIG = json.loads((ROOT / "config" / "sources.json").read_text(encoding="utf-8"))
ENTRY = {e["id"]: e for e in CONFIG["sources"]}
UTC = timezone.utc
JST = timezone(timedelta(hours=9))

KEYS = {"source_url", "title", "source_id", "score", "published_at", "excerpt", "content_len"}
ISO = re.compile(r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\+00:00$")


def fixture(name):
    return (FIX / name).read_bytes()


def ts(s):
    return datetime.fromisoformat(s)


def jst_noon_after(y, m, d):
    """日本時間の (y, m, d) の次の日の正午。`prev_day` の情報源はこの now で (y, m, d) の 1 日を読む。"""
    return datetime(y, m, d, 12, tzinfo=JST) + timedelta(days=1)


# HN・Lobsters の 24-72h の now。Lobsters の見本（CONTRACT 1 節の Roc の記事）が範囲の内に入る時刻にしてある
NOW_HN = datetime(2026, 12, 1, 18, tzinfo=UTC)

# (id, 読む日（日本時間）, 範囲の内の本数)。本数は fixtures の日付を別の道具で数えた値
FEED_CASES = [
    ("hatena", (2026, 11, 30), 16),
    ("sidebar", (2026, 11, 30), 5),
    ("dataengineeringweekly", (2026, 11, 30), 1),
    ("lennys", (2026, 11, 29), 2),
    ("seroundtable", (2026, 11, 30), 9),
    ("nngroup", (2026, 11, 21), 2),
    ("uxcollective", (2026, 11, 28), 4),
    ("smashing", (2026, 11, 17), 2),
    ("motherduck", (2026, 11, 24), 1),
    ("simonwillison", (2026, 11, 24), 5),
    ("latentspace", (2026, 11, 28), 2),
    ("leaddev", (2026, 11, 30), 2),
    ("pragmaticengineer", (2026, 11, 26), 1),
    # 2026-12-04 に保存した AI のニュースサイト 8 件
    ("techcrunch-ai", (2026, 12, 3), 7),
    ("the-decoder", (2026, 12, 3), 7),
    ("openai-news", (2026, 12, 2), 6),
    ("mittr-ai", (2026, 12, 1), 5),
    ("huggingface", (2026, 12, 3), 2),
    ("verge-ai", (2026, 12, 4), 9),
    ("arstechnica-ai", (2026, 12, 1), 4),
    ("google-ai", (2026, 12, 1), 2),
]
FEED_FILE = {e["id"]: e["id"] + ".xml" for e in CONFIG["sources"]}

TLDR_CASES = [("tldr-design", 15), ("tldr-marketing", 10), ("tldr-data", 14), ("tldr-ai", 16)]
TLDR_ISSUE = {
    "tldr-design": "https://tldr.tech/design/2026-11-30",
    "tldr-marketing": "https://tldr.tech/marketing/2026-11-30",
    "tldr-data": "https://tldr.tech/data/2026-11-30",
    "tldr-ai": "https://tldr.tech/ai/2026-11-30",
}
NOW_TLDR = jst_noon_after(2026, 11, 30)


def count_items(raw):
    return len(re.findall(rb"<(?:item|entry)[ >]", raw))


def assert_article(tc, a, source_id=None):
    tc.assertEqual(set(a), KEYS)
    tc.assertIsInstance(a["source_url"], str)
    tc.assertRegex(a["source_url"], r"^https?://[^/\s]+")
    tc.assertIsInstance(a["title"], str)
    tc.assertTrue(a["title"])
    tc.assertEqual(a["title"], a["title"].strip())
    tc.assertIsInstance(a["source_id"], str)
    if source_id is not None:
        tc.assertEqual(a["source_id"], source_id)
    tc.assertTrue(a["score"] is None or (isinstance(a["score"], int) and not isinstance(a["score"], bool)))
    tc.assertRegex(a["published_at"], ISO)
    tc.assertIsInstance(a["excerpt"], str)
    tc.assertLessEqual(len(a["excerpt"]), 300)
    tc.assertTrue(a["content_len"] is None or (isinstance(a["content_len"], int) and not isinstance(a["content_len"], bool)))


def rss(*items, ns=""):
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<rss version="2.0" xmlns:content="http://purl.org/rss/1.0/modules/content/" '
        'xmlns:dc="http://purl.org/dc/elements/1.1/" xmlns:atom="http://www.w3.org/2005/Atom"' + ns + ">"
        "<channel><title>t</title><link>https://e.example</link>" + "".join(items) + "</channel></rss>"
    ).encode("utf-8")


def item(title="T", link="https://e.example/a", pub="Sun, 29 Nov 2026 03:00:00 GMT", desc=None, encoded=None, extra=""):
    s = "<item>"
    if title is not None:
        s += f"<title>{title}</title>"
    if link is not None:
        s += f"<link>{link}</link>"
    if pub is not None:
        s += f"<pubDate>{pub}</pubDate>"
    if desc is not None:
        s += f"<description>{desc}</description>"
    if encoded is not None:
        s += f"<content:encoded>{encoded}</content:encoded>"
    return s + extra + "</item>"


FEED = {"id": "x", "kind": "feed", "url": "https://e.example/feed", "window": "prev_day", "min_score": None}
NOW_FEED = datetime(2026, 11, 30, 12, tzinfo=JST)  # 前日 = 日本時間の 2026-11-29


def read_feed(raw, now=NOW_FEED):
    return read_source(FEED, raw, now)


class SourceUrlFor(unittest.TestCase):
    def test_hn_fills_start_and_end_from_now(self):
        # now-72h = 2026-11-28T18:00Z = 1795888800、now-24h = 2026-11-30T18:00Z = 1796061600
        url = source_url_for(ENTRY["hn"], NOW_HN)
        self.assertNotIn("{", url)
        self.assertEqual(url, ENTRY["hn"]["url"].replace("{start}", "1795888800").replace("{end}", "1796061600"))
        self.assertIn("created_at_i%3E1795888800", url)
        self.assertIn("created_at_i%3C1796061600", url)

    def test_hn_url_does_not_depend_on_the_timezone_of_now(self):
        self.assertEqual(source_url_for(ENTRY["hn"], NOW_HN), source_url_for(ENTRY["hn"], NOW_HN.astimezone(JST)))

    def test_other_kinds_return_the_url_as_is(self):
        others = [e for e in CONFIG["sources"] if e["kind"] != "hn"]
        self.assertEqual(len(others), 26)  # 2026-12-04 に AI のニュースサイト 9 件を足した
        for e in others:
            self.assertEqual(source_url_for(e, NOW_HN), e["url"], e["id"])

    def test_naive_now_is_rejected(self):
        with self.assertRaises(ValueError):
            source_url_for(ENTRY["hn"], datetime(2026, 12, 1, 18))


class HnReader(unittest.TestCase):
    def test_returns_only_the_hits_inside_the_window(self):
        raw = fixture("hn.json")
        hits = json.loads(raw)["hits"]
        lo, hi = NOW_HN - timedelta(hours=72), NOW_HN - timedelta(hours=24)
        inside = [h for h in hits if lo <= datetime.fromtimestamp(h["created_at_i"], UTC) < hi]
        # 前提: 範囲の内と外の両方がある（空振りの防止）
        self.assertGreater(len(inside), 0)
        self.assertGreater(len(hits) - len(inside), 0)
        got = read_source(ENTRY["hn"], raw, NOW_HN)
        self.assertEqual(len(got), 30)
        self.assertEqual([a["source_url"] for a in got], [h["url"] for h in inside])
        for a in got:
            assert_article(self, a, "hn")
            self.assertTrue(lo <= ts(a["published_at"]) < hi)

    def test_first_article_has_all_seven_keys_from_the_hit(self):
        got = read_source(ENTRY["hn"], fixture("hn.json"), NOW_HN)
        self.assertEqual(
            got[0],
            {
                "source_url": "https://www.jannis.io/why-i-cant-sell-you-a-eur1-email-inbox/",
                "title": "Why I can't sell you a €1 email inbox",
                "source_id": "hn",
                "score": 964,
                "published_at": "2026-11-29T18:35:02+00:00",
                "excerpt": "",
                "content_len": None,
            },
        )

    def test_window_is_closed_at_the_start_and_open_at_the_end(self):
        lo, hi = int((NOW_HN - timedelta(hours=72)).timestamp()), int((NOW_HN - timedelta(hours=24)).timestamp())
        hits = [
            {"title": f"t{t}", "url": f"https://e.example/{t}", "points": 300, "created_at_i": t}
            for t in (lo - 1, lo, hi - 1, hi)
        ]
        got = read_source(ENTRY["hn"], json.dumps({"hits": hits}).encode(), NOW_HN)
        self.assertEqual([a["title"] for a in got], [f"t{lo}", f"t{hi - 1}"])

    def test_hits_without_a_usable_url_or_shape_are_dropped_silently(self):
        t = int((NOW_HN - timedelta(hours=30)).timestamp())
        good = {"title": "ok", "url": "https://e.example/ok", "points": 250, "created_at_i": t}
        bad = [
            {**good, "url": None},  # Ask HN など
            {k: v for k, v in good.items() if k != "url"},
            {**good, "url": ""},
            {**good, "url": "ftp://e.example/x"},
            {**good, "url": "javascript:alert(1)"},
            {**good, "title": ""},
            {k: v for k, v in good.items() if k != "title"},
            {**good, "points": None},
            {k: v for k, v in good.items() if k != "points"},
            {**good, "created_at_i": "soon"},
            {k: v for k, v in good.items() if k != "created_at_i"},
            "not a dict",
            None,
        ]
        raw = json.dumps({"hits": bad + [good]}).encode()
        got = read_source(ENTRY["hn"], raw, NOW_HN)
        self.assertEqual([a["title"] for a in got], ["ok"])

    def test_title_entities_are_decoded_and_trimmed(self):
        t = int((NOW_HN - timedelta(hours=30)).timestamp())
        hit = {"title": "  Q&amp;A: it&#x27;s  ", "url": "https://e.example/q", "points": 250, "created_at_i": t}
        got = read_source(ENTRY["hn"], json.dumps({"hits": [hit]}).encode(), NOW_HN)
        self.assertEqual(got[0]["title"], "Q&A: it's")

    def test_a_response_with_no_hits_in_the_window_is_an_empty_list_not_an_error(self):
        self.assertEqual(read_source(ENTRY["hn"], b'{"hits": []}', NOW_HN), [])


class LobstersReader(unittest.TestCase):
    def test_returns_only_the_stories_inside_the_window(self):
        raw = fixture("lobsters.json")
        data = json.loads(raw)
        got = read_source(ENTRY["lobsters"], raw, NOW_HN)
        lo, hi = NOW_HN - timedelta(hours=72), NOW_HN - timedelta(hours=24)
        with_url = [x for x in data if x["url"]]
        self.assertEqual(len(data), 25)
        self.assertEqual(len(with_url), 24)  # 1 本は url が空の自己投稿
        self.assertEqual(len(got), 20)
        self.assertLess(len(got), len(with_url))  # 範囲の外がある
        for a in got:
            assert_article(self, a, "lobsters")
            self.assertTrue(lo <= ts(a["published_at"]) < hi)
        self.assertNotIn("What are you doing this week?", [a["title"] for a in got])

    def test_contract_example_is_returned_exactly(self):
        got = read_source(ENTRY["lobsters"], fixture("lobsters.json"), NOW_HN)
        roc = [a for a in got if a["source_url"] == "https://rtfeldman.com/roc-0.1.0"]
        self.assertEqual(
            roc,
            [
                {
                    "source_url": "https://rtfeldman.com/roc-0.1.0",
                    "title": "Roc version 0.1.0, eight years in the making",
                    "source_id": "lobsters",
                    "score": 126,
                    "published_at": "2026-11-30T12:52:37+00:00",
                    "excerpt": "",
                    "content_len": None,
                }
            ],
        )

    def test_offset_dates_are_converted_to_utc_and_seconds_are_truncated(self):
        base = {"title": "t", "url": "https://e.example/t", "score": 40}
        raw = json.dumps([{**base, "created_at": "2026-11-30T06:52:37.999-06:00"}]).encode()
        got = read_source(ENTRY["lobsters"], raw, NOW_HN)
        self.assertEqual(got[0]["published_at"], "2026-11-30T12:52:37+00:00")

    def test_stories_without_url_score_title_or_date_are_dropped_silently(self):
        good = {"title": "ok", "url": "https://e.example/ok", "score": 40, "created_at": "2026-11-30T06:00:00.000-06:00"}
        bad = [
            {**good, "url": ""},
            {**good, "url": None},
            {**good, "url": "ftp://e.example/x"},
            {**good, "title": " "},
            {**good, "score": None},
            {k: v for k, v in good.items() if k != "score"},
            {**good, "created_at": "yesterday"},
            {k: v for k, v in good.items() if k != "created_at"},
            "x",
        ]
        got = read_source(ENTRY["lobsters"], json.dumps(bad + [good]).encode(), NOW_HN)
        self.assertEqual([a["title"] for a in got], ["ok"])


class FeedReaders(unittest.TestCase):
    def test_each_feed_returns_only_the_articles_in_the_window(self):
        # 前提: 表が設定の情報源を過不足なく覆う（hn・lobsters・tldr は別のテスト）
        ids = {c[0] for c in FEED_CASES} | {"hn", "lobsters"} | {c[0] for c in TLDR_CASES}
        self.assertEqual(ids, set(ENTRY))
        self.assertEqual(len(ids), 27)
        self.assertEqual(len(FEED_CASES), 21)
        for sid, (y, m, d), expected in FEED_CASES:
            raw = fixture(FEED_FILE[sid])
            total = count_items(raw)
            self.assertGreater(expected, 0, sid)
            self.assertGreater(total, expected, sid)  # 前提: 範囲の外の記事もある
            lo = datetime(y, m, d, tzinfo=JST)
            hi = lo + timedelta(days=1)
            got = read_source(ENTRY[sid], raw, jst_noon_after(y, m, d))
            self.assertEqual(len(got), expected, sid)
            for a in got:
                assert_article(self, a, sid)
                self.assertTrue(lo <= ts(a["published_at"]) < hi, (sid, a["published_at"]))

    def test_the_same_feed_read_on_another_day_gives_a_different_set(self):
        raw = fixture("sidebar.xml")
        a = read_source(ENTRY["sidebar"], raw, jst_noon_after(2026, 11, 30))
        b = read_source(ENTRY["sidebar"], raw, jst_noon_after(2026, 11, 27))
        self.assertEqual((len(a), len(b)), (5, 5))
        self.assertFalse({x["source_url"] for x in a} & {x["source_url"] for x in b})

    def test_rss_with_content_encoded_example_from_the_contract(self):
        got = read_source(ENTRY["lennys"], fixture("lennys.xml"), jst_noon_after(2026, 11, 29))
        self.assertEqual(
            [a["published_at"] for a in got],
            ["2026-11-29T13:31:32+00:00", "2026-11-28T21:00:32+00:00"],
        )
        community = got[1]
        self.assertEqual(community["source_url"], "https://www.lennysnewsletter.com/p/community-wisdom-getting-hired-for")
        self.assertTrue(community["title"].startswith("🧠 Community Wisdom: Getting hired for a lower-level role"))
        self.assertEqual(community["source_id"], "lennys")
        self.assertIsNone(community["score"])
        self.assertEqual(community["excerpt"], "Community Wisdom 307")
        self.assertEqual(community["content_len"], 290)

    def test_rss_without_content_encoded_has_no_content_len(self):
        got = read_source(ENTRY["seroundtable"], fixture("seroundtable.xml"), jst_noon_after(2026, 11, 30))
        self.assertEqual(len(got), 9)
        self.assertTrue(all(a["content_len"] is None for a in got))
        self.assertTrue(any(a["excerpt"] for a in got))

    def test_atom_feed_is_read(self):
        got = read_source(ENTRY["simonwillison"], fixture("simonwillison.xml"), jst_noon_after(2026, 11, 24))
        self.assertEqual(len(got), 5)
        first = got[0]
        self.assertEqual(first["title"], "datasette-charts 0.2a1")
        self.assertEqual(first["source_url"], "https://simonwillison.net/2026/Nov/24/datasette-charts-2/")
        self.assertEqual(first["published_at"], "2026-11-24T06:07:19+00:00")
        self.assertIsNone(first["score"])
        self.assertIsNone(first["content_len"])
        self.assertTrue(first["excerpt"].startswith("Release: datasette-charts 0.2a1"))
        self.assertNotIn("<", first["excerpt"])

    def test_hatena_uses_the_bookmark_count_as_score(self):
        got = read_source(ENTRY["hatena"], fixture("hatena.xml"), jst_noon_after(2026, 11, 30))
        self.assertEqual(len(got), 16)
        first = got[0]
        self.assertEqual(first["source_url"], "https://blog.tinect.jp/?p=91634")
        self.assertEqual(first["title"], "「目的」って、そんなに重要ですか？")
        self.assertEqual(first["score"], 71)
        self.assertEqual(first["published_at"], "2026-11-30T01:16:00+00:00")
        self.assertTrue(first["excerpt"].startswith("「この取り組みの目的は何なんですか？」"))
        self.assertEqual(first["content_len"], 172)
        self.assertTrue(all(isinstance(a["score"], int) for a in got))

    def test_hatena_items_without_a_usable_bookmark_count_are_dropped_silently(self):
        def rdf_item(n, count):
            c = "" if count is None else f"<hatena:bookmarkcount>{count}</hatena:bookmarkcount>"
            return (
                f"<item rdf:about='https://e.example/{n}'><title>t{n}</title><link>https://e.example/{n}</link>"
                f"<dc:date>2026-11-29T03:00:00Z</dc:date>{c}</item>"
            )

        raw = (
            "<?xml version='1.0'?><rdf:RDF xmlns:rdf='http://www.w3.org/1999/02/22-rdf-syntax-ns#' "
            "xmlns='http://purl.org/rss/1.0/' xmlns:dc='http://purl.org/dc/elements/1.1/' "
            "xmlns:hatena='http://www.hatena.ne.jp/info/xmlns#'><channel rdf:about='x'><title>h</title></channel>"
            + rdf_item(1, 60) + rdf_item(2, None) + rdf_item(3, "many") + rdf_item(4, " 7 ")
            + "</rdf:RDF>"
        ).encode()
        got = read_source(ENTRY["hatena"], raw, NOW_FEED)
        self.assertEqual([(a["title"], a["score"]) for a in got], [("t1", 60), ("t4", 7)])

    def test_window_for_prev_day_is_closed_at_midnight_jst_and_open_at_the_next(self):
        raw = rss(
            item("before", pub="Sun, 29 Nov 2026 14:59:59 GMT"),  # 日本時間 11-29 23:59:59
            item("start", link="https://e.example/s", pub="Sun, 29 Nov 2026 15:00:00 GMT"),  # 11-30 00:00:00
            item("last", link="https://e.example/l", pub="Mon, 30 Nov 2026 14:59:59 GMT"),  # 11-30 23:59:59
            item("next", link="https://e.example/n", pub="Mon, 30 Nov 2026 15:00:00 GMT"),  # 12-01 00:00:00
        )
        now = datetime(2026, 12, 1, 6, 0, tzinfo=JST)  # 前日 = 日本時間の 11-30
        self.assertEqual([a["title"] for a in read_feed(raw, now)], ["start", "last"])
        # now の時刻帯が違っても、日本時間の前日は同じ
        self.assertEqual(
            [a["title"] for a in read_feed(raw, datetime(2026, 11, 30, 21, 0, tzinfo=UTC))],
            ["start", "last"],
        )  # UTC 11-30 21:00 = 日本時間 12-01 06:00

    def test_published_at_is_utc_seconds_whatever_the_source_zone(self):
        raw = rss(item("t", pub="Mon, 30 Nov 2026 10:00:00 -0500"))  # 15:00 UTC = 日本時間 12-01 00:00
        self.assertEqual(read_feed(raw, datetime(2026, 12, 1, 12, tzinfo=JST)), [])  # 前日 = 11-30 → 範囲の外
        got = read_feed(raw, datetime(2026, 12, 2, 12, tzinfo=JST))  # 前日 = 12-01 → 範囲の内
        self.assertEqual(got[0]["published_at"], "2026-11-30T15:00:00+00:00")

    def test_title_excerpt_and_content_len_rules(self):
        long = "<p>" + "a" * 400 + "</p>"
        raw = rss(
            item(
                title="  Tom &amp;amp; Jerry \n",
                link="https://e.example/1",
                desc="&lt;p&gt;Tom &amp;amp; &lt;b&gt;Jerry&lt;/b&gt;&lt;/p&gt;",
                encoded="<![CDATA[<p>abc</p><p>de</p>]]>",
            ),
            item(title="long", link="https://e.example/2", desc="<![CDATA[" + long + "]]>"),
            item(title="empty enc", link="https://e.example/3", encoded="<![CDATA[]]>"),
        )
        got = read_feed(raw)
        self.assertEqual(len(got), 3)
        self.assertEqual(got[0]["title"], "Tom & Jerry")
        self.assertEqual(got[0]["excerpt"], "Tom & Jerry")
        self.assertEqual(got[0]["content_len"], 5)
        self.assertEqual(got[1]["excerpt"], "a" * 300)
        self.assertEqual(got[1]["content_len"], None)
        self.assertEqual(got[2]["excerpt"], "")
        self.assertIsNone(got[2]["content_len"])

    def test_atom_prefers_the_alternate_link_and_falls_back_to_updated(self):
        atom = (
            '<?xml version="1.0" encoding="utf-8"?><feed xmlns="http://www.w3.org/2005/Atom"><title>f</title>'
            "<entry><title>a</title>"
            '<link rel="replies" href="https://e.example/replies"/><link rel="alternate" href="https://e.example/a"/>'
            "<updated>2026-11-29T03:00:00+00:00</updated><summary>S</summary><content>&lt;p&gt;xyz&lt;/p&gt;</content></entry>"
            "<entry><title>b</title>"
            '<link href="https://e.example/b"/><published>2026-11-29T04:00:00Z</published><updated>2026-12-30T00:00:00Z</updated></entry>'
            "<entry><title>no link</title><published>2026-11-29T05:00:00Z</published></entry>"
            "</feed>"
        ).encode()
        got = read_feed(atom)
        self.assertEqual([a["source_url"] for a in got], ["https://e.example/a", "https://e.example/b"])
        self.assertEqual(got[0]["published_at"], "2026-11-29T03:00:00+00:00")
        self.assertEqual(got[0]["excerpt"], "S")
        self.assertEqual(got[0]["content_len"], 3)
        self.assertEqual(got[1]["published_at"], "2026-11-29T04:00:00+00:00")

    def test_items_with_broken_shape_are_dropped_silently(self):
        raw = rss(
            item("ok", link="https://e.example/ok"),
            item(None, link="https://e.example/1"),
            item("  ", link="https://e.example/2"),
            item("no link", link=None),
            item("blank link", link="  "),
            item("relative", link="/relative/path"),
            item("ftp", link="ftp://e.example/x"),
            item("no date", link="https://e.example/3", pub=None),
            item("bad date", link="https://e.example/4", pub="sometime last week"),
        )
        self.assertEqual([a["title"] for a in read_feed(raw)], ["ok"])

    def test_a_feed_with_no_items_is_an_empty_list_not_an_error(self):
        self.assertEqual(read_feed(rss()), [])

    def test_contract_shape_for_every_feed_fixture(self):
        n = 0
        for sid, (y, m, d), _ in FEED_CASES:
            for a in read_source(ENTRY[sid], fixture(FEED_FILE[sid]), jst_noon_after(y, m, d)):
                assert_article(self, a, sid)
                n += 1
        self.assertEqual(n, sum(c[2] for c in FEED_CASES))


class TldrReader(unittest.TestCase):
    def fake_pages(self, mapping):
        calls = []

        def fetch_page(url):
            calls.append(url)
            return mapping[url]

        return fetch_page, calls

    def test_each_tldr_issue_page_gives_its_non_sponsor_outside_links(self):
        for sid, expected in TLDR_CASES:
            raw = fixture(sid + ".xml")
            issue = TLDR_ISSUE[sid]
            page = fixture(sid + "-issue.html")
            fetch_page, calls = self.fake_pages({issue: page})
            got = read_source(ENTRY[sid], raw, NOW_TLDR, fetch_page)
            self.assertEqual(calls, [issue], sid)  # 範囲の外の号のページは取りに行かない
            self.assertEqual(len(got), expected, sid)
            self.assertGreater(count_items(raw), 1, sid)  # 前提: RSS には範囲の外の号もある
            for a in got:
                assert_article(self, a, sid)
                self.assertEqual(a["published_at"], "2026-11-30T00:00:00+00:00")
                self.assertIsNone(a["score"])
                self.assertIsNone(a["content_len"])
                self.assertEqual(a["excerpt"], "")
                self.assertNotIn("Sponsor", a["title"])
                host = re.match(r"https?://([^/:?#]+)", a["source_url"]).group(1).lower()
                self.assertFalse(host == "tldr.tech" or host.endswith(".tldr.tech"), a["source_url"])

    def test_design_issue_first_article_and_dropped_ones(self):
        issue = TLDR_ISSUE["tldr-design"]
        fetch_page, _ = self.fake_pages({issue: fixture("tldr-design-issue.html")})
        got = read_source(ENTRY["tldr-design"], fixture("tldr-design.xml"), NOW_TLDR, fetch_page)
        self.assertEqual(
            got[0]["source_url"],
            "https://9to5mac.com/2026/11/27/whatsapp-announces-travel-esims-tests-view-once-texts-and-a-cleaner-interface/?utm_source=tldrdesign",
        )
        self.assertEqual(got[0]["title"], "WhatsApp announces travel eSIMs, tests view-once texts and a cleaner interface (2 minute read)")
        titles = [a["title"] for a in got]
        self.assertIn('Base Design gives Visa a brand refresh "for the next generation" (2 minute read)', titles)
        self.assertIn("Tactile SFX for Your UI (Website)", titles)
        self.assertNotIn("Reach 8 million tech professionals reading TLDR (Sponsor)", titles)

    def test_sponsor_on_a_foreign_host_is_dropped(self):
        issue = TLDR_ISSUE["tldr-marketing"]
        fetch_page, _ = self.fake_pages({issue: fixture("tldr-marketing-issue.html")})
        got = read_source(ENTRY["tldr-marketing"], fixture("tldr-marketing.xml"), NOW_TLDR, fetch_page)
        titles = [a["title"] for a in got]
        self.assertNotIn("Build along with AWS Live from re:Invent, free (Sponsor)", titles)
        self.assertFalse(any("aws.amazon.com" in a["source_url"] for a in got))
        self.assertIn("Tracetify (Tool)", titles)

    def test_link_rules_on_a_small_issue_page(self):
        page = (
            "<html><body>"
            '<a href="https://tldr.tech/community/t/x"><h3>Community on tldr.tech</h3></a>'
            '<a href="https://advertise.tldr.tech/?x=1"><h3>Ad on a tldr.tech subdomain</h3></a>'
            '<a href="https://ex.example/sp"><h3>Buy now (Sponsor)</h3></a>'
            '<a href="https://ex.example/sp2"><h3>Why a sponsor matters</h3></a>'
            '<a href="https://ex.example/keep?utm_source=tldr"><h3>  Keep &amp; read (3 minute read) </h3></a>'
            '<a href="/relative"><h3>Relative</h3></a>'
            '<a href="mailto:a@b.example"><h3>Mail</h3></a>'
            '<a href="https://ex.example/footer">footer link without a heading</a>'
            '<a href="https://nottldr.tech/x"><h3>Lookalike host</h3></a>'
            "</body></html>"
        ).encode()
        raw = (
            b'<?xml version="1.0"?><rss version="2.0"><channel><title>t</title>'
            b"<item><title>issue</title><link>https://tldr.tech/design/2026-11-30</link>"
            b"<pubDate>Mon, 30 Nov 2026 00:00:00 GMT</pubDate></item></channel></rss>"
        )
        fetch_page, _ = self.fake_pages({"https://tldr.tech/design/2026-11-30": page})
        got = read_source(ENTRY["tldr-design"], raw, NOW_TLDR, fetch_page)
        self.assertEqual(
            [(a["title"], a["source_url"]) for a in got],
            [
                ("Why a sponsor matters", "https://ex.example/sp2"),
                ("Keep & read (3 minute read)", "https://ex.example/keep?utm_source=tldr"),
                ("Lookalike host", "https://nottldr.tech/x"),
            ],
        )

    def test_two_issues_in_the_window_fetch_two_pages_in_feed_order(self):
        raw = (
            b'<?xml version="1.0"?><rss version="2.0"><channel><title>t</title>'
            b"<item><title>i2</title><link>https://tldr.tech/d/2</link><pubDate>Mon, 30 Nov 2026 09:00:00 GMT</pubDate></item>"
            b"<item><title>i1</title><link>https://tldr.tech/d/1</link><pubDate>Mon, 30 Nov 2026 01:00:00 GMT</pubDate></item>"
            b"<item><title>old</title><link>https://tldr.tech/d/0</link><pubDate>Fri, 27 Nov 2026 00:00:00 GMT</pubDate></item>"
            b"</channel></rss>"
        )
        pages = {
            "https://tldr.tech/d/2": b'<a href="https://a.example/2"><h3>Two</h3></a>',
            "https://tldr.tech/d/1": b'<a href="https://a.example/1"><h3>One</h3></a>',
        }
        fetch_page, calls = self.fake_pages(pages)
        got = read_source(ENTRY["tldr-design"], raw, NOW_TLDR, fetch_page)
        self.assertEqual(calls, ["https://tldr.tech/d/2", "https://tldr.tech/d/1"])
        self.assertEqual([(a["title"], a["published_at"]) for a in got], [
            ("Two", "2026-11-30T09:00:00+00:00"),
            ("One", "2026-11-30T01:00:00+00:00"),
        ])

    def test_no_issue_in_the_window_needs_no_fetch_page(self):
        got = read_source(ENTRY["tldr-design"], fixture("tldr-design.xml"), jst_noon_after(2026, 11, 1))
        self.assertEqual(got, [])

    def test_missing_fetch_page_with_an_issue_in_the_window_is_a_value_error(self):
        with self.assertRaises(ValueError):
            read_source(ENTRY["tldr-design"], fixture("tldr-design.xml"), NOW_TLDR)

    def test_a_failing_fetch_page_is_not_swallowed(self):
        def broken(url):
            raise OSError("down")

        with self.assertRaises(OSError):
            read_source(ENTRY["tldr-design"], fixture("tldr-design.xml"), NOW_TLDR, broken)


class WholeResponseErrors(unittest.TestCase):
    """応答全体が解析できないときだけ ValueError（A2 の読み手の部分）。呼び出し側が情報源ごとに受けて記録する。"""

    def test_garbage_raises_value_error_for_every_kind(self):
        kinds = ["hn", "lobsters", "hatena", "tldr-design", "sidebar", "simonwillison"]
        self.assertEqual({ENTRY[k]["kind"] for k in kinds}, {"hn", "lobsters", "hatena", "tldr", "feed"})
        garbage = [b"", b"not json and not xml", b"<html><body>502 Bad Gateway</body>", b"\xff\xfe\x00\x01"]
        for sid in kinds:
            for raw in garbage:
                with self.assertRaises(ValueError, msg=f"{sid} {raw!r}"):
                    read_source(ENTRY[sid], raw, NOW_HN, lambda u: b"")

    def test_valid_but_wrong_shape_raises_value_error(self):
        cases = [
            ("hn", b"[]"),
            ("hn", b'{"hits": "x"}'),
            ("hn", b'{"nope": []}'),
            ("hn", b"null"),
            ("lobsters", b'{"hits": []}'),
            ("lobsters", b'"x"'),
            ("hatena", b"<html><body>not a feed</body></html>"),
            ("sidebar", b"<html><body/></html>"),
            ("simonwillison", b"<div>no</div>"),
        ]
        for sid, raw in cases:
            with self.assertRaises(ValueError, msg=f"{sid} {raw!r}"):
                read_source(ENTRY[sid], raw, NOW_HN)

    def test_a_value_error_in_one_source_does_not_stop_reading_the_others(self):
        out = {}
        for sid, raw in [("hn", b"garbage"), ("lobsters", fixture("lobsters.json"))]:
            try:
                out[sid] = read_source(ENTRY[sid], raw, NOW_HN)
            except ValueError:
                out[sid] = None
        self.assertIsNone(out["hn"])
        self.assertEqual(len(out["lobsters"]), 20)

    def test_unknown_kind_and_naive_now_are_value_errors(self):
        with self.assertRaises(ValueError):
            read_source({**FEED, "kind": "carrier-pigeon"}, rss(), NOW_FEED)
        with self.assertRaises(ValueError):
            read_source(FEED, rss(), datetime(2026, 11, 30, 12))

    def test_xml_with_an_entity_bomb_or_external_entity_is_not_expanded(self):
        ents = '<!ENTITY a0 "aaaaaaaaaa">' + "".join(f'<!ENTITY a{i} "{("&a%d;" % (i - 1)) * 10}">' for i in range(1, 10))
        bomb = f'<?xml version="1.0"?><!DOCTYPE r [{ents}]><rss version="2.0"><channel><title>&a9;</title></channel></rss>'.encode()
        ext = (
            b'<?xml version="1.0"?><!DOCTYPE r [<!ENTITY x SYSTEM "file:///etc/hosts">]>'
            b'<rss version="2.0"><channel><item><title>&x;</title><link>https://e.example/x</link>'
            b"<pubDate>Sun, 29 Nov 2026 03:00:00 GMT</pubDate></item></channel></rss>"
        )
        for raw in (bomb, ext):
            started = time.monotonic()
            with self.assertRaises(ValueError):
                read_feed(raw)
            self.assertLess(time.monotonic() - started, 1.0)

    def test_utf16_entity_declaration_is_also_refused(self):
        raw = ('<?xml version="1.0" encoding="UTF-16"?><!DOCTYPE r [<!ENTITY x "y">]>'
               '<rss version="2.0"><channel></channel></rss>').encode("utf-16")
        with self.assertRaises(ValueError):
            read_feed(raw)

    def test_doctype_without_entities_is_still_read(self):
        raw = (b'<?xml version="1.0"?><!DOCTYPE rss PUBLIC "-//Netscape Communications//DTD RSS 0.91//EN" '
               b'"http://my.netscape.com/publish/formats/rss-0.91.dtd"><rss version="2.0"><channel></channel></rss>')
        self.assertEqual(read_feed(raw), [])


class UrlKey(unittest.TestCase):
    def test_table(self):
        table = [
            ("http://Example.COM/a/b/?utm_source=x&utm_medium=y", "https://example.com/a/b"),
            ("https://example.com/", "https://example.com"),
            ("https://example.com", "https://example.com"),
            ("https://example.com/a/", "https://example.com/a"),
            ("https://example.com/a?ref=hn&id=3&source=rss&utm_campaign=z", "https://example.com/a?id=3"),
            ("https://example.com/a?UTM_Source=x&Id=3", "https://example.com/a?Id=3"),
            ("https://example.com/a?b=2&a=1", "https://example.com/a?b=2&a=1"),
            ("https://example.com/A/B", "https://example.com/A/B"),
            # 名前が似ているだけの引数は外さない
            ("https://example.com/a?references=1&sources=2&utm=3&myref=4", "https://example.com/a?references=1&sources=2&utm=3&myref=4"),
            ("https://example.com/a?ref&x=1", "https://example.com/a?x=1"),
            ("https://example.com/p?a=%E3%81%82&utm_x=1", "https://example.com/p?a=%E3%81%82"),
        ]
        self.assertGreater(len(table), 5)
        for given, want in table:
            self.assertEqual(url_key(given), want, given)

    def test_same_article_with_and_without_tracking_has_one_key(self):
        plain = "https://www.nngroup.com/articles/usability-testing-101/"
        tracked = "https://www.nngroup.com/articles/usability-testing-101/?utm_source=rss&utm_medium=feed&utm_campaign=rss-syndication"
        http_upper = "http://WWW.NNGROUP.COM/articles/usability-testing-101"
        self.assertEqual(url_key(plain), url_key(tracked))
        self.assertEqual(url_key(plain), url_key(http_upper))
        self.assertEqual(url_key(plain), "https://www.nngroup.com/articles/usability-testing-101")

    def test_key_is_idempotent_for_every_url_in_the_fixtures(self):
        urls = []
        for sid, (y, m, d), _ in FEED_CASES:
            urls += [a["source_url"] for a in read_source(ENTRY[sid], fixture(FEED_FILE[sid]), jst_noon_after(y, m, d))]
        urls += [a["source_url"] for a in read_source(ENTRY["hn"], fixture("hn.json"), NOW_HN)]
        urls += [a["source_url"] for a in read_source(ENTRY["lobsters"], fixture("lobsters.json"), NOW_HN)]
        self.assertGreater(len(urls), 100)
        for u in urls:
            k = url_key(u)
            self.assertTrue(k.startswith("https://"), u)
            self.assertEqual(url_key(k), k, u)
            self.assertNotRegex(k, r"[?&]utm_")


if __name__ == "__main__":
    unittest.main()
