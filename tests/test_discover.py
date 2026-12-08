import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from x_curator import discover, fetch, store

RSS_XML = b"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"><channel><title>Example AI Blog</title>
<item><title>Post 1</title><link>https://example.com/p1</link><pubDate>Mon, 07 Dec 2026 09:00:00 GMT</pubDate></item>
</channel></rss>"""

HTML_WITH_LINK = b"""<!doctype html><html><head>
<title>Example Site</title>
<link rel="alternate" type="application/rss+xml" title="RSS" href="/custom/rss.xml">
</head><body>Hello</body></html>"""

HTML_NO_FEED = b"""<!doctype html><html><head><title>No Feed</title></head><body>Just text</body></html>"""


class DiscoverAndSourcesTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.conn = store.open_db(Path(self.tmp.name) / "state.sqlite")
        self.now = datetime(2026, 12, 8, 9, 0, tzinfo=timezone.utc)

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def test_direct_feed_url(self):
        def fake_get(url):
            return RSS_XML, url

        res = discover.discover_feed("https://example.com/feed.xml", fetcher=fake_get)
        self.assertEqual(res["feed_url"], "https://example.com/feed.xml")
        self.assertEqual(res["name"], "Example AI Blog")

    def test_html_alternate_link_discovery(self):
        def fake_get(url):
            if url == "https://example.com":
                return HTML_WITH_LINK, "https://example.com/"
            if url == "https://example.com/custom/rss.xml":
                return RSS_XML, url
            raise RuntimeError("404")

        res = discover.discover_feed("https://example.com", fetcher=fake_get)
        self.assertEqual(res["feed_url"], "https://example.com/custom/rss.xml")
        self.assertEqual(res["name"], "Example AI Blog")

    def test_common_path_fallback(self):
        def fake_get(url):
            if url == "https://blog.example.org":
                return HTML_NO_FEED, "https://blog.example.org/"
            if url == "https://blog.example.org/rss.xml":
                return RSS_XML, url
            raise RuntimeError("404")

        res = discover.discover_feed("https://blog.example.org", fetcher=fake_get)
        self.assertEqual(res["feed_url"], "https://blog.example.org/rss.xml")

    def test_no_feed_immediately_rejected_with_422(self):
        def fake_get(url):
            if url == "https://nofeed.example.com":
                return HTML_NO_FEED, "https://nofeed.example.com/"
            raise RuntimeError("404")

        with self.assertRaises(discover.DiscoveryError) as ctx:
            discover.discover_feed("https://nofeed.example.com", fetcher=fake_get)
        self.assertEqual(ctx.exception.status, 422)
        self.assertIn("RSS / Atom フィードが見つかりませんでした", ctx.exception.message)

    def test_invalid_scheme_and_private_ip_rejected_with_400(self):
        with self.assertRaises(discover.DiscoveryError) as ctx:
            discover.discover_feed("ftp://example.com/feed")
        self.assertEqual(ctx.exception.status, 400)

        with self.assertRaises(discover.DiscoveryError) as ctx2:
            discover.discover_feed("http://127.0.0.1:8080/feed")
        self.assertEqual(ctx2.exception.status, 400)

    def test_store_sources_crud_and_fetch_recording(self):
        s = store.add_source(
            self.conn, id="example", name="Example", site_url="https://example.com",
            feed_url="https://example.com/rss.xml", now=self.now,
        )
        self.assertTrue(s["enabled"])
        with self.assertRaises(store.Conflict):
            store.add_source(
                self.conn, id="example-2", name="Dup", site_url="https://example.com",
                feed_url="https://example.com/rss.xml", now=self.now,
            )
        store.record_source_fetch(self.conn, "example", status="ok", count=12, error=None, now=self.now)
        rows = store.list_sources(self.conn)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["last_count"], 12)
        self.assertEqual(rows[0]["last_status"], "ok")

        store.toggle_source(self.conn, "example", False, self.now)
        self.assertEqual(len(store.list_sources(self.conn, enabled_only=True)), 0)
        self.assertTrue(store.remove_source(self.conn, "example"))
        self.assertEqual(len(store.list_sources(self.conn)), 0)


if __name__ == "__main__":
    unittest.main()
