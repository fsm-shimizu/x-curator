"""ホーム画面に追加して使う形（SPEC 3.6.2 PWA）の試験。manifest・アイコン・page.html の head と、cookie なしでの配信。"""
import http.client
import json
import re
import struct
import tempfile
import threading
import unittest
from pathlib import Path

from x_curator import server

STATIC = Path(__file__).resolve().parents[1] / "src/x_curator/static"
TS = "mac.tail1234.ts.net"
LOGIN = "me@example.com"


def png_size(p: Path) -> tuple[int, int]:
    b = p.read_bytes()
    assert b[:8] == b"\x89PNG\r\n\x1a\n" and b[12:16] == b"IHDR", p
    return struct.unpack(">II", b[16:24])


class TestManifest(unittest.TestCase):
    def setUp(self):
        self.m = json.loads((STATIC / "manifest.webmanifest").read_text(encoding="utf-8"))

    def test_fields(self):
        m = self.m
        for k in ["name", "short_name", "start_url", "scope", "id", "display", "theme_color", "background_color", "icons"]:
            self.assertIn(k, m)
        self.assertEqual(m["display"], "standalone")
        # manifest は /static/ にあるので、相対で書くと /static/ が基点になる。絶対の "/" に固定する
        self.assertEqual((m["start_url"], m["scope"], m["id"]), ("/", "/", "/"))
        # 合言葉（?k= など）を start_url に入れない
        self.assertNotIn("?", m["start_url"])
        self.assertNotIn("k=", json.dumps(m))

    def test_icons_exist_and_sizes_match(self):
        icons = self.m["icons"]
        self.assertGreaterEqual(len(icons), 3)
        purposes = {i.get("purpose", "any") for i in icons}
        self.assertEqual(purposes, {"any", "maskable"})
        for i in icons:
            self.assertTrue(i["src"].startswith("/static/"), i)
            name = i["src"][len("/static/"):]
            self.assertIn(name, server.STATIC_NAMES)
            self.assertEqual(server.STATIC_NAMES[name], "image/png")
            w, h = png_size(STATIC / name)
            self.assertEqual(i["sizes"], f"{w}x{h}")
            self.assertEqual(i["type"], "image/png")
        sizes = {i["sizes"] for i in icons if i.get("purpose", "any") == "any"}
        self.assertTrue({"192x192", "512x512"} <= sizes)

    def test_head_links(self):
        html = (STATIC / "page.html").read_text(encoding="utf-8")
        self.assertIn('<link rel="manifest" href="/static/manifest.webmanifest">', html)
        self.assertIn('<link rel="apple-touch-icon" href="/static/icon-180.png">', html)
        self.assertIn('name="apple-mobile-web-app-capable" content="yes"', html)
        self.assertIn('name="mobile-web-app-capable" content="yes"', html)
        self.assertIn('name="apple-mobile-web-app-title"', html)
        self.assertEqual(png_size(STATIC / "icon-180.png"), (180, 180))
        # head の /static/ の参照は、すべて配信の許可リストにある
        for ref in re.findall(r'href="/static/([^"]+)"', html) + re.findall(r'src="/static/([^"]+)"', html):
            self.assertIn(ref, server.STATIC_NAMES, ref)
        self.assertEqual(server.STATIC_NAMES["manifest.webmanifest"], "application/manifest+json")


class TestServedWithoutCookie(unittest.TestCase):
    """iOS はホーム画面のアイコンと manifest を cookie なしで取りに来ることがある。本物の static を、
    スマートフォンの口（remote の Host・本人の見出しなし・cookie なし）で取れること。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.srv = server.make_server(Path(self.tmp.name) / "data", static_dir=STATIC, idle_timeout=60,
                                      remote={"host": TS, "login": LOGIN})
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        self.tmp.cleanup()

    def get(self, path):
        c = http.client.HTTPConnection("127.0.0.1", self.srv.server_address[1], timeout=5)
        c.putrequest("GET", path, skip_host=True)
        c.putheader("Host", TS)
        c.endheaders()
        r = c.getresponse()
        body = r.read()
        c.close()
        return r.status, r.getheader("Content-Type"), body

    def test_manifest_and_icons(self):
        names = ["manifest.webmanifest", "icon-180.png", "icon-192.png", "icon-512.png", "icon-maskable-512.png"]
        for n in names:
            with self.subTest(n=n):
                st, ct, body = self.get("/static/" + n)
                self.assertEqual(st, 200)
                self.assertEqual(ct, server.STATIC_NAMES[n])
                self.assertEqual(body, (STATIC / n).read_bytes())

    def test_unpaired_phone_still_gets_pair_reason(self):
        # ホーム画面のアプリは Safari と cookie の置き場が別のことがある。登録前と同じく、画面は出て API は pair を返す
        c = http.client.HTTPConnection("127.0.0.1", self.srv.server_address[1], timeout=5)
        c.putrequest("GET", "/api/day", skip_host=True)
        c.putheader("Host", TS)
        c.putheader("Tailscale-User-Login", LOGIN)
        c.endheaders()
        r = c.getresponse()
        self.assertEqual(r.status, 403)
        self.assertEqual(json.loads(r.read()), {"reason": "pair"})
        c.close()


if __name__ == "__main__":
    unittest.main()
