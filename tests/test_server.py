"""SPEC 3.6 の確認画面のサーバーの試験（A9・A10 の CSP・A12・A20・A22・A25 の HTTP の部分と m15）。"""
import http.client
import json
import tempfile
import threading
import time
import unittest
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from x_curator import server, store

JST = ZoneInfo("Asia/Tokyo")
TEXT = "要旨。\n\n意見。\n\n▼ 要点\n・608 秒から 865 秒"
NOW = datetime(2026, 12, 8, 9, 0, tzinfo=JST)


class Base(unittest.TestCase):
    test_token = None
    remote = None

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name) / "data"
        self.static = Path(self.tmp.name) / "static"
        self.static.mkdir()
        for n in ["page.html", "page.js", "page.css", "ds-work.css", "fc-tokens.css", "fc-theme.css", "sw.js"]:
            (self.static / n).write_text(f"/* {n} */")
        conn = store.open_db(self.dir / "state.sqlite")
        self.cids = []
        for i in range(2):
            url = f"https://example.com/{i}"
            store.add_article(conn, {"source_url": url, "title": f"<img src=x onerror=alert({i})>", "source_id": "hn",
                                     "score": 300, "published_at": "2026-12-06T00:00:00+00:00", "excerpt": "",
                                     "content_len": None}, run_id=1, url_key=url)
            cid = store.add_candidates(conn, "2026-12-08", [{"url_key": url, "area": "開発", "rank": i + 1}], run_id=1)[0]
            store.set_body(conn, self.dir, cid, "ok", None, "608 865")
            store.add_llm_draft(conn, self.dir, cid, TEXT, url, [])
            self.cids.append(cid)
        conn.close()
        self.srv = server.make_server(self.dir, static_dir=self.static, test_token=self.test_token, now=NOW,
                                      idle_timeout=60, remote=self.remote)
        self.port = self.srv.server_address[1]
        self.token = self.srv.token
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.cookie = None if self.test_token else self.login()

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        self.tmp.cleanup()

    def req(self, method, path, body=None, host=None, origin="default", cookie="default", headers=None):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        h = {"Host": host or f"127.0.0.1:{self.port}"}
        if origin == "default":
            origin = f"http://127.0.0.1:{self.port}"
        if origin:
            h["Origin"] = origin
        ck = self.cookie if cookie == "default" else cookie
        if ck:
            h["Cookie"] = ck
        h.update(headers or {})
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            h["Content-Type"] = "application/json"
        c.putrequest(method, path, skip_host=True)
        for k, v in h.items():
            c.putheader(k, v)
        if data:
            c.putheader("Content-Length", str(len(data)))
        c.endheaders(data)
        r = c.getresponse()
        raw = r.read()
        c.close()
        try:
            js = json.loads(raw) if raw and r.getheader("Content-Type", "").startswith("application/json") else None
        except ValueError:
            js = None
        return r.status, r, js

    def login(self):
        st, r, _ = self.req("GET", f"/?k={self.token}", cookie=None, origin=None)
        self.assertEqual(st, 302)
        return r.getheader("Set-Cookie").split(";")[0]

    def counts(self):
        conn = store.open_db(self.dir / "state.sqlite")
        try:
            return tuple(conn.execute(f"select count(*) from {t}").fetchone()[0] for t in ("drafts", "decisions"))
        finally:
            conn.close()


TS = "mac.tail1234.ts.net"
LOGIN = "someone@example.com"


class TestRemote(Base):
    """SPEC 3.6.1 スマートフォンからの口（tailscale serve を通った要求）と登録。"""
    remote = {"host": TS, "login": LOGIN}
    ME = {"Tailscale-User-Login": LOGIN}

    def body(self):
        return {"candidate_id": self.cids[0], "draft_version": 1, "action": "adopt"}

    def ts(self, method, path, body=None, cookie=None, headers="me", origin="ts"):
        h = self.ME if headers == "me" else (headers or {})
        o = f"https://{TS}" if origin == "ts" else origin
        return self.req(method, path, body, host=TS, cookie=cookie, origin=o, headers=h)

    def pair(self):
        """申し込み → Mac の画面で許可 → 受け取り。端末の cookie を返す。"""
        st, r, js = self.ts("POST", "/api/pair/request", {})
        self.assertEqual(st, 200)
        ticket = r.getheader("Set-Cookie").split(";")[0]
        self.assertIn("Secure", r.getheader("Set-Cookie"))
        self.assertEqual(self.ts("POST", "/api/pair/poll", {}, cookie=ticket)[2], {"status": "waiting"})
        day = self.req("GET", "/api/day?d=2026-12-08", origin=None)[2]
        self.assertIn(js["code"], day["pair_pending"])
        self.assertEqual(self.req("POST", "/api/pair/approve", {"code": js["code"]})[0], 200)
        self.assertEqual(self.req("GET", "/api/day?d=2026-12-08", origin=None)[2]["pair_pending"], [])
        st, r, js2 = self.ts("POST", "/api/pair/poll", {}, cookie=ticket)
        self.assertEqual(js2, {"status": "ok"})
        dev = r.getheader("Set-Cookie").split(";")[0]
        self.assertEqual(self.ts("POST", "/api/pair/poll", {}, cookie=ticket)[2], {"status": "expired"})  # 1 回だけ
        return dev

    def test_keepalive_connection_reused(self):
        # tailscale serve は接続を使い回す。申し込みや断った要求の本文を読み残すと、次の要求の頭に混ざって 501 になった
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        h = {"Host": TS, "Origin": f"https://{TS}", "Content-Type": "application/json", **self.ME}
        c.request("POST", "/api/pair/request", body=b"{}", headers=h)
        r = c.getresponse(); r.read()
        h["Cookie"] = r.getheader("Set-Cookie").split(";")[0]
        for path in ("/api/pair/poll", "/api/nowhere", "/api/decide", "/api/pair/poll"):
            c.request("POST", path, body=b'{"x": 1}', headers=h)
            r = c.getresponse(); r.read()
            self.assertIn(r.status, (200, 403, 404), path)
        self.assertEqual(r.status, 200)
        c.close()

    def test_identity_header_alone_is_not_enough(self):
        # 127.0.0.1 に直接届くプロセスは見出しを偽れるので、登録した端末の合言葉が無ければ通さない
        st, _, js = self.ts("GET", "/api/day?d=2026-12-08", origin=None)
        self.assertEqual((st, js), (403, {"reason": "pair"}))
        self.assertEqual(self.ts("GET", "/", origin=None)[0], 200)  # 画面の HTML だけは出す（登録の案内）
        self.assertEqual(self.ts("GET", "/", origin=None, headers=None)[0], 403)
        self.assertEqual(self.ts("POST", "/api/decide", self.body())[0], 403)

    def test_pairing_then_access(self):
        before = self.counts()
        dev = self.pair()
        self.assertEqual(self.ts("GET", "/api/day?d=2026-12-08", cookie=dev, origin=None)[0], 200)
        self.assertEqual(self.ts("GET", "/api/day?d=2026-12-08", cookie=dev, origin=None, headers=None)[0], 403)
        self.assertEqual(self.ts("GET", "/api/day?d=2026-12-08", cookie=dev, origin=None,
                                 headers={"Tailscale-User-Login": "other@example.com"})[0], 403)
        self.assertEqual(self.req("GET", "/api/day?d=2026-12-08", cookie=dev, origin=None)[0], 403)  # 127 では効かない
        self.assertEqual(self.ts("GET", "/api/day?d=2026-12-08", cookie="xcd=wrong", origin=None)[0], 403)
        self.assertEqual(self.ts("POST", "/api/decide", self.body(), cookie=dev, origin=f"http://127.0.0.1:{self.port}")[0], 403)
        self.assertEqual(self.counts(), before)
        self.assertEqual(self.ts("POST", "/api/decide", self.body(), cookie=dev)[0], 200)
        self.assertEqual(self.counts(), (before[0], before[1] + 1))

    def test_approve_only_from_mac_and_with_right_code(self):
        st, r, js = self.ts("POST", "/api/pair/request", {})
        ticket = r.getheader("Set-Cookie").split(";")[0]
        self.assertEqual(self.ts("POST", "/api/pair/approve", {"code": js["code"]})[0], 403)
        wrong = "0000" if js["code"] != "0000" else "1111"
        self.assertEqual(self.req("POST", "/api/pair/approve", {"code": wrong})[0], 400)
        self.assertEqual(self.ts("POST", "/api/pair/poll", {}, cookie=ticket)[2], {"status": "waiting"})
        # 申し込みと待ちは本人の見出しと ts の Origin が要り、127 の口では受けない
        self.assertEqual(self.ts("POST", "/api/pair/request", {}, headers=None)[0], 403)
        self.assertEqual(self.ts("POST", "/api/pair/request", {}, origin=f"http://127.0.0.1:{self.port}")[0], 403)
        self.assertEqual(self.req("POST", "/api/pair/request", {})[0], 403)
        self.assertEqual(self.ts("GET", f"/?k={self.token}", origin=None)[0], 403)

    def test_pair_files_are_private(self):
        self.pair()
        d = self.dir / "pair"
        self.assertEqual(d.stat().st_mode & 0o777, 0o700)
        for f in ("pending.json", "devices.json"):
            self.assertEqual((d / f).stat().st_mode & 0o777, 0o600, f)
        self.assertNotIn("xcd", (d / "devices.json").read_text())

    def test_never_stops_and_own_pid_name(self):
        self.assertEqual(self.srv.pid_name, "server-remote.pid")
        self.srv.last -= 10 ** 6
        self.srv.idle_timeout = 0
        self.srv.service_actions()
        self.assertEqual(self.req("GET", "/static/page.js", origin=None)[0], 200)


class TestRemoteOff(Base):
    def test_ts_host_rejected_without_remote(self):
        self.assertEqual(self.req("GET", "/api/day?d=2026-12-08", host=TS, cookie=None, origin=None,
                                  headers={"Tailscale-User-Login": LOGIN})[0], 400)
        self.assertEqual(self.srv.pid_name, "server.pid")

    def test_bad_remote_config_refused(self):
        for bad in ({"host": "example.com", "login": LOGIN}, {"host": TS}, {"host": TS, "login": ""}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                server.make_server(self.dir, static_dir=self.static, remote=bad)


class TestAuth(Base):
    def test_a9(self):
        ok_body = {"candidate_id": self.cids[0], "draft_version": 1, "action": "adopt"}
        before = self.counts()
        self.assertEqual(self.req("POST", "/api/decide", ok_body, cookie="xc=wrong")[0], 403)
        self.assertEqual(self.req("POST", "/api/decide", ok_body, origin=None)[0], 403)
        self.assertEqual(self.req("POST", "/api/decide", ok_body, origin="http://evil.example")[0], 403)
        self.assertEqual(self.req("POST", "/api/decide", ok_body, host="evil.example:80")[0], 400)
        self.assertEqual(self.counts(), before)
        self.assertEqual(self.req("POST", "/api/decide", ok_body)[0], 200)
        self.assertEqual(self.counts(), (before[0], before[1] + 1))
        self.assertEqual(self.req("GET", f"/?k={self.token}", cookie=None, origin=None)[0], 403)

    def test_get_requires_cookie_and_static_names(self):
        self.assertEqual(self.req("GET", "/api/day?d=2026-12-08", cookie=None, origin=None)[0], 403)
        self.assertEqual(self.req("GET", "/", cookie=None, origin=None)[0], 403)
        self.assertEqual(self.req("GET", "/static/page.js", origin=None)[0], 200)
        self.assertEqual(self.req("GET", "/static/page.js", cookie=None, origin=None)[0], 200)
        for name in ["other.js", "../state.sqlite", "page.html"]:
            with self.subTest(name=name):
                self.assertEqual(self.req("GET", "/static/" + name, origin=None)[0], 404)
        self.assertEqual(self.req("GET", "/nope", origin=None)[0], 404)

    def test_a10_csp_on_every_response(self):
        for path in ["/", "/static/page.js", "/api/day?d=2026-12-08", "/nope"]:
            with self.subTest(path=path):
                _, r, _ = self.req("GET", path, origin=None)
                csp = r.getheader("Content-Security-Policy")
                self.assertIn("default-src 'self'", csp)
                self.assertIn("script-src 'self'", csp)
                self.assertIn("frame-ancestors 'none'", csp)

    def test_binds_loopback_only(self):
        self.assertEqual(self.srv.server_address[0], "127.0.0.1")


class TestApi(Base):
    def test_day(self):
        st, _, js = self.req("GET", "/api/day?d=2026-12-08", origin=None)
        self.assertEqual(st, 200)
        self.assertEqual(js["now"], "2026-12-08T09:00")
        self.assertEqual([c["id"] for c in js["candidates"]], self.cids)
        self.assertEqual(js["candidates"][0]["actions"], ["adopt", "reject", "edit", "schedule"])
        for k in ["adopted", "scheduled", "posted"]:
            self.assertIn(k, js)
        self.assertEqual(js["candidates"][0]["default_slot"], "2026-12-08T10:00")
        self.assertEqual(js["slots"]["hours"], [8, 10, 12, 14, 16, 18, 20, 22, 24])
        self.assertEqual(js["free_slots"][:3], ["2026-12-08T10:00", "2026-12-08T12:00", "2026-12-08T14:00"])
        self.assertEqual(len(js["free_slots"]), 40)
        for k in ["last_success", "banner"]:
            self.assertIn(k, js)
        self.assertIn("today_ok", js["banner"])

    def test_a12_a20_draft(self):
        cid = self.cids[0]
        st, _, js = self.req("POST", "/api/draft", {"candidate_id": cid, "base_version": 1, "text": TEXT, "reply": "https://example.com/0",
                                                    "note": "", "number_fix": 0})
        self.assertEqual((st, js["created"]), (200, False))
        st, _, js = self.req("POST", "/api/draft", {"candidate_id": cid, "base_version": 1, "text": TEXT + "x",
                                                    "reply": "https://example.com/0", "note": "足した", "number_fix": 0})
        self.assertEqual((st, js["created"], js["version"]), (200, True, 2))
        before = self.counts()
        st, _, js = self.req("POST", "/api/draft", {"candidate_id": cid, "base_version": 1, "text": TEXT + "y",
                                                    "reply": "https://example.com/0", "note": "", "number_fix": 0})
        self.assertEqual((st, js["reason"]), (409, "ほかの画面で編集されました。再読み込みしてください。"))
        st, _, _ = self.req("POST", "/api/schedule", {"candidate_id": cid, "base_version": 1, "text": TEXT, "reply": "https://example.com/0",
                                                      "scheduled_at": "2026-12-09T12:00", "number_fix": 0})
        self.assertEqual(st, 409)
        st, _, _ = self.req("POST", "/api/decide", {"candidate_id": cid, "draft_version": 1, "action": "adopt"})
        self.assertEqual(st, 409)
        self.assertEqual(self.counts(), before)
        conn = store.open_db(self.dir / "state.sqlite")  # 修正の記録は画面に出さず DB に残す（2026-12-01 清水さん）
        try:
            e = store.edits(conn)
        finally:
            conn.close()
        self.assertEqual((len(e), e[0]["note"]), (1, "足した"))

    def test_a22_schedule_reasons(self):
        a, b = self.cids
        st, _, _ = self.req("POST", "/api/schedule", {"candidate_id": a, "base_version": 1, "text": TEXT, "reply": "https://example.com/0",
                                                      "scheduled_at": "2026-12-09T12:00", "number_fix": 0})
        self.assertEqual(st, 200)
        st, _, js = self.req("POST", "/api/schedule", {"candidate_id": b, "base_version": 1, "text": TEXT, "reply": "https://example.com/1",
                                                       "scheduled_at": "2026-12-09T12:00", "number_fix": 0})
        self.assertEqual((st, js["reason"]), (409, "この日時にはほかの予約があります"))
        st, _, js = self.req("POST", "/api/schedule", {"candidate_id": b, "base_version": 1, "text": "あ" * 701, "reply": "https://example.com/1",
                                                       "scheduled_at": "2026-12-10T12:00", "number_fix": 0})
        self.assertEqual((st, js["reason"]), (409, "700字を超えています"))

    def test_a27_slots_endpoints(self):
        st, _, js = self.req("GET", "/api/slots", origin=None)
        self.assertEqual((st, js["hours"]), (200, [8, 10, 12, 14, 16, 18, 20, 22, 24]))
        st, _, js = self.req("POST", "/api/slots", {"start": 6, "end": 22, "step": 3})
        self.assertEqual((st, js["hours"]), (200, [6, 9, 12, 15, 18, 21]))
        st, _, js = self.req("POST", "/api/slots", {"start": 8, "end": 20, "step": 0})
        self.assertEqual((st, js["reason"]), (400, "開始・終了・間隔を見直してください"))
        self.assertEqual(self.req("POST", "/api/slots", {"start": 8, "end": 25, "step": 2}, origin="http://evil.example")[0], 403)
        self.assertEqual(self.req("GET", "/api/slots", origin=None)[2]["hours"], [6, 9, 12, 15, 18, 21])

    def test_a26_bulk_endpoint(self):
        a, b = self.cids
        items = [{"candidate_id": a, "base_version": 1, "scheduled_at": "2026-12-08T10:00"},
                 {"candidate_id": b, "base_version": 1, "scheduled_at": "2026-12-08T10:00"}]
        before = self.counts()
        st, _, js = self.req("POST", "/api/schedule_bulk", {"items": items})
        self.assertEqual((st, js["candidate_id"], js["reason"]), (409, b, "この日時にはほかの予約があります"))
        self.assertEqual(self.counts(), before)
        self.assertEqual(self.req("POST", "/api/schedule_bulk", {"items": items}, cookie="xc=wrong")[0], 403)
        items[1]["scheduled_at"] = "2026-12-08T12:00"
        st, _, js = self.req("POST", "/api/schedule_bulk", {"items": items})
        self.assertEqual((st, js["scheduled"]), (200, 2))
        self.assertEqual(self.counts(), (before[0], before[1] + 2))
        self.assertEqual(self.req("POST", "/api/schedule_bulk", {"items": []})[0], 400)
        self.assertEqual(self.req("POST", "/api/schedule_bulk", {"items": "x"})[0], 400)

    def test_bad_input(self):
        before = self.counts()
        st, _, _ = self.req("POST", "/api/draft", {"candidate_id": self.cids[0], "base_version": 1, "text": "あ" * 2001,
                                                   "reply": "https://e.com", "note": "", "number_fix": 0})
        self.assertEqual(st, 400)
        st, _, _ = self.req("POST", "/api/decide", {"candidate_id": "x"})
        self.assertEqual(st, 400)
        self.assertEqual(self.counts(), before)


class TestTestMode(Base):
    test_token = "T" * 43

    def test_header_and_query_token(self):
        self.assertEqual(self.req("GET", f"/?k={self.test_token}", cookie=None, origin=None)[0], 200)
        self.assertEqual(self.req("GET", f"/?k={self.test_token}", cookie=None, origin=None)[0], 200)
        self.assertEqual(self.req("GET", "/api/day?d=2026-12-08", cookie=None, origin=None,
                                  headers={"X-Curator-Test-Token": self.test_token})[0], 200)
        self.assertEqual(self.req("GET", "/api/day?d=2026-12-08", cookie=None, origin=None)[0], 403)
        st, _, _ = self.req("POST", "/api/decide", {"candidate_id": self.cids[0], "draft_version": 1, "action": "adopt"},
                            cookie=None, origin="http://evil.example", headers={"X-Curator-Test-Token": self.test_token})
        self.assertEqual(st, 403)

    def test_non_ascii_tokens_are_403_not_500(self):
        # 試験の口では見出しと ?k= の合言葉を毎回比べる（本番の ?k= は 1 回目の後に比べずに断るので、ここで確かめる）
        self.assertEqual(self.req("GET", "/api/day?d=2026-12-08", cookie=None, origin=None,
                                  headers={"X-Curator-Test-Token": "あ".encode("utf-8")})[0], 403)
        self.assertEqual(self.req("GET", "/api/day?d=2026-12-08&k=%E3%81%82", cookie=None, origin=None)[0], 403)

    def test_refuses_prod_data(self):
        with self.assertRaises(SystemExit):
            server.make_server(store.PROD_ROOT / "data", static_dir=self.static, test_token="x", now=NOW)


class TestCaching(Base):
    """読み込みの速さ（2026-12-04）。版の付いた CSS・JS は長く取り置かせ、版の無いものは ETag で確かめさせ、文字は gzip で縮める。"""
    test_token = "t"

    def setUp(self):
        super().setUp()
        (self.static / "page.html").write_text('<link rel="stylesheet" href="/static/page.css">\n'
                                               '<link rel="manifest" href="/static/manifest.webmanifest">\n'
                                               '<script src="/static/page.js"></script>')
        (self.static / "page.js").write_text("const a = 1;\n" * 400)  # 縮める下限（1KB）を超える大きさ
        (self.static / "manifest.webmanifest").write_text("{}")

    def get(self, path, **h):
        return self.req("GET", path, cookie=None, origin=None, headers={"X-Curator-Test-Token": "t", **h})

    def test_page_stamps_css_and_js_only(self):
        import re
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        c.request("GET", "/", headers={"Host": f"127.0.0.1:{self.port}", "X-Curator-Test-Token": "t"})
        r = c.getresponse()
        html = r.read().decode()
        c.close()
        self.assertEqual(r.status, 200)
        self.assertRegex(html, r'href="/static/page\.css\?v=[0-9a-f]{12}"')
        self.assertRegex(html, r'src="/static/page\.js\?v=[0-9a-f]{12}"')
        self.assertIn('href="/static/manifest.webmanifest"', html)  # manifest には版を付けない（PWA の名札を変えない）
        self.assertEqual(r.getheader("Cache-Control"), "no-store")  # HTML は毎回取る（新しい版を拾うため）
        v = re.search(r'page\.js\?v=([0-9a-f]{12})', html).group(1)
        st, r, _ = self.get(f"/static/page.js?v={v}")
        self.assertEqual((st, r.getheader("Cache-Control")), (200, "max-age=31536000, immutable"))
        self.assertEqual(r.getheader("ETag"), f'"{v}"')

    def test_unstamped_or_stale_version_is_revalidated(self):
        for path in ["/static/page.js", "/static/page.js?v=000000000000"]:
            st, r, _ = self.get(path)
            self.assertEqual((st, r.getheader("Cache-Control")), (200, "no-cache"), path)

    def test_etag_304(self):
        st, r, _ = self.get("/static/page.js")
        et = r.getheader("ETag")
        st, r, _ = self.get("/static/page.js", **{"If-None-Match": et})
        self.assertEqual(st, 304)
        self.assertEqual(r.getheader("ETag"), et)
        # 中身が変われば版も変わり、古い ETag では 304 にしない
        (self.static / "page.js").write_text("const b = 2;\n" * 400)
        st, r, _ = self.get("/static/page.js", **{"If-None-Match": et})
        self.assertEqual(st, 200)
        self.assertNotEqual(r.getheader("ETag"), et)

    def test_gzip_when_accepted(self):
        import gzip as gz
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        c.request("GET", "/static/page.js", headers={"Host": f"127.0.0.1:{self.port}", "Accept-Encoding": "gzip, br"})
        r = c.getresponse()
        body = r.read()
        c.close()
        self.assertEqual(r.getheader("Content-Encoding"), "gzip")
        self.assertEqual(r.getheader("Vary"), "Accept-Encoding")
        self.assertEqual(gz.decompress(body), (self.static / "page.js").read_bytes())
        self.assertEqual(int(r.getheader("Content-Length")), len(body))
        st, r, _ = self.get("/static/page.js")  # 受けられない相手には縮めない
        self.assertIsNone(r.getheader("Content-Encoding"))

    def test_api_json_gzip_and_no_store(self):
        import gzip as gz
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        c.request("GET", "/api/day?d=2026-12-08", headers={"Host": f"127.0.0.1:{self.port}", "Accept-Encoding": "gzip",
                                                           "X-Curator-Test-Token": "t"})
        r = c.getresponse()
        body = r.read()
        c.close()
        self.assertEqual(r.status, 200)
        self.assertEqual(r.getheader("Content-Encoding"), "gzip")
        self.assertEqual(r.getheader("Cache-Control"), "no-store")
        self.assertIn("candidates", json.loads(gz.decompress(body)))

    def test_single_cache_control_header(self):
        # extra の見出しは既定を置き換える（以前は sw.js に no-store と no-cache が 2 本並んでいた）
        for path in ["/sw.js", "/static/page.js", "/static/page.js?v=x", "/", "/api/day?d=2026-12-08"]:
            st, r, _ = self.get(path)
            self.assertEqual(len([k for k, _ in r.getheaders() if k.lower() == "cache-control"]), 1, path)
        self.assertEqual(self.get("/sw.js")[1].getheader("Cache-Control"), "no-cache")


class TestIdle(unittest.TestCase):
    def test_stops_after_idle(self):
        with tempfile.TemporaryDirectory() as t:
            d = Path(t) / "data"
            store.open_db(d / "state.sqlite").close()
            srv = server.make_server(d, static_dir=Path(t), now=NOW, idle_timeout=0.3)
            (d / "server.pid").write_text("1")
            th = threading.Thread(target=srv.serve_forever, daemon=True)
            th.start()
            th.join(timeout=5)
            self.assertFalse(th.is_alive())
            self.assertFalse((d / "server.pid").exists())
            srv.server_close()


if __name__ == "__main__":
    unittest.main()
