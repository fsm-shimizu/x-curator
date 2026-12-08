import http.client
import json
import tempfile
import threading
import unittest
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from x_curator import server

JST = ZoneInfo("Asia/Tokyo")

RSS_XML = b"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"><channel><title>Tech Feed</title>
<item><title>Hello</title><link>https://tech.example.com/1</link><pubDate>Mon, 07 Dec 2026 09:00:00 GMT</pubDate></item>
</channel></rss>"""

HTML_NO_FEED = b"<html><head><title>Plain</title></head><body>no rss</body></html>"


class OssServerApiTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.data = Path(self.tmp.name) / "data"
        self.data.mkdir()

        def fake_fetch(url):
            if url == "https://tech.example.com/feed.xml":
                return RSS_XML, url
            if url == "https://nofeed.example.com":
                return HTML_NO_FEED, "https://nofeed.example.com/"
            raise RuntimeError("404")

        self.srv = server.make_server(
            self.data,
            test_token="tok-oss",
            now=datetime(2026, 12, 8, 9, 0, tzinfo=JST),
            idle_timeout=0,
            port=0,
            feed_fetcher=fake_fetch,
        )
        self.port = self.srv.server_address[1]
        self.th = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.th.start()

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        self.tmp.cleanup()

    def req(self, method, path, body=None):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        headers = {"Host": f"127.0.0.1:{self.port}", "Origin": f"http://127.0.0.1:{self.port}"}
        sep = "&" if "?" in path else "?"
        full = f"{path}{sep}k=tok-oss"
        raw = json.dumps(body).encode("utf-8") if body is not None else None
        if raw is not None:
            headers["Content-Type"] = "application/json"
        c.request(method, full, body=raw, headers=headers)
        r = c.getresponse()
        data = r.read()
        c.close()
        return r.status, json.loads(data.decode("utf-8")) if data else None

    def test_sources_add_reject_toggle_remove(self):
        st, js = self.req("GET", "/api/sources")
        self.assertEqual(st, 200)
        self.assertEqual(js["sources"], [])

        # RSS なしは即時に 422 で断る（登録されない）
        st, js = self.req("POST", "/api/sources", {"url": "https://nofeed.example.com"})
        self.assertEqual(st, 422)
        self.assertIn("RSS / Atom フィードが見つかりませんでした", js["reason"])
        st, js = self.req("GET", "/api/sources")
        self.assertEqual(js["sources"], [])

        # 正常登録
        st, js = self.req("POST", "/api/sources", {"url": "https://tech.example.com/feed.xml"})
        self.assertEqual(st, 201)
        sid = js["id"]
        self.assertEqual(js["name"], "Tech Feed")

        # 重複は 409
        st, _ = self.req("POST", "/api/sources", {"url": "https://tech.example.com/feed.xml"})
        self.assertEqual(st, 409)

        # 無効化・削除
        st, js = self.req("POST", "/api/sources/toggle", {"id": sid, "enabled": False})
        self.assertEqual(st, 200)
        self.assertFalse(js["enabled"])
        st, js = self.req("POST", "/api/sources/remove", {"id": sid})
        self.assertEqual(st, 200)
        st, js = self.req("GET", "/api/sources")
        self.assertEqual(js["sources"], [])

    def test_profile_get_and_update_reflected_in_day(self):
        st, js = self.req("POST", "/api/profile", {"author_name": "OSS User", "handle": "@oss_user"})
        self.assertEqual(st, 200)
        self.assertEqual(js["author_name"], "OSS User")
        st, day = self.req("GET", "/api/day")
        self.assertEqual(st, 200)
        self.assertEqual(day["profile"], {"name": "OSS User", "handle": "@oss_user"})

    def test_reusable_token_allows_multiple_device_logins(self):
        srv = server.make_server(self.data, token="admin-tok-123", now=datetime(2026, 12, 8, 9, 0, tzinfo=JST),
                                 idle_timeout=0, port=0, reusable_token=True)
        port = srv.server_address[1]
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        try:
            for _ in range(3):
                c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                c.request("GET", "/?k=admin-tok-123", headers={"Host": f"127.0.0.1:{port}"})
                r = c.getresponse()
                r.read()
                c.close()
                self.assertEqual(r.status, 302)
        finally:
            srv.shutdown()
            srv.server_close()


if __name__ == "__main__":
    unittest.main()
