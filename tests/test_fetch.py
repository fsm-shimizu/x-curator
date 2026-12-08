"""元記事の取得（SPEC S11 の (1)〜(6)、A5 の取得の部分）と、情報源の取得 `http_get`（model-radar の写し）。

本物のネットワークには出ない。名前解決と接続は `resolver`・`connector` で差し替えるか、`127.0.0.1` に
試験の中で起こしたサーバーを使う。https の事例は、試験の中で `openssl` で作った自己署名の証明書の手元の TLS サーバーで行う。
"""
import http.client
import os
import socket
import ssl
import subprocess
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock
from urllib.parse import parse_qs, urlsplit

from x_curator.fetch import HostNotAllowed, default_connector, default_resolver, fetch_article, http_get

UA = "Mozilla/5.0 (x-curator-test)"
RESULT_KEYS = {"ok", "text", "final_url", "status", "error"}
ERRORS = {"scheme", "address", "redirects", "status", "size", "timeout", "network", "tls"}
GLOBAL_IP = "93.184.216.34"


class _Server(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address):  # 相手が先に切った・握手に失敗した、は試験の中では普通
        pass


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"  # 応答のあとに切る（Content-Length が無くても本文の終わりが分かる）

    def log_message(self, *args):
        pass

    def do_GET(self):
        srv = self.server
        srv.hits.append((self.path, dict(self.headers.items())))
        route = srv.routes.get(self.path.split("?")[0])
        if route is None:
            self.send_response(404)
            self.end_headers()
            return
        route(self)


def reply(status=200, body=b"", headers=(), declare_length=True):
    def route(h):
        h.send_response(status)
        for k, v in headers:
            h.send_header(k, v)
        if declare_length:
            h.send_header("Content-Length", str(len(body)))
        h.end_headers()
        h.wfile.write(body)

    return route


def redirect(location, status=302):
    return reply(status, b"", [("Location", location)])


def start_server(tls_files=None):
    srv = _Server(("127.0.0.1", 0), _Handler)
    srv.hits, srv.routes = [], {}
    if tls_files:
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(*tls_files)
        srv.socket = ctx.wrap_socket(srv.socket, server_side=True, do_handshake_on_connect=False)
    threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()
    return srv


class Resolver:
    """名前 → IP の表で答え、呼ばれた名前を順に残す。"""

    def __init__(self, table):
        self.table, self.calls = table, []

    def __call__(self, host):
        self.calls.append(host)
        if host not in self.table:
            raise socket.gaierror(8, "no such name in the test table")
        return list(self.table[host])


class Connector:
    """渡された (ip, port, host, tls) を残し、手元の試験サーバーへつなぐ。fail_ips の IP は接続に失敗させる。"""

    def __init__(self, port, fail_ips=(), error=ConnectionRefusedError):
        self.port, self.fail_ips, self.error, self.calls = port, set(fail_ips), error, []

    def __call__(self, ip, port, host, tls, timeout):
        self.calls.append((ip, port, host, tls))
        if ip in self.fail_ips:
            raise self.error("test: refused")
        return http.client.HTTPConnection("127.0.0.1", self.port, timeout=timeout)


class FetchBase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = start_server()
        cls.port = cls.srv.server_address[1]

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()

    def setUp(self):
        self.srv.hits.clear()
        self.srv.routes.clear()

    def fetch(self, url, table=None, **kw):
        """名前を表で解決し、手元のサーバーへつなぐ形で取る。"""
        self.resolver = Resolver(table if table is not None else {"public.example": [GLOBAL_IP], "other.example": [GLOBAL_IP]})
        self.connector = Connector(self.port, kw.pop("fail_ips", ()))
        r = fetch_article(url, user_agent=UA, resolver=self.resolver, connector=self.connector, **kw)
        self.assertEqual(set(r), RESULT_KEYS)
        self.assertIn(r["ok"], (True, False))
        if r["ok"]:
            self.assertIsNone(r["error"])
        else:
            self.assertEqual(r["text"], "")
            self.assertIn(r["error"], ERRORS)
        return r


class SuccessAndShape(FetchBase):
    def test_ok_result_shape_user_agent_and_host_header(self):
        self.srv.routes["/ok"] = reply(200, "<html>こんにちは</html>".encode("utf-8"), [("Content-Type", "text/html; charset=utf-8")])
        r = self.fetch("http://public.example/ok?x=1")
        self.assertEqual(
            r,
            {"ok": True, "text": "<html>こんにちは</html>", "final_url": "http://public.example/ok?x=1", "status": 200, "error": None},
        )
        path, headers = self.srv.hits[0]
        self.assertEqual(path, "/ok?x=1")
        self.assertEqual(headers["User-Agent"], UA)
        self.assertEqual(self.connector.calls, [(GLOBAL_IP, 80, "public.example", False)])

    def test_connector_gets_the_same_ip_the_check_passed_and_the_name_is_resolved_once_per_hop(self):
        self.srv.routes["/a"] = redirect("http://other.example/b")
        self.srv.routes["/b"] = reply(200, b"done")
        table = {"public.example": ["2606:4700::1111"], "other.example": [GLOBAL_IP]}
        r = self.fetch("http://public.example/a", table)
        self.assertTrue(r["ok"])
        self.assertEqual(r["final_url"], "http://other.example/b")
        self.assertEqual(self.resolver.calls, ["public.example", "other.example"])
        self.assertEqual(
            self.connector.calls,
            [("2606:4700::1111", 80, "public.example", False), (GLOBAL_IP, 80, "other.example", False)],
        )

    def test_only_the_ips_that_pass_the_check_are_tried_in_order(self):
        self.srv.routes["/ok"] = reply(200, b"x")
        table = {"public.example": ["10.0.0.5", "127.0.0.1", GLOBAL_IP, "8.8.8.8"]}
        r = self.fetch("http://public.example/ok", table, fail_ips=[GLOBAL_IP])
        self.assertTrue(r["ok"])
        self.assertEqual([c[0] for c in self.connector.calls], [GLOBAL_IP, "8.8.8.8"])

    def test_every_passing_ip_failing_is_a_network_error(self):
        table = {"public.example": ["10.0.0.5", GLOBAL_IP]}
        r = self.fetch("http://public.example/ok", table, fail_ips=[GLOBAL_IP])
        self.assertEqual((r["ok"], r["error"]), (False, "network"))
        self.assertEqual([c[0] for c in self.connector.calls], [GLOBAL_IP])

    def test_duplicate_ips_from_the_resolver_are_tried_once(self):
        table = {"public.example": [GLOBAL_IP, GLOBAL_IP]}
        self.fetch("http://public.example/ok", table, fail_ips=[GLOBAL_IP])
        self.assertEqual(len(self.connector.calls), 1)

    def test_non_ascii_path_and_query_are_percent_encoded_and_fragment_is_not_sent(self):
        self.srv.routes["/%E3%81%82"] = reply(200, b"ok")
        r = self.fetch("http://public.example/あ?q=い#frag")
        self.assertTrue(r["ok"], r)
        self.assertEqual(self.srv.hits[0][0], "/%E3%81%82?q=%E3%81%84")

    def test_explicit_port_is_passed_to_the_connector(self):
        self.srv.routes["/ok"] = reply(200, b"x")
        self.fetch("http://public.example:8080/ok")
        self.assertEqual(self.connector.calls[0][1], 8080)

    def test_urls_that_cannot_be_parsed_come_back_as_failures_not_exceptions(self):
        urls = ("", "http://", "http:///x", "http://public.example:99999/", "http://[::1/", "not a url")
        for url in urls:
            r = self.fetch(url)
            self.assertFalse(r["ok"], url)
            self.assertEqual(self.connector.calls, [], url)
        self.assertEqual(self.srv.hits, [])


class SchemeRule(FetchBase):
    """S11 (1): 最初の URL と転送先のスキームは http か https だけ。"""

    def test_file_url_is_refused_without_resolving_or_connecting(self):
        for url in ("file:///etc/hosts", "FILE:///etc/hosts", "ftp://public.example/x", "gopher://public.example/", "javascript:alert(1)", "data:text/html,x"):
            r = self.fetch(url)
            self.assertEqual((r["ok"], r["error"], r["status"]), (False, "scheme", None), url)
        self.assertEqual(self.resolver.calls, [])
        self.assertEqual(self.connector.calls, [])

    def test_redirect_to_ftp_is_refused_after_the_first_request(self):
        self.srv.routes["/to-ftp"] = redirect("ftp://public.example/secret")
        r = self.fetch("http://public.example/to-ftp")
        self.assertEqual((r["ok"], r["error"]), (False, "scheme"))
        self.assertEqual([p for p, _ in self.srv.hits], ["/to-ftp"])
        self.assertEqual(self.resolver.calls, ["public.example"])

    def test_redirect_to_file_is_refused(self):
        self.srv.routes["/to-file"] = redirect("file:///etc/hosts")
        r = self.fetch("http://public.example/to-file")
        self.assertEqual((r["ok"], r["error"]), (False, "scheme"))

    def test_uppercase_scheme_in_a_normal_url_works(self):
        self.srv.routes["/ok"] = reply(200, b"x")
        self.assertTrue(self.fetch("HTTP://public.example/ok")["ok"])


class AddressRule(FetchBase):
    """S11 (2): 解決した IP が global でなければ接続しない。"""

    BLOCKED = [
        "127.0.0.1", "127.255.255.254", "10.0.0.1", "172.16.0.1", "172.31.255.255", "192.168.1.1", "169.254.169.254",
        "100.64.0.1", "100.127.255.255", "0.0.0.0", "224.0.0.1", "239.255.255.250", "255.255.255.255", "198.18.0.1", "192.0.2.1", "240.0.0.1",
        "::1", "::", "fc00::1", "fd12:3456::1", "fe80::1", "ff02::1", "fec0::1",
        "::ffff:127.0.0.1", "::ffff:10.0.0.1", "::ffff:169.254.169.254", "::ffff:224.0.0.1", "::ffff:239.255.255.250",
        "64:ff9b::7f00:1", "64:ff9b::808:808", "64:ff9b:1::1", "2002:7f00:1::", "2002:808:808::", "::7f00:1", "::127.0.0.1",
    ]
    ALLOWED = [GLOBAL_IP, "8.8.8.8", "1.1.1.1", "2606:4700::1111", "2001:4860:4860::8888", "::ffff:8.8.8.8"]

    def test_every_non_global_ip_is_refused_and_never_connected(self):
        self.assertGreater(len(self.BLOCKED), 30)
        for ip in self.BLOCKED:
            r = self.fetch("http://public.example/ok", {"public.example": [ip]})
            self.assertEqual((r["ok"], r["error"]), (False, "address"), ip)
        self.assertEqual(self.connector.calls, [])
        self.assertEqual(self.srv.hits, [])

    def test_global_ips_pass(self):
        self.assertGreater(len(self.ALLOWED), 4)
        self.srv.routes["/ok"] = reply(200, b"x")
        for ip in self.ALLOWED:
            r = self.fetch("http://public.example/ok", {"public.example": [ip]})
            self.assertTrue(r["ok"], ip)
            self.assertEqual(self.connector.calls[0][0], ip)

    def test_loopback_literal_with_the_test_server_port_never_reaches_the_server(self):
        # 既定の resolver・connector のまま。判定が外れれば手元のサーバーに要求が届く
        r = fetch_article(f"http://127.0.0.1:{self.port}/secret", user_agent=UA)
        self.assertEqual((r["ok"], r["error"]), (False, "address"))
        self.assertEqual(self.srv.hits, [])

    def test_private_and_link_local_literals_are_refused_without_touching_the_network(self):
        for url in ("http://192.168.1.1/", "http://169.254.169.254/latest/meta-data/", "http://10.0.0.1/", "http://[::1]/", "http://[fd00::1]:8080/", "http://[64:ff9b::7f00:1]/"):
            r = self.fetch(url)
            self.assertEqual((r["ok"], r["error"]), (False, "address"), url)
        self.assertEqual(self.connector.calls, [])

    def test_odd_spellings_of_loopback_are_refused(self):
        # 名前解決（getaddrinfo）は 2130706433 や 0x7f.1 を 127.0.0.1 にする。ここでは解決の結果で判定されることを見る
        table = {"2130706433": ["127.0.0.1"], "0x7f.1": ["127.0.0.1"], "localhost": ["::1", "127.0.0.1"], "localtest.example": ["127.0.0.1"]}
        for host in table:
            r = self.fetch(f"http://{host}/", table)
            self.assertEqual((r["ok"], r["error"]), (False, "address"), host)
        self.assertEqual(self.connector.calls, [])

    def test_name_resolving_to_nat64_loopback_is_refused(self):
        r = self.fetch("http://nat64.example/", {"nat64.example": ["64:ff9b::7f00:1"]})
        self.assertEqual((r["ok"], r["error"]), (False, "address"))
        self.assertEqual(self.connector.calls, [])
        self.assertEqual(self.srv.hits, [])

    def test_redirect_to_loopback_literal_is_refused_and_the_target_gets_no_request(self):
        self.srv.routes["/to-loopback"] = redirect(f"http://127.0.0.1:{self.port}/secret")
        self.srv.routes["/secret"] = reply(200, b"SECRET")
        r = self.fetch("http://public.example/to-loopback")
        self.assertEqual((r["ok"], r["error"]), (False, "address"))
        self.assertEqual([p for p, _ in self.srv.hits], ["/to-loopback"])
        self.assertEqual(len(self.connector.calls), 1)

    def test_redirect_to_a_name_that_resolves_to_a_private_ip_is_refused(self):
        self.srv.routes["/to-evil"] = redirect("http://evil.example/secret")
        table = {"public.example": [GLOBAL_IP], "evil.example": ["192.168.1.1"]}
        r = self.fetch("http://public.example/to-evil", table)
        self.assertEqual((r["ok"], r["error"]), (False, "address"))
        self.assertEqual(self.resolver.calls, ["public.example", "evil.example"])
        self.assertEqual(len(self.connector.calls), 1)

    def test_redirect_to_the_cloud_metadata_address_is_refused(self):
        self.srv.routes["/meta"] = redirect("http://169.254.169.254/latest/meta-data/", 301)
        r = self.fetch("http://public.example/meta")
        self.assertEqual((r["ok"], r["error"]), (False, "address"))

    def test_resolver_failure_is_a_network_error(self):
        r = self.fetch("http://nowhere.example/", {})
        self.assertEqual((r["ok"], r["error"]), (False, "network"))

    def test_resolver_returning_nothing_is_a_network_error(self):
        r = self.fetch("http://public.example/", {"public.example": []})
        self.assertEqual((r["ok"], r["error"]), (False, "network"))

    def test_default_resolver_returns_ip_strings(self):
        ips = default_resolver("localhost")
        self.assertIsInstance(ips, list)
        self.assertTrue(ips)
        self.assertTrue(all(isinstance(i, str) and "%" not in i for i in ips))
        self.assertTrue(set(ips) & {"127.0.0.1", "::1"})


class Redirects(FetchBase):
    def hop(self, h):
        n = int(parse_qs(urlsplit(h.path).query)["n"][0])
        (reply(200, b"end") if n == 0 else redirect(f"/hop?n={n - 1}"))(h)

    def test_five_redirects_are_followed_and_the_sixth_is_not(self):
        self.srv.routes["/hop"] = self.hop
        ok = self.fetch("http://public.example/hop?n=5")
        self.assertTrue(ok["ok"])
        self.assertEqual(ok["final_url"], "http://public.example/hop?n=0")
        self.assertEqual(len(self.srv.hits), 6)
        self.srv.hits.clear()
        ng = self.fetch("http://public.example/hop?n=6")
        self.assertEqual((ng["ok"], ng["error"]), (False, "redirects"))
        self.assertEqual(len(self.srv.hits), 6)  # 6 本目の転送の先は取りに行かない

    def test_max_redirects_is_a_parameter(self):
        self.srv.routes["/hop"] = self.hop
        self.assertTrue(self.fetch("http://public.example/hop?n=2", max_redirects=2)["ok"])
        self.assertEqual(self.fetch("http://public.example/hop?n=3", max_redirects=2)["error"], "redirects")

    def test_a_redirect_loop_ends_in_redirects(self):
        self.srv.routes["/loop"] = redirect("/loop")
        self.assertEqual(self.fetch("http://public.example/loop")["error"], "redirects")

    def test_relative_and_absolute_locations_and_all_redirect_statuses(self):
        self.srv.routes["/ok"] = reply(200, b"fin")
        for i, status in enumerate((301, 302, 303, 307, 308)):
            self.srv.routes[f"/r{i}"] = redirect("/ok" if i % 2 else "http://public.example/ok", status)
            r = self.fetch(f"http://public.example/r{i}")
            self.assertTrue(r["ok"], status)
            self.assertEqual(r["text"], "fin")

    def test_redirect_without_location_is_a_status_failure(self):
        self.srv.routes["/bare"] = reply(302, b"")
        r = self.fetch("http://public.example/bare")
        self.assertEqual((r["ok"], r["error"], r["status"]), (False, "status", 302))

    def test_each_hop_sends_its_own_host_name_to_the_connector(self):
        self.srv.routes["/a"] = redirect("http://other.example:8081/b")
        self.srv.routes["/b"] = reply(200, b"x")
        self.fetch("http://public.example/a")
        self.assertEqual([(c[1], c[2]) for c in self.connector.calls], [(80, "public.example"), (8081, "other.example")])


class StatusSizeTimeout(FetchBase):
    def test_4xx_and_5xx_are_status_failures_with_the_code(self):
        for code in (400, 403, 404, 410, 429, 500, 503):
            self.srv.routes["/s"] = reply(code, b"nope")
            r = self.fetch("http://public.example/s")
            self.assertEqual((r["ok"], r["error"], r["status"], r["text"]), (False, "status", code, ""))

    def test_body_over_the_limit_is_a_size_failure_with_or_without_content_length(self):
        self.srv.routes["/big"] = reply(200, b"x" * 1001)
        self.srv.routes["/big-nolen"] = reply(200, b"x" * 1001, declare_length=False)
        self.srv.routes["/liar"] = reply(200, b"", [("Content-Length", "99999999")], declare_length=False)
        for path in ("/big", "/big-nolen", "/liar"):
            r = self.fetch("http://public.example" + path, max_bytes=1000)
            self.assertEqual((r["ok"], r["error"]), (False, "size"), path)

    def test_body_at_the_limit_is_returned(self):
        self.srv.routes["/edge"] = reply(200, b"x" * 1000)
        self.srv.routes["/edge-nolen"] = reply(200, b"x" * 1000, declare_length=False)
        for path in ("/edge", "/edge-nolen"):
            r = self.fetch("http://public.example" + path, max_bytes=1000)
            self.assertTrue(r["ok"], path)
            self.assertEqual(len(r["text"]), 1000)

    def test_default_limit_is_two_megabytes(self):
        self.srv.routes["/edge"] = reply(200, b"x" * 2_000_000)
        self.srv.routes["/over"] = reply(200, b"x" * 2_000_001)
        self.assertTrue(self.fetch("http://public.example/edge")["ok"])
        self.assertEqual(self.fetch("http://public.example/over")["error"], "size")

    def test_slow_first_byte_is_a_timeout(self):
        def slow(h):
            time.sleep(1.5)
            reply(200, b"late")(h)

        self.srv.routes["/slow"] = slow
        t0 = time.monotonic()
        r = self.fetch("http://public.example/slow", timeout=0.3)
        self.assertEqual((r["ok"], r["error"]), (False, "timeout"))
        self.assertLess(time.monotonic() - t0, 1.2)

    def test_slow_name_resolution_is_bound_by_the_total_deadline(self):
        def slow_resolver(host):
            time.sleep(1.5)
            return [GLOBAL_IP]

        self.srv.routes["/r"] = reply(200, b"ok")
        t0 = time.monotonic()
        r = fetch_article("http://public.example/r", user_agent=UA, resolver=slow_resolver,
                          connector=Connector(self.port), timeout=0.3)
        self.assertEqual((r["ok"], r["error"]), (False, "timeout"))
        self.assertLess(time.monotonic() - t0, 1.0)

    def test_end_of_body_after_the_deadline_is_a_timeout(self):
        def late_eof(h):
            time.sleep(0.2)
            h.send_response(200)
            h.end_headers()
            h.wfile.write(b"x" * 10)
            h.wfile.flush()
            time.sleep(0.25)  # 本文の終わり（接続を閉じる）は全体の期限 0.3 秒を過ぎてから届く

        self.srv.routes["/late"] = late_eof
        r = self.fetch("http://public.example/late", timeout=0.3)
        self.assertEqual((r["ok"], r["error"]), (False, "timeout"))

    def test_slow_drip_headers_hit_the_total_deadline(self):
        def drip_headers(h):
            h.wfile.write(b"HTTP/1.1 200 OK\r\n")
            for i in range(8):
                time.sleep(0.25)
                h.wfile.write(f"X-H{i}: v\r\n".encode())
                h.wfile.flush()
            h.wfile.write(b"\r\nbody")

        self.srv.routes["/hdr"] = drip_headers
        t0 = time.monotonic()
        r = self.fetch("http://public.example/hdr", timeout=0.6)
        self.assertEqual((r["ok"], r["error"]), (False, "timeout"))
        self.assertLess(time.monotonic() - t0, 1.5)

    def test_body_shorter_than_content_length_is_a_failure(self):
        def short(h):
            h.send_response(200)
            h.send_header("Content-Length", "1000")
            h.send_header("Connection", "close")
            h.end_headers()
            h.wfile.write(b"x" * 100)
            h.wfile.flush()
            h.close_connection = True

        self.srv.routes["/short"] = short
        r = self.fetch("http://public.example/short")
        self.assertEqual((r["ok"], r["error"]), (False, "network"))

    def test_slow_drip_body_hits_the_total_deadline(self):
        def drip(h):
            h.send_response(200)
            h.end_headers()
            for _ in range(20):
                h.wfile.write(b"x" * 10)
                h.wfile.flush()
                time.sleep(0.15)

        self.srv.routes["/drip"] = drip
        t0 = time.monotonic()
        r = self.fetch("http://public.example/drip", timeout=0.6)  # 1 回の読みは 0.15 秒で返るが、全体は 3 秒かかる
        self.assertEqual((r["ok"], r["error"]), (False, "timeout"))
        self.assertLess(time.monotonic() - t0, 2.0)

    def test_connection_errors_map_to_the_contract_words(self):
        cases = [
            (ConnectionRefusedError, "network"),
            (ConnectionResetError, "network"),
            (OSError, "network"),
            (TimeoutError, "timeout"),
            (socket.timeout, "timeout"),
            (ssl.SSLCertVerificationError, "tls"),
        ]
        for exc, word in cases:
            conn = Connector(self.port, fail_ips=[GLOBAL_IP], error=exc)
            r = fetch_article("http://public.example/x", user_agent=UA, resolver=Resolver({"public.example": [GLOBAL_IP]}), connector=conn)
            self.assertEqual((r["ok"], r["error"]), (False, word), exc.__name__)

    def test_a_server_that_hangs_up_without_a_response_is_a_network_error(self):
        def hang_up(h):
            h.connection.close()

        self.srv.routes["/hup"] = hang_up
        r = self.fetch("http://public.example/hup")
        self.assertEqual((r["ok"], r["error"]), (False, "network"))


class Decoding(FetchBase):
    def served(self, body, content_type=None):
        headers = [("Content-Type", content_type)] if content_type else []
        self.srv.routes["/p"] = reply(200, body, headers)
        return self.fetch("http://public.example/p")

    def test_euc_jp_charset_in_the_header(self):
        text = "<html><body>日本語のページ：本文の取り出し</body></html>"
        r = self.served(text.encode("euc-jp"), "text/html; charset=EUC-JP")
        self.assertEqual(r["text"], text)

    def test_shift_jis_charset_in_the_header_is_also_decoded(self):
        text = "<p>機種依存の字　①　日本語</p>"
        r = self.served(text.encode("cp932"), 'text/html; charset="Shift_JIS"')
        self.assertEqual(r["text"], "<p>機種依存の字　①　日本語</p>")

    def test_meta_charset_is_used_when_the_header_has_none(self):
        text = '<html><head><meta charset="euc-jp"></head><body>本文は日本語です</body></html>'
        self.assertEqual(self.served(text.encode("euc-jp"), "text/html")["text"], text)
        text2 = '<head><meta http-equiv="Content-Type" content="text/html; charset=Shift_JIS"></head>日本語'
        self.assertEqual(self.served(text2.encode("shift_jis"))["text"], text2)

    def test_header_charset_wins_over_meta(self):
        text = '<meta charset="shift_jis">ああ'
        self.assertEqual(self.served(text.encode("utf-8"), "text/html; charset=utf-8")["text"], text)

    def test_default_is_utf8_and_unreadable_bytes_are_replaced(self):
        r = self.served(b"abc \xff\xfe def " + "日本".encode("utf-8"))
        self.assertEqual(r["text"], "abc �� def 日本")

    def test_unknown_charset_name_falls_back_to_the_next_rule(self):
        self.assertEqual(self.served("日本語".encode("utf-8"), "text/html; charset=no-such-charset")["text"], "日本語")

    def test_utf8_bom_is_dropped(self):
        self.assertEqual(self.served(b"\xef\xbb\xbf<p>x</p>", "text/html; charset=utf-8")["text"], "<p>x</p>")


class NoProxy(FetchBase):
    def test_default_connector_ignores_proxy_environment_variables(self):
        self.srv.routes["/ok"] = reply(200, b"direct")
        env = {k: "http://127.0.0.1:9" for k in ("http_proxy", "HTTP_PROXY", "https_proxy", "HTTPS_PROXY", "all_proxy", "ALL_PROXY")}
        with mock.patch.dict(os.environ, env):
            conn = default_connector("127.0.0.1", self.port, "public.example", False, 5)
            conn.request("GET", "/ok", headers={"User-Agent": UA})
            resp = conn.getresponse()
            self.assertEqual((resp.status, resp.read()), (200, b"direct"))
            conn.close()
        self.assertEqual(len(self.srv.hits), 1)


class DefaultConnector(FetchBase):
    def test_connects_to_the_given_ip_and_sends_the_original_host_name(self):
        self.srv.routes["/ok"] = reply(200, b"x")
        # 名前（public.example）は引けない。引こうとすれば失敗するので、IP にそのままつないだことの証明になる
        conn = default_connector("127.0.0.1", self.port, "public.example", False, 5)
        conn.request("GET", "/ok", headers={"User-Agent": UA})
        self.assertEqual(conn.getresponse().status, 200)
        conn.close()
        self.assertEqual(self.srv.hits[0][1]["Host"], f"public.example:{self.port}")

    def test_https_connection_uses_the_host_name_for_sni_and_checks_the_certificate(self):
        conn = default_connector("127.0.0.1", 1, "public.example", True, 5)
        self.assertIsInstance(conn, http.client.HTTPSConnection)
        conn.close()


class Https(unittest.TestCase):
    """S11 (5): https では証明書と host 名の検査を外さない。手元の TLS サーバーが別の名前の証明書を出す。"""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        d = cls.tmp.name
        cls.cert, cls.key = os.path.join(d, "cert.pem"), os.path.join(d, "key.pem")
        subprocess.run(
            [
                "/usr/bin/openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", cls.key, "-out", cls.cert,
                "-days", "2", "-subj", "/CN=other.example", "-addext", "subjectAltName=DNS:other.example",
                "-addext", "basicConstraints=critical,CA:TRUE",
            ],
            check=True,
            capture_output=True,
        )
        cls.srv = start_server((cls.cert, cls.key))
        cls.port = cls.srv.server_address[1]
        cls.srv.routes["/ok"] = reply(200, "https の本文".encode("utf-8"), [("Content-Type", "text/html; charset=utf-8")])

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()
        cls.tmp.cleanup()

    def setUp(self):
        self.srv.hits.clear()
        self.calls = []

    def connector(self, ip, port, host, tls, timeout):
        # 接続先だけ手元の TLS サーバーに替え、TLS の部分は既定の接続の部品をそのまま使う（信頼する証明書だけ足す）
        self.calls.append((ip, port, host, tls))
        return default_connector("127.0.0.1", self.port, host, tls, timeout, cafile=self.cert)

    def fetch(self, host):
        resolver = Resolver({"good.example": [GLOBAL_IP], "other.example": [GLOBAL_IP]})
        return fetch_article(f"https://{host}/ok", user_agent=UA, resolver=resolver, connector=self.connector)

    def test_certificate_for_another_name_is_a_tls_failure(self):
        r = self.fetch("good.example")
        self.assertEqual((r["ok"], r["error"], r["text"]), (False, "tls", ""))
        self.assertEqual(self.srv.hits, [])  # 検査に失敗した接続では要求を送っていない
        self.assertEqual(self.calls, [(GLOBAL_IP, 443, "good.example", True)])

    def test_control_the_same_server_is_fetched_when_the_name_matches_the_certificate(self):
        r = self.fetch("other.example")
        self.assertEqual((r["ok"], r["text"], r["status"], r["error"]), (True, "https の本文", 200, None))
        self.assertEqual(self.srv.hits[0][1]["Host"], f"other.example:{self.port}")  # 接続先の IP でなく元の名前

    def test_untrusted_certificate_is_a_tls_failure(self):
        # 信頼する証明書を足さない（既定の信頼の集まりだけ）→ 自己署名は通らない
        def plain(ip, port, host, tls, timeout):
            return default_connector("127.0.0.1", self.port, host, tls, timeout)

        resolver = Resolver({"other.example": [GLOBAL_IP]})
        r = fetch_article("https://other.example/ok", user_agent=UA, resolver=resolver, connector=plain)
        self.assertEqual((r["ok"], r["error"]), (False, "tls"))

    def test_https_redirect_to_plain_http_loopback_is_still_refused(self):
        self.srv.routes["/to-loopback"] = redirect("http://127.0.0.1:9/x")
        resolver = Resolver({"other.example": [GLOBAL_IP]})
        r = fetch_article("https://other.example/to-loopback", user_agent=UA, resolver=resolver, connector=self.connector)
        self.assertEqual((r["ok"], r["error"]), (False, "address"))


class HttpGetCopy(unittest.TestCase):
    """情報源の取得 `http_get`（model-radar/src/model_radar/sources.py 55 行の写し）。設定にある host だけへ接続する。"""

    @classmethod
    def setUpClass(cls):
        cls.srv = start_server()
        cls.port = cls.srv.server_address[1]
        cls.base = f"http://127.0.0.1:{cls.port}"

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()

    def setUp(self):
        self.srv.hits.clear()
        self.srv.routes.clear()

    def test_returns_status_and_body_and_sends_the_headers(self):
        self.srv.routes["/f"] = reply(200, b"<rss/>")
        status, body = http_get(self.base + "/f", {"127.0.0.1"}, {"User-Agent": UA})
        self.assertEqual((status, body), (200, b"<rss/>"))
        self.assertEqual(self.srv.hits[0][1]["User-Agent"], UA)

    def test_http_errors_come_back_as_a_status_with_an_empty_body(self):
        self.srv.routes["/gone"] = reply(404, b"nope")
        self.assertEqual(http_get(self.base + "/gone", {"127.0.0.1"}, {"User-Agent": UA}), (404, b""))

    def test_a_host_outside_the_table_is_refused_before_connecting(self):
        with self.assertRaises(HostNotAllowed):
            http_get(f"http://localhost:{self.port}/f", {"127.0.0.1"}, {"User-Agent": UA})
        with self.assertRaises(HostNotAllowed):
            http_get("file:///etc/hosts", {"127.0.0.1"}, {"User-Agent": UA})
        self.assertEqual(self.srv.hits, [])

    def test_a_redirect_to_another_host_is_refused(self):
        self.srv.routes["/r"] = redirect(f"http://localhost:{self.port}/f")
        self.srv.routes["/f"] = reply(200, b"x")
        with self.assertRaises(HostNotAllowed):
            http_get(self.base + "/r", {"127.0.0.1"}, {"User-Agent": UA})
        self.assertEqual([p for p, _ in self.srv.hits], ["/r"])

    def test_a_redirect_inside_the_table_is_followed(self):
        self.srv.routes["/r"] = redirect("/f")
        self.srv.routes["/f"] = reply(200, b"fin")
        self.assertEqual(http_get(self.base + "/r", {"127.0.0.1"}, {"User-Agent": UA}), (200, b"fin"))

    def test_a_redirect_to_a_non_http_scheme_is_refused(self):
        self.srv.routes["/r"] = redirect("ftp://127.0.0.1/f")
        with self.assertRaises(HostNotAllowed):
            http_get(self.base + "/r", {"127.0.0.1"}, {"User-Agent": UA})

    def test_proxy_environment_variables_are_ignored(self):
        self.srv.routes["/f"] = reply(200, b"direct")
        env = {k: "http://127.0.0.1:9" for k in ("http_proxy", "HTTP_PROXY", "all_proxy", "ALL_PROXY")}
        with mock.patch.dict(os.environ, env):
            self.assertEqual(http_get(self.base + "/f", {"127.0.0.1"}, {"User-Agent": UA}), (200, b"direct"))


if __name__ == "__main__":
    unittest.main()
