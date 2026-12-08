"""Buffer の GraphQL の呼び出し（src/x_curator/buffer.py。docs/CONTRACT.md 6 節）と偽の Buffer（tests/fakebuffer.py）の試験。

試験はすべて 127.0.0.1 の偽の Buffer か、送り手を差し替えた呼び出しで行う。本物の Buffer・X・fxTwitter・1Password には触れない。
API キーは目印の文字列 KEY だけを使い、例外・repr・args に出ないことを確かめる。
"""
import copy
import dataclasses
import http.client
import json
import os
import socket
import tempfile
import threading
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock
from zoneinfo import ZoneInfo

from fakebuffer import FakeBuffer
from x_curator import buffer

KEY = "TEST-KEY-MARK-7f3a"
UTC = timezone.utc
JST = ZoneInfo("Asia/Tokyo")
FIX = Path(__file__).parent / "fixtures" / "buffer"
SIX = ["draft", "error", "needs_approval", "scheduled", "sending", "sent"]


def fx(name):
    return json.loads((FIX / name).read_text(encoding="utf-8"))


CI = fx("create-input.json")
TEXT = CI["text"]
REPLY = CI["metadata"]["twitter"]["thread"][1]["text"]
CH = CI["channelId"]
DUE = datetime(2026, 12, 2, 2, 12, tzinfo=UTC)
CREATE_ID = "6b0f7d14667b9591ecffaf7e"


def resp(name):
    """実物の fixture を、偽の Buffer の台本の 1 応答にする（本文・状態・ratelimit の見出し）。"""
    f = fx(name)
    r = {"http": f.get("http", 200), "body": f["body"] if "body" in f else f}
    if "ratelimit_lines" in f:
        r["headers"] = [("ratelimit", line) for line in f["ratelimit_lines"]]
    return r


def create_ok_body():
    return copy.deepcopy(fx("create-ok.json")["body"])


def err_body(code, message="m"):
    return {"errors": [{"message": message, "extensions": {"code": code}}], "data": None}


def closed_url():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return f"http://127.0.0.1:{port}/"


def stub(status=200, body=None, headers=(), raw=None, exc=None):
    """送り手の代わり。呼ばれた内容を calls に残す。"""
    calls = []

    def transport(url, data, hdrs, timeout):
        calls.append({"url": url, "body": data, "headers": dict(hdrs), "timeout": timeout})
        if exc is not None:
            raise exc
        return status, list(headers), raw if raw is not None else json.dumps(body).encode("utf-8")

    transport.calls = calls
    return transport


def stub_bc(transport):
    return lambda q, v: buffer.call(q, v, endpoint=buffer.ENDPOINT, key=KEY, transport=transport, timeout=3)


class FbCase(unittest.TestCase):
    def setUp(self):
        self.fb = FakeBuffer().__enter__()
        self.addCleanup(self.fb.__exit__, None, None, None)

    def bc(self, timeout=5, endpoint=None):
        ep = endpoint or self.fb.url
        return lambda q, v: buffer.call(q, v, endpoint=ep, key=KEY, transport=buffer.urllib_transport, timeout=timeout)

    def create(self, bc=None, **kw):
        args = dict(channel_id=CH, text=TEXT, reply=REPLY, due_at=DUE)
        args.update(kw)
        return buffer.create_post(bc or self.bc(), **args)


# ---------------------------------------------------------------------------
# parse_ratelimit
# ---------------------------------------------------------------------------


class ParseRatelimit(unittest.TestCase):
    def test_real_three_lines(self):
        got = buffer.parse_ratelimit(['"15m"; r=149; t=900', '"24h"; r=588; t=76579', '"30d"; r=988; t=2582179'])
        self.assertEqual(got, {"15m": {"remaining": 149, "reset_s": 900}, "24h": {"remaining": 588, "reset_s": 76579},
                               "30d": {"remaining": 988, "reset_s": 2582179}})

    def test_documented_form(self):
        self.assertEqual(buffer.parse_ratelimit(['"150-in-15min";r=98;t=897']), {"15m": {"remaining": 98, "reset_s": 897}})

    def test_comma_joined_line(self):
        got = buffer.parse_ratelimit(['"15m"; r=149; t=900, "24h"; r=588; t=76579,"30d";r=988;t=2582179'])
        self.assertEqual(sorted(got), ["15m", "24h", "30d"])
        self.assertEqual(got["24h"], {"remaining": 588, "reset_s": 76579})

    def test_unreadable_lines_are_skipped(self):
        got = buffer.parse_ratelimit(["garbage", "", '"15m"; r=x; t=900', '"15m"; r=1', '"24h"; r=5; t=6', "\"30d\"; t=3"])
        self.assertEqual(got, {"24h": {"remaining": 5, "reset_s": 6}})

    def test_window_names_are_normalised(self):
        for name, want in [("15min", "15m"), ("15m", "15m"), ("1day", "24h"), ("24h", "24h"), ("30days", "30d"), ("30d", "30d"),
                           ("100-in-1day", "24h"), ("1000-in-30days", "30d")]:
            with self.subTest(name=name):
                self.assertEqual(list(buffer.parse_ratelimit([f'"{name}"; r=1; t=2'])), [want])

    def test_unknown_window_name_kept(self):
        self.assertEqual(buffer.parse_ratelimit(['"burst"; r=1; t=2']), {"burst": {"remaining": 1, "reset_s": 2}})

    def test_empty(self):
        self.assertEqual(buffer.parse_ratelimit([]), {})

    def test_real_fixture_lines(self):
        self.assertEqual(buffer.parse_ratelimit(fx("account.json")["ratelimit_lines"])["15m"], {"remaining": 149, "reset_s": 900})


# ---------------------------------------------------------------------------
# read_key（B15）
# ---------------------------------------------------------------------------


class ReadKey(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "buffer.env"

    def write(self, content, mode=0o600):
        if self.path.exists():
            os.chmod(self.path, 0o600)
        self.path.write_bytes(content if isinstance(content, bytes) else content.encode("utf-8"))
        os.chmod(self.path, mode)

    def assertReason(self, reason):
        with self.assertRaises(buffer.KeyFileError) as cm:
            buffer.read_key(self.path)
        e = cm.exception
        self.assertEqual(e.reason, reason)
        for shown in (str(e), repr(e), repr(e.args), str(e.args)):
            self.assertNotIn(KEY, shown)
        self.assertIsNone(e.__cause__)
        self.assertIsNone(e.__context__)

    def test_missing(self):
        self.assertReason("missing")

    def test_mode_644(self):
        self.write(f"BUFFER_API_KEY={KEY}\n", 0o644)
        self.assertReason("mode")

    def test_mode_other_than_600_is_refused(self):
        for mode in (0o400, 0o640, 0o660, 0o700, 0o666):
            with self.subTest(mode=oct(mode)):
                self.write(f"BUFFER_API_KEY={KEY}\n", mode)
                self.assertReason("mode")

    def test_mode_is_checked_before_format(self):
        self.write(f"{KEY}\nBUFFER_API_KEY=\n", 0o644)
        self.assertReason("mode")

    def test_bad_formats(self):
        for content in ["", "\n", f"BUFFER_API_KEY={KEY}\nBUFFER_API_KEY={KEY}\n", f"BUFFER_API_KEY={KEY}\n\n", f"{KEY}\n",
                        f"BUFFER_API_KEY {KEY}\n", "BUFFER_API_KEY=\n", f"BUFFER_API_KEY={KEY} x\n", f"OTHER_KEY={KEY}\n",
                        f"BUFFER_API_KEY={KEY}\r\n", f" BUFFER_API_KEY={KEY}\n", f"BUFFER_API_KEY={KEY}\n# {KEY}"]:
            with self.subTest(content=content.replace(KEY, "<K>")):
                self.write(content)
                self.assertReason("format")

    def test_not_utf8_is_format_without_leaking(self):
        self.write(b"BUFFER_API_KEY=" + KEY.encode() + b"\xff\xfe\n")
        self.assertReason("format")

    def test_good_line(self):
        for content in (f"BUFFER_API_KEY={KEY}\n", f"BUFFER_API_KEY={KEY}"):
            with self.subTest(content=content.replace(KEY, "<K>")):
                self.write(content)
                self.assertEqual(buffer.read_key(self.path), KEY)
                self.assertEqual(buffer.read_key(str(self.path)), KEY)

    def test_value_may_contain_equals(self):
        self.write("BUFFER_API_KEY=ab=cd==\n")
        self.assertEqual(buffer.read_key(self.path), "ab=cd==")


# ---------------------------------------------------------------------------
# call（送り先・見出し・Reply.kind の順）
# ---------------------------------------------------------------------------


class Call(unittest.TestCase):
    def test_foreign_endpoints_are_refused_and_transport_never_called(self):
        for ep in ["https://evil.example", "http://localhost:1", "https://api.buffer.com.evil.example", "http://127.0.0.1.evil.example/",
                   "https://127.0.0.1:1/", "http://127.0.0.1@evil.example/", "http://evil.example/http://127.0.0.1/",
                   "https://api.buffer.com@evil.example", "http://api.buffer.com", "ftp://127.0.0.1/", "", "127.0.0.1:80",
                   "http://127.0.0.1\\@evil.example/", "http://[::1]:80/", "http://127.0.0.2/", "https://api.buffer.com.evil.example/x"]:
            with self.subTest(endpoint=ep):
                t = stub(body={"data": {}})
                with self.assertRaises(ValueError) as cm:
                    buffer.call("q", {}, endpoint=ep, key=KEY, transport=t, timeout=1)
                self.assertEqual(t.calls, [])
                self.assertNotIn(KEY, str(cm.exception) + repr(cm.exception) + repr(cm.exception.args))

    def test_allowed_endpoints_reach_transport_unchanged(self):
        for ep in [buffer.ENDPOINT, "http://127.0.0.1:8080/", "http://127.0.0.1:1", "http://127.0.0.1/"]:
            with self.subTest(endpoint=ep):
                t = stub(body={"data": {}})
                buffer.call("q", {}, endpoint=ep, key=KEY, transport=t, timeout=1)
                self.assertEqual([c["url"] for c in t.calls], [ep])

    def test_endpoint_constant(self):
        self.assertEqual(buffer.ENDPOINT, "https://api.buffer.com")

    def test_request_shape(self):
        t = stub(body={"data": {}})
        buffer.call("query { x }", {"a": [1, "あ"]}, endpoint=buffer.ENDPOINT, key=KEY, transport=t, timeout=3.5)
        c = t.calls[0]
        self.assertEqual(json.loads(c["body"]), {"query": "query { x }", "variables": {"a": [1, "あ"]}})
        self.assertEqual(c["headers"], {"Authorization": f"Bearer {KEY}", "Content-Type": "application/json", "User-Agent": "x-curator"})
        self.assertEqual(c["timeout"], 3.5)
        self.assertIsInstance(c["body"], bytes)

    def test_authorization_reaches_fake(self):
        with FakeBuffer() as fb:
            r = buffer.call("{ account { id } }", {}, endpoint=fb.url, key=KEY, transport=buffer.urllib_transport, timeout=5)
            self.assertEqual(r.kind, "ok")
            self.assertEqual(fb.requests[0]["auth"], f"Bearer {KEY}")
            self.assertEqual(fb.requests[0]["op"], "account")

    def test_reply_fields(self):
        self.assertEqual({f.name for f in dataclasses.fields(buffer.Reply)}, {"http", "data", "errors", "ratelimit", "kind"})

    def test_reply_parts(self):
        hdrs = [("RateLimit", '"15m"; r=1; t=2'), ("ratelimit-policy", '"30d"; q=1000; w=2592000'), ("ratelimit", '"24h"; r=3; t=4'),
                ("Content-Type", "application/json")]
        body = {"data": {"x": 1}, "errors": [{"message": "m", "extensions": {"code": "BAD_USER_INPUT"}}]}
        r = buffer.call("q", {}, endpoint=buffer.ENDPOINT, key=KEY, transport=stub(200, body, hdrs), timeout=1)
        self.assertEqual((r.http, r.data, r.errors), (200, {"x": 1}, body["errors"]))
        self.assertEqual(r.ratelimit, {"15m": {"remaining": 1, "reset_s": 2}, "24h": {"remaining": 3, "reset_s": 4}})
        r = buffer.call("q", {}, endpoint=buffer.ENDPOINT, key=KEY, transport=stub(200, {"data": {}}), timeout=1)
        self.assertEqual((r.errors, r.ratelimit), ([], {}))

    def test_kind_order_table(self):
        html = b"<html>oops</html>"
        cases = [
            ("429 and UNAUTHORIZED", 429, err_body("UNAUTHORIZED"), None, "rate_limited"),
            ("429 with html", 429, None, html, "rate_limited"),
            ("200 any RATE_LIMIT_EXCEEDED", 200, {"errors": [{"extensions": {"code": "UNAUTHORIZED"}}, {"extensions": {"code": "RATE_LIMIT_EXCEEDED"}}]}, None, "rate_limited"),
            ("401", 401, err_body("UNAUTHENTICATED"), None, "unauthorized"),
            ("401 html", 401, None, html, "unauthorized"),
            ("403 html", 403, None, html, "unauthorized"),
            ("200 UNAUTHORIZED", 200, err_body("UNAUTHORIZED"), None, "unauthorized"),
            ("200 FORBIDDEN", 200, err_body("FORBIDDEN"), None, "unauthorized"),
            ("200 UNAUTHENTICATED", 200, err_body("UNAUTHENTICATED"), None, "unauthorized"),
            ("UNAUTHORIZED before NOT_FOUND", 200, {"errors": [{"extensions": {"code": "NOT_FOUND"}}, {"extensions": {"code": "UNAUTHORIZED"}}]}, None, "unauthorized"),
            ("200 NOT_FOUND", 200, err_body("NOT_FOUND"), None, "not_found"),
            ("500 NOT_FOUND", 500, err_body("NOT_FOUND"), None, "not_found"),
            ("404 html", 404, None, html, "http_error"),
            ("500 json", 500, {"data": None}, None, "http_error"),
            ("400 html", 400, None, html, "http_error"),
            ("200 html", 200, None, html, "malformed"),
            ("200 empty", 200, None, b"", "malformed"),
            ("200 list", 200, [], None, "malformed"),
            ("200 string", 200, "x", None, "malformed"),
            ("200 BAD_USER_INPUT", 200, err_body("BAD_USER_INPUT"), None, "graphql_error"),
            ("200 errors without code", 200, {"errors": [{"message": "x"}], "data": None}, None, "graphql_error"),
            ("200 data", 200, {"data": {}}, None, "ok"),
        ]
        for name, status, body, raw, want in cases:
            with self.subTest(name=name):
                r = buffer.call("q", {}, endpoint=buffer.ENDPOINT, key=KEY, transport=stub(status, body, raw=raw), timeout=1)
                self.assertEqual(r.kind, want)
                self.assertEqual(r.http, status)

    def test_transport_failure_becomes_kind_transport(self):
        for exc in (OSError("down"), TimeoutError("slow"), RuntimeError(f"boom Authorization: Bearer {KEY}"), http.client.IncompleteRead(b"")):
            with self.subTest(exc=type(exc).__name__):
                r = buffer.call("q", {}, endpoint=buffer.ENDPOINT, key=KEY, transport=stub(exc=exc), timeout=1)
                self.assertEqual((r.kind, r.http, r.data, r.errors, r.ratelimit), ("transport", None, None, [], {}))
                self.assertNotIn(KEY, repr(r) + str(r))

    def test_reply_repr_has_no_key(self):
        for t in (stub(body={"data": {"a": 1}}), stub(401, err_body("UNAUTHENTICATED")), stub(raw=b"x")):
            r = buffer.call("q", {}, endpoint=buffer.ENDPOINT, key=KEY, transport=t, timeout=1)
            self.assertNotIn(KEY, repr(r))
            self.assertNotIn("Authorization", repr(r))
            self.assertNotIn("Bearer", repr(r))


# ---------------------------------------------------------------------------
# urllib_transport
# ---------------------------------------------------------------------------


def raw_server(payload):
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    s.listen(1)

    def run():
        c, _ = s.accept()
        c.recv(65536)
        c.sendall(payload)
        c.close()
        s.close()

    threading.Thread(target=run, daemon=True).start()
    return f"http://127.0.0.1:{s.getsockname()[1]}/"


class Transport(FbCase):
    H = {"Authorization": f"Bearer {KEY}", "Content-Type": "application/json", "User-Agent": "x-curator"}

    def post(self, query="{ account { id } }", variables=None, headers=None, url=None, timeout=5):
        body = json.dumps({"query": query, "variables": variables or {}}).encode()
        return buffer.urllib_transport(url or self.fb.url, body, self.H if headers is None else headers, timeout)

    def test_returns_status_headers_body_and_keeps_repeated_ratelimit(self):
        status, headers, body = self.post()
        self.assertEqual(status, 200)
        self.assertEqual(len([v for k, v in headers if k.lower() == "ratelimit"]), 3)
        self.assertTrue(all(isinstance(h, tuple) and len(h) == 2 for h in headers))
        self.assertIn("organizations", json.loads(body)["data"]["account"])

    def test_error_statuses_are_returned_with_body(self):
        status, _, body = self.post(headers={})
        self.assertEqual(status, 401)
        self.assertEqual(json.loads(body)["errors"][0]["extensions"]["code"], "UNAUTHENTICATED")
        self.fb.script("account", {"http": 500, "body": {"errors": [{"message": "boom"}]}})
        status, _, body = self.post()
        self.assertEqual((status, json.loads(body)["errors"][0]["message"]), (500, "boom"))

    def test_redirect_is_not_followed(self):
        self.fb.script("account", {"http": 302, "body": {}, "headers": [("Location", "http://127.0.0.1:1/elsewhere")]})
        status, headers, _ = self.post()
        self.assertEqual(status, 302)
        self.assertIn("location", [k.lower() for k, _ in headers])
        self.assertEqual(len(self.fb.requests), 1)

    def test_environment_proxy_is_ignored(self):
        with mock.patch.dict(os.environ, {"HTTP_PROXY": "http://127.0.0.1:1", "http_proxy": "http://127.0.0.1:1", "NO_PROXY": "", "no_proxy": ""}):
            self.assertEqual(self.post()[0], 200)

    def test_timeout_and_refused_are_oserror(self):
        self.fb.script("account", {"hang": 2, "body": {"data": {}}})
        t0 = time.monotonic()
        with self.assertRaises(OSError):
            self.post(timeout=0.3)
        self.assertLess(time.monotonic() - t0, 1.5)
        with self.assertRaises(OSError):
            self.post(url=closed_url())

    def test_truncated_and_garbage_responses_are_oserror(self):
        for payload in (b"HTTP/1.1 200 OK\r\nContent-Length: 100\r\n\r\nabc", b"garbage\r\n\r\n", b""):
            with self.subTest(payload=payload[:20]):
                with self.assertRaises(OSError):
                    self.post(url=raw_server(payload))

    def test_call_turns_those_into_transport_kind(self):
        r = buffer.call("q", {}, endpoint=raw_server(b"garbage\r\n\r\n"), key=KEY, transport=buffer.urllib_transport, timeout=2)
        self.assertEqual(r.kind, "transport")


# ---------------------------------------------------------------------------
# create_post（B7・B1）
# ---------------------------------------------------------------------------


class CreatePost(FbCase):
    def script_body(self, mutate=None, http=200):
        body = create_ok_body()
        if mutate:
            mutate(body["data"]["createPost"]["post"])
        self.fb.script("createPost", {"http": http, "body": body})

    def test_default_state_ok_and_input_is_exactly_the_real_input(self):
        r = self.create()
        self.assertEqual((r["result"], r["kind"]), ("ok", "ok"))
        self.assertEqual(set(r), {"result", "post", "message", "kind"})
        req = self.fb.calls("createPost")
        self.assertEqual(len(req), 1)
        self.assertEqual(req[0]["variables"], {"i": CI})
        self.assertNotIn("isAiGenerated", json.dumps(req[0]))
        self.assertEqual(req[0]["auth"], f"Bearer {KEY}")
        self.assertEqual(r["post"]["status"], "scheduled")
        self.assertEqual(r["post"]["thread"], [TEXT, REPLY])
        self.assertIn(r["post"]["id"], self.fb.posts)

    def test_due_at_is_sent_in_utc_with_millis(self):
        self.create(due_at=datetime(2026, 12, 2, 11, 12, tzinfo=JST))
        self.assertEqual(self.fb.calls("createPost")[0]["variables"]["i"]["dueAt"], "2026-12-02T02:12:00.000Z")

    def test_naive_due_at_is_refused_before_sending(self):
        with self.assertRaises(ValueError):
            self.create(due_at=datetime(2026, 12, 2, 2, 12))
        self.assertEqual(self.fb.requests, [])

    def test_real_create_ok_fixture(self):
        self.fb.script("createPost", resp("create-ok.json"))
        r = self.create()
        self.assertEqual(r["result"], "ok")
        self.assertEqual(r["post"], {"id": CREATE_ID, "status": "scheduled", "dueAt": "2026-12-02T02:12:00.000Z", "sentAt": None,
                                     "externalLink": None, "text": TEXT, "error": None, "thread": [TEXT, REPLY]})

    def test_equivalent_forms_are_ok(self):
        def crlf(p):
            p["text"] = p["text"].replace("\n", "\r\n") + "\n"
            p["metadata"]["thread"][0]["text"] = " " + p["metadata"]["thread"][0]["text"].replace("\n", "\r") + " "

        for name, mutate in [("jst", lambda p: p.update(dueAt="2026-12-02T11:12:00+09:00")), ("z without millis", lambda p: p.update(dueAt="2026-12-02T02:12:00Z")),
                             ("crlf and spaces", crlf)]:
            with self.subTest(name=name):
                self.script_body(mutate)
                self.assertEqual(self.create()["result"], "ok")

    def test_any_difference_is_unknown_with_post(self):
        def drop_reply(p):
            p["metadata"]["thread"] = p["metadata"]["thread"][:1]

        def swap_reply(p):
            p["metadata"]["thread"][1]["text"] = "別の返信"

        def extra_thread(p):
            p["metadata"]["thread"].append({"text": "3 件目"})

        cases = {
            "due differs": lambda p: p.update(dueAt="2026-12-02T02:13:00.000Z"),
            "due unparsable": lambda p: p.update(dueAt="garbage"),
            "due null": lambda p: p.update(dueAt=None),
            "status draft": lambda p: p.update(status="draft"),
            "status sent": lambda p: p.update(status="sent"),
            "text differs": lambda p: p.update(text=p["text"] + "x"),
            "text null": lambda p: p.update(text=None),
            "reply differs": swap_reply,
            "reply dropped": drop_reply,
            "thread extra": extra_thread,
            "metadata null": lambda p: p.update(metadata=None),
            "first thread text differs": lambda p: p["metadata"]["thread"][0].update(text="x"),
        }
        for name, mutate in cases.items():
            with self.subTest(name=name):
                self.script_body(mutate)
                r = self.create()
                self.assertEqual(r["result"], "unknown")
                self.assertEqual(r["post"]["id"], CREATE_ID)
                self.assertTrue(r["message"])

    def test_success_without_post_id_is_unknown_without_post(self):
        for name, post in [("null", None), ("no id", {"status": "scheduled"}), ("empty id", {"id": "", "status": "scheduled"}), ("list", [])]:
            with self.subTest(name=name):
                self.fb.script("createPost", {"body": {"data": {"createPost": {"__typename": "PostActionSuccess", "post": post}}}})
                r = self.create()
                self.assertEqual((r["result"], r["post"]), ("unknown", None))

    def test_typed_rejections(self):
        for typ in ("InvalidInputError", "LimitReachedError", "UnauthorizedError", "NotFoundError"):
            with self.subTest(typ=typ):
                self.fb.script("createPost", {"body": {"data": {"createPost": {"__typename": typ, "message": f"msg-{typ}"}}}})
                r = self.create()
                self.assertEqual((r["result"], r["post"], r["message"]), ("rejected", None, f"msg-{typ}"))

    def test_extension_code_rejections(self):
        for code in ("UNAUTHORIZED", "FORBIDDEN", "NOT_FOUND", "UNAUTHENTICATED"):
            with self.subTest(code=code):
                self.fb.script("createPost", {"body": err_body(code, f"msg-{code}")})
                r = self.create()
                self.assertEqual((r["result"], r["post"], r["message"]), ("rejected", None, f"msg-{code}"))

    def test_http_401_and_403_are_rejected(self):
        self.fb.script("createPost", resp("account-invalid-key.json"))
        r = self.create()
        self.assertEqual((r["result"], r["message"], r["kind"]), ("rejected", "Access token is not valid", "unauthorized"))
        self.fb.script("createPost", {"http": 403, "body": {}})
        r = self.create()
        self.assertEqual((r["result"], r["message"]), ("rejected", "unauthorized"))

    def test_rate_limit_is_retry(self):
        for name, http, body in [("429", 429, {"errors": [{"message": "slow down"}]}), ("429 UNAUTHORIZED", 429, err_body("UNAUTHORIZED")),
                                 ("code", 200, err_body("RATE_LIMIT_EXCEEDED")), ("429 empty", 429, {})]:
            with self.subTest(name=name):
                self.fb.script("createPost", {"http": http, "body": body})
                r = self.create()
                self.assertEqual((r["result"], r["post"], r["kind"]), ("retry", None, "rate_limited"))

    def test_everything_else_is_unknown_without_post(self):
        typed = lambda typ: {"data": {"createPost": {"__typename": typ, "message": "x"}}}
        cases = [("UnexpectedError", 200, typed("UnexpectedError")), ("RestProxyError", 200, typed("RestProxyError")),
                 ("new type", 200, typed("SomethingNew")), ("400", 400, {"errors": [{"message": "bad"}]}), ("500", 500, {"errors": [{"message": "boom"}]}),
                 ("502 empty", 502, {}), ("graphql_error", 200, err_body("BAD_USER_INPUT")), ("createPost null", 200, {"data": {"createPost": None}}),
                 ("data null", 200, {"data": None}),
                 ("data list", 200, {"data": []})]
        for name, http, body in cases:
            with self.subTest(name=name):
                self.fb.script("createPost", {"http": http, "body": body})
                r = self.create()
                self.assertEqual((r["result"], r["post"]), ("unknown", None))

    def test_malformed_bodies_are_unknown(self):
        for raw in (b"<html>oops</html>", b"", b"[]", b'"x"'):
            with self.subTest(raw=raw):
                r = buffer.create_post(stub_bc(stub(raw=raw)), channel_id=CH, text=TEXT, reply=REPLY, due_at=DUE)
                self.assertEqual((r["result"], r["post"]), ("unknown", None))
        r = buffer.create_post(stub_bc(stub(502, raw=b"<html>bad gateway</html>")), channel_id=CH, text=TEXT, reply=REPLY, due_at=DUE)
        self.assertEqual((r["result"], r["post"], r["kind"]), ("unknown", None, "http_error"))

    def test_timeout_is_unknown(self):
        self.fb.script("createPost", {"hang": 2, "body": create_ok_body()})
        r = self.create(bc=self.bc(timeout=0.3))
        self.assertEqual((r["result"], r["post"], r["kind"]), ("unknown", None, "transport"))

    def test_connection_failure_is_unknown(self):
        r = self.create(bc=self.bc(endpoint=closed_url()))
        self.assertEqual((r["result"], r["post"], r["kind"]), ("unknown", None, "transport"))

    def test_a_returned_post_id_is_never_retried_or_rejected(self):
        for http in (429, 401, 403):
            with self.subTest(http=http):
                self.script_body(http=http)
                r = self.create()
                self.assertEqual(r["result"], "unknown")
                self.assertEqual(r["post"]["id"], CREATE_ID)


# ---------------------------------------------------------------------------
# get_post・delete_post
# ---------------------------------------------------------------------------


class GetPost(FbCase):
    def test_fixtures_are_read_as_is(self):
        for name, status in [("post-scheduled.json", "scheduled"), ("post-sent.json", "sent")]:
            with self.subTest(name=name):
                self.fb.script("post", resp(name))
                r = buffer.get_post(self.bc(), CREATE_ID)
                self.assertEqual((r["result"], r["kind"], r["post"]["id"], r["post"]["status"]), ("ok", "ok", CREATE_ID, status))
                self.assertEqual(r["post"]["thread"], [TEXT, REPLY])
                self.assertEqual(self.fb.calls("post")[-1]["variables"], {"i": CREATE_ID})
                if status == "sent":
                    self.assertEqual(r["post"]["externalLink"], "https://twitter.com/fsm_shimizu/status/2127948870466347045")
                    self.assertEqual(r["post"]["sentAt"], "2026-12-02T02:12:01.163Z")
                    self.assertIsNone(r["post"]["error"])

    def test_error_message_is_extracted(self):
        self.fb.script("post", {"body": {"data": {"post": {"id": "p", "status": "error", "dueAt": "2026-12-02T02:12:00.000Z", "text": "t",
                                                          "error": {"message": "X が断った"}, "metadata": {"thread": [{"text": "t"}]}}}}})
        post = buffer.get_post(self.bc(), "p")["post"]
        self.assertEqual((post["error"], post["thread"], post["sentAt"], post["externalLink"]), ("X が断った", ["t"], None, None))

    def test_not_found_fixture(self):
        self.fb.script("post", resp("post-not-found.json"))
        r = buffer.get_post(self.bc(), "6b0f7d14667b9591ecff0000")
        self.assertEqual((r["result"], r["post"], r["kind"]), ("not_found", None, "not_found"))

    def test_deleted_post_is_not_found(self):
        pid = self.fb.add_post(text="t")
        self.assertEqual(buffer.get_post(self.bc(), pid)["result"], "ok")
        self.assertEqual(buffer.delete_post(self.bc(), pid)["result"], "ok")
        r = buffer.get_post(self.bc(), pid)
        self.assertEqual((r["result"], r["kind"]), ("not_found", "not_found"))

    def test_everything_else_is_unreadable(self):
        cases = [("429", {"http": 429, "body": {}}, "rate_limited"), ("code", {"body": err_body("RATE_LIMIT_EXCEEDED")}, "rate_limited"),
                 ("401", resp("account-invalid-key.json"), "unauthorized"), ("500", {"http": 500, "body": {}}, "http_error"),
                 ("bad shape", resp("post-bad-shape.json"), "graphql_error"), ("post null", {"body": {"data": {"post": None}}}, None),
                 ("no data", {"body": {}}, None), ("post list", {"body": {"data": {"post": []}}}, None)]
        for name, script, kind in cases:
            with self.subTest(name=name):
                self.fb.script("post", script)
                r = buffer.get_post(self.bc(), "p")
                self.assertEqual((r["result"], r["post"]), ("unreadable", None))
                if kind:
                    self.assertEqual(r["kind"], kind)
                else:
                    self.assertNotEqual(r["kind"], "not_found")

    def test_connection_failure_and_malformed_are_unreadable(self):
        r = buffer.get_post(self.bc(endpoint=closed_url()), "p")
        self.assertEqual((r["result"], r["kind"]), ("unreadable", "transport"))
        r = buffer.get_post(stub_bc(stub(raw=b"<html>")), "p")
        self.assertEqual((r["result"], r["kind"]), ("unreadable", "malformed"))
        self.fb.script("post", {"hang": 2, "body": {}})
        self.assertEqual(buffer.get_post(self.bc(timeout=0.3), "p")["kind"], "transport")


class DeletePost(FbCase):
    def test_success(self):
        pid = self.fb.add_post(text="t")
        r = buffer.delete_post(self.bc(), pid)
        self.assertEqual((r["result"], r["kind"]), ("ok", "ok"))
        self.assertEqual(set(r), {"result", "message", "kind"})
        self.assertNotIn(pid, self.fb.posts)
        self.assertEqual(len(self.fb.calls("deletePost")), 1)
        self.assertIn(pid, json.dumps(self.fb.calls("deletePost")[0]["variables"]))

    def test_scripted_success_fixture_shape(self):
        self.fb.script("deletePost", {"body": {"data": {"deletePost": {"__typename": "DeletePostSuccess"}}}})
        self.assertEqual(buffer.delete_post(self.bc(), "p")["result"], "ok")

    def test_void_mutation_error_is_unknown(self):
        sent = self.fb.add_post(status="sent")
        r = buffer.delete_post(self.bc(), sent)
        self.assertEqual((r["result"], r["kind"]), ("unknown", "ok"))
        self.assertTrue(r["message"])
        self.assertIn(sent, self.fb.posts)
        self.assertEqual(buffer.delete_post(self.bc(), "missing")["result"], "unknown")
        self.fb.script("deletePost", {"body": {"data": {"deletePost": {"__typename": "VoidMutationError", "message": "断られた"}}}})
        r = buffer.delete_post(self.bc(), "p")
        self.assertEqual((r["result"], r["message"]), ("unknown", "断られた"))

    def test_other_failures_are_unknown(self):
        cases = [("429", {"http": 429, "body": {}}), ("401", resp("account-invalid-key.json")), ("500", {"http": 500, "body": {}}),
                 ("not found", {"body": err_body("NOT_FOUND")}), ("null", {"body": {"data": {"deletePost": None}}}), ("no data", {"body": {}}),
                 ("new type", {"body": {"data": {"deletePost": {"__typename": "Other"}}}})]
        for name, script in cases:
            with self.subTest(name=name):
                self.fb.script("deletePost", script)
                self.assertEqual(buffer.delete_post(self.bc(), "p")["result"], "unknown")
        r = buffer.delete_post(self.bc(endpoint=closed_url()), "p")
        self.assertEqual((r["result"], r["kind"]), ("unknown", "transport"))
        r = buffer.delete_post(stub_bc(stub(raw=b"<html>")), "p")
        self.assertEqual((r["result"], r["kind"]), ("unknown", "malformed"))


# ---------------------------------------------------------------------------
# list_posts
# ---------------------------------------------------------------------------

START = datetime(2026, 12, 5, 0, 0, tzinfo=UTC)
END = datetime(2026, 12, 6, 0, 0, tzinfo=UTC)
POST_KEYS = {"id", "status", "dueAt", "sentAt", "externalLink", "text", "error", "thread"}


class ListPosts(FbCase):
    def lp(self, bc=None, start=START, end=END):
        return buffer.list_posts(bc or self.bc(), organization_id=self.fb.organization_id, channel_id=self.fb.channel_id, start=start, end=end)

    def test_reads_two_pages_to_the_end(self):
        self.fb.page_size = 2
        ids = [self.fb.add_post(dueAt=f"2026-12-05T0{h}:00:00.000Z", text=f"t{h}", thread=[f"t{h}", "r"]) for h in (5, 1, 3, 2, 4)]
        self.fb.add_post(dueAt="2026-12-05T02:30:00.000Z", channelId="other")
        r = self.lp()
        self.assertEqual((r["result"], r["kind"]), ("ok", "ok"))
        self.assertEqual([p["text"] for p in r["posts"]], ["t1", "t2", "t3", "t4", "t5"])
        self.assertEqual(sorted(p["id"] for p in r["posts"]), sorted(ids))
        self.assertEqual(set(r["posts"][0]), POST_KEYS)
        self.assertEqual(r["posts"][0]["thread"], ["t1", "r"])
        calls = self.fb.calls("posts")
        self.assertEqual(len(calls), 3)
        self.assertEqual([c["variables"]["a"] for c in calls], [None, "2", "4"])
        self.assertEqual(r["ratelimit"]["15m"], {"remaining": 1000, "reset_s": 900})

    def test_request_shape(self):
        self.lp(start=datetime(2026, 12, 5, 9, 0, tzinfo=JST), end=datetime(2026, 12, 6, 9, 0, tzinfo=JST))
        v = self.fb.calls("posts")[0]["variables"]
        self.assertEqual(v["i"], {"organizationId": "org1", "filter": {"channelIds": ["ch1"], "status": SIX,
                                                                      "dueAt": {"start": "2026-12-05T00:00:00.000Z", "end": "2026-12-06T00:00:00.000Z"}}})
        self.assertEqual((v["f"], v["a"]), (100, None))

    def test_range_is_half_open(self):
        self.fb.add_post(dueAt="2026-12-04T23:59:59.000Z", text="before")
        self.fb.add_post(dueAt="2026-12-05T00:00:00.000Z", text="at start")
        self.fb.add_post(dueAt="2026-12-05T12:00:00.000Z", text="inside")
        self.fb.add_post(dueAt="2026-12-06T00:00:00.000Z", text="at end")
        self.fb.add_post(dueAt="2026-12-06T00:00:01.000Z", text="after")
        r = self.lp()
        self.assertEqual([p["text"] for p in r["posts"]], ["at start", "inside"])
        # 偽の Buffer（Buffer と同じく両端を含む）が実際に end の投稿を返していることを、同じ要求を送り直して確かめる
        sent = self.fb.calls("posts")[0]
        probe = buffer.call(sent["query"], sent["variables"], endpoint=self.fb.url, key=KEY, transport=buffer.urllib_transport, timeout=5)
        self.assertIn("2026-12-06T00:00:00.000Z", [e["node"]["dueAt"] for e in probe.data["posts"]["edges"]])

    def test_naive_datetimes_are_refused(self):
        with self.assertRaises(ValueError):
            self.lp(start=datetime(2026, 12, 5))
        with self.assertRaises(ValueError):
            self.lp(end=datetime(2026, 12, 6))
        self.assertEqual(self.fb.requests, [])

    def test_failed_later_page_gives_no_posts(self):
        cases = [("429", {"http": 429, "body": {"errors": [{"message": "x"}]}, "headers": [("ratelimit", '"15m"; r=0; t=60')]}, "rate_limited", "rate_limited"),
                 ("code", {"body": err_body("RATE_LIMIT_EXCEEDED"), "headers": [("ratelimit", '"15m"; r=0; t=60')]}, "rate_limited", "rate_limited"),
                 ("401", {"http": 401, "body": err_body("UNAUTHENTICATED"), "headers": [("ratelimit", '"15m"; r=0; t=60')]}, "unauthorized", "unauthorized"),
                 ("500", {"http": 500, "body": {}, "headers": [("ratelimit", '"15m"; r=0; t=60')]}, "error", "http_error"),
                 ("graphql", {"body": err_body("BAD_USER_INPUT"), "headers": [("ratelimit", '"15m"; r=0; t=60')]}, "error", "graphql_error")]
        for name, bad, result, kind in cases:
            with self.subTest(name=name):
                fb = self.fb
                fb.requests.clear()
                fb.page_size = 2
                fb.posts.clear()
                for h in (1, 2, 3):
                    fb.add_post(dueAt=f"2026-12-05T0{h}:00:00.000Z")
                fb.script("posts", lambda fb, req: None, bad)
                r = self.lp()
                self.assertEqual((r["result"], r["kind"], r["posts"]), (result, kind, []))
                self.assertEqual(r["ratelimit"], {"15m": {"remaining": 0, "reset_s": 60}})
                self.assertEqual(len(fb.calls("posts")), 2)

    def test_failed_first_page_and_transport(self):
        self.fb.script("posts", {"http": 500, "body": {}})
        r = self.lp()
        self.assertEqual((r["result"], r["posts"]), ("error", []))
        self.assertEqual(len(self.fb.calls("posts")), 1)
        r = self.lp(bc=self.bc(endpoint=closed_url()))
        self.assertEqual((r["result"], r["kind"], r["posts"], r["ratelimit"]), ("error", "transport", [], {}))
        r = self.lp(bc=stub_bc(stub(raw=b"<html>")))
        self.assertEqual((r["result"], r["kind"]), ("error", "malformed"))

    def test_loop_guards(self):
        page = lambda cursor: {"body": {"data": {"posts": {"edges": [], "pageInfo": {"hasNextPage": True, "endCursor": cursor}}}}}
        self.fb.script("posts", page(None))
        r = self.lp()
        self.assertEqual((r["result"], r["posts"]), ("error", []))
        self.assertEqual(len(self.fb.calls("posts")), 1)
        self.fb.requests.clear()
        self.fb.script("posts", page("c1"), page("c1"), page("c2"))
        r = self.lp()
        self.assertEqual((r["result"], r["posts"]), ("error", []))
        self.assertEqual(len(self.fb.calls("posts")), 2)

    def test_unreadable_nodes_are_an_error_not_a_silent_drop(self):
        node = {"id": "x", "status": "scheduled", "dueAt": "garbage", "text": "t"}
        for name, edges in [("garbage dueAt", [{"node": node}]), ("no dueAt", [{"node": {"id": "x", "status": "scheduled", "text": "t"}}]),
                            ("node not dict", [{"node": "x"}]), ("edge not dict", ["x"])]:
            with self.subTest(name=name):
                self.fb.script("posts", {"body": {"data": {"posts": {"edges": edges, "pageInfo": {"hasNextPage": False}}}}})
                r = self.lp()
                self.assertEqual((r["result"], r["posts"]), ("error", []))

    def test_missing_posts_object_is_an_error(self):
        for body in ({"data": {"posts": None}}, {"data": None}, {}, {"data": {"posts": {"pageInfo": {"hasNextPage": False}}}}):
            with self.subTest(body=body):
                self.fb.script("posts", {"body": body})
                self.assertEqual(self.lp()["result"], "error")

    def test_fixtures(self):
        self.fb.script("posts", resp("posts-empty.json"))
        r = self.lp()
        self.assertEqual((r["result"], r["posts"]), ("ok", []))
        self.assertEqual(r["ratelimit"]["15m"], {"remaining": 146, "reset_s": 900})
        self.fb.script("posts", {"body": fx("posts-one.json")})
        r = self.lp(start=datetime(2026, 12, 2, tzinfo=UTC), end=datetime(2026, 12, 3, tzinfo=UTC))
        self.assertEqual(r["result"], "ok")
        self.assertEqual(r["posts"], [{"id": CREATE_ID, "status": "scheduled", "dueAt": "2026-12-02T02:12:00.000Z", "sentAt": None,
                                       "externalLink": None, "text": TEXT, "error": None, "thread": []}])

    def test_fixture_dueat_outside_range_is_filtered_by_the_client(self):
        self.fb.script("posts", {"body": fx("posts-one.json")})
        self.assertEqual(self.lp()["posts"], [])


# ---------------------------------------------------------------------------
# account_channels
# ---------------------------------------------------------------------------


class AccountChannels(FbCase):
    def test_default_state(self):
        r = buffer.account_channels(self.bc())
        self.assertEqual(r, {"result": "ok", "kind": "ok", "organizations": [
            {"id": "org1", "name": "My organization", "limits": {"scheduledPosts": 2000, "scheduledThreadsPerChannel": 2000},
             "channels": [{"id": "ch1", "service": "twitter"}]}]})
        self.assertEqual([r["op"] for r in self.fb.requests], ["account", "channels"])
        self.assertEqual(self.fb.calls("channels")[0]["variables"], {"i": {"organizationId": "org1"}})

    def test_real_fixtures(self):
        self.fb.script("account", resp("account.json"))
        self.fb.script("channels", resp("channels.json"))
        r = buffer.account_channels(self.bc())
        self.assertEqual(r["result"], "ok")
        self.assertEqual(r["organizations"], [{"id": "6b0f7240a60bac4d08df823d", "name": "My organization",
                                               "limits": {"scheduledPosts": 10, "scheduledThreadsPerChannel": 1},
                                               "channels": [{"id": "6b0f74ba8541f09ecb144e1e", "service": "twitter"}]}])
        self.assertEqual(self.fb.calls("channels")[0]["variables"], {"i": {"organizationId": "6b0f7240a60bac4d08df823d"}})

    def test_null_limits_and_several_organizations(self):
        nul = {"scheduledPosts": None, "scheduledThreadsPerChannel": None}
        self.fb.script("account", {"body": {"data": {"account": {"organizations": [
            {"id": "o1", "name": "A", "limits": nul}, {"id": "o2", "name": "B", "limits": {"scheduledPosts": 5, "scheduledThreadsPerChannel": None}}]}}}})
        self.fb.script("channels", {"body": {"data": {"channels": [{"id": "c1", "service": "twitter", "descriptor": "x"}]}}},
                       {"body": {"data": {"channels": [{"id": "c2", "service": "linkedin"}, {"id": "c3", "service": "twitter"}]}}})
        r = buffer.account_channels(self.bc())
        self.assertEqual(r["result"], "ok")
        self.assertEqual(r["organizations"], [{"id": "o1", "name": "A", "limits": nul, "channels": [{"id": "c1", "service": "twitter"}]},
                                              {"id": "o2", "name": "B", "limits": {"scheduledPosts": 5, "scheduledThreadsPerChannel": None},
                                               "channels": [{"id": "c2", "service": "linkedin"}, {"id": "c3", "service": "twitter"}]}])
        self.assertEqual([c["variables"]["i"]["organizationId"] for c in self.fb.calls("channels")], ["o1", "o2"])

    def test_default_state_with_null_limits(self):
        self.fb.limits = {"scheduledPosts": None, "scheduledThreadsPerChannel": None}
        self.assertEqual(buffer.account_channels(self.bc())["organizations"][0]["limits"], self.fb.limits)

    def test_unauthorized(self):
        self.fb.script("account", resp("account-invalid-key.json"))
        r = buffer.account_channels(self.bc())
        self.assertEqual((r["result"], r["kind"], r["organizations"]), ("unauthorized", "unauthorized", []))
        self.assertEqual(self.fb.calls("channels"), [])
        self.fb.script("channels", resp("account-invalid-key.json"))
        r = buffer.account_channels(self.bc())  # account は状態から返り、channels で 401
        self.assertEqual((r["result"], r["organizations"]), ("unauthorized", []))

    def test_other_failures_are_error(self):
        cases = [("429", "account", {"http": 429, "body": {}}, "rate_limited"), ("500", "account", {"http": 500, "body": {}}, "http_error"),
                 ("account null", "account", {"body": {"data": {"account": None}}}, None), ("no orgs key", "account", {"body": {"data": {"account": {}}}}, None),
                 ("limits null", "account", {"body": {"data": {"account": {"organizations": [{"id": "o", "name": "n", "limits": None}]}}}}, None),
                 ("limits key missing", "account", {"body": {"data": {"account": {"organizations": [{"id": "o", "name": "n", "limits": {"scheduledPosts": 1}}]}}}}, None),
                 ("channels 429", "channels", {"http": 429, "body": {}}, "rate_limited"), ("channels null", "channels", {"body": {"data": {"channels": None}}}, None),
                 ("channel not dict", "channels", {"body": {"data": {"channels": ["x"]}}}, None)]
        for name, op, script, kind in cases:
            with self.subTest(name=name):
                self.fb.script(op, script)
                r = buffer.account_channels(self.bc())
                self.assertEqual((r["result"], r["organizations"]), ("error", []))
                if kind:
                    self.assertEqual(r["kind"], kind)
        r = buffer.account_channels(self.bc(endpoint=closed_url()))
        self.assertEqual((r["result"], r["kind"]), ("error", "transport"))
        r = buffer.account_channels(stub_bc(stub(raw=b"<html>")))
        self.assertEqual((r["result"], r["kind"]), ("error", "malformed"))


# ---------------------------------------------------------------------------
# 偽の Buffer の要求の検査（CONTRACT 6.3）。クライアントを通して確かめる
# ---------------------------------------------------------------------------

MUTATION = "mutation($i: CreatePostInput!) { createPost(input: $i) { __typename } }"
POSTS_Q = "query($i: PostsInput!, $f: Int, $a: String) { posts(input: $i, first: $f, after: $a) { edges { node { id } } pageInfo { hasNextPage endCursor } } }"


class FakeChecks(FbCase):
    def raw(self, query, variables, key=KEY):
        return buffer.call(query, variables, endpoint=self.fb.url, key=key, transport=buffer.urllib_transport, timeout=5)

    def test_no_or_wrong_authorization_is_401(self):
        body = json.dumps({"query": "{ account { id } }", "variables": {}}).encode()
        for headers in ({}, {"Authorization": "Basic abc"}, {"Authorization": "Bearer "}, {"Authorization": "bearer x"}):
            with self.subTest(headers=headers):
                status, _, data = buffer.urllib_transport(self.fb.url, body, headers, 5)
                self.assertEqual(status, 401)
                self.assertEqual(json.loads(data)["errors"][0]["extensions"]["code"], "UNAUTHENTICATED")
        self.assertEqual([r["auth"] for r in self.fb.requests], [None, "Basic abc", "Bearer ", "bearer x"])
        self.assertEqual(self.raw("{ account { id } }", {}).kind, "ok")

    def test_authorization_check_comes_before_script_and_keeps_it(self):
        self.fb.script("account", {"body": {"data": {"scripted": True}}})
        status, _, _ = buffer.urllib_transport(self.fb.url, json.dumps({"query": "{ account { id } }"}).encode(), {}, 5)
        self.assertEqual(status, 401)
        self.assertEqual(self.raw("{ account { id } }", {}).data, {"scripted": True})

    def test_create_input_positive_control(self):
        r = self.raw(MUTATION, {"i": CI})
        self.assertEqual((r.http, r.kind), (200, "ok"))
        self.assertEqual(len(self.fb.posts), 1)

    def test_create_input_changes_are_400(self):
        def mod(f):
            i = copy.deepcopy(CI)
            f(i)
            return i

        cases = {
            "mode": lambda i: i.update(mode="shareNow"), "schedulingType": lambda i: i.update(schedulingType="notification"),
            "assets": lambda i: i.update(assets=[{"url": "x"}]), "needsApproval": lambda i: i.update(needsApproval=True),
            "needsApproval as 0": lambda i: i.update(needsApproval=0), "thread 0 assets": lambda i: i["metadata"]["twitter"]["thread"][0].update(assets=[1]),
            "thread 1 assets": lambda i: i["metadata"]["twitter"]["thread"][1].update(assets=[1]), "missing key": lambda i: i.pop("needsApproval"),
            "extra key": lambda i: i.update(isAiGenerated=True), "thread[0] text differs": lambda i: i["metadata"]["twitter"]["thread"][0].update(text="x"),
            "thread of 1": lambda i: i["metadata"]["twitter"].update(thread=i["metadata"]["twitter"]["thread"][:1]),
            "thread of 3": lambda i: i["metadata"]["twitter"]["thread"].append({"text": "z", "assets": []}),
            "dueAt without millis": lambda i: i.update(dueAt="2026-12-02T02:12:00Z"), "dueAt offset": lambda i: i.update(dueAt="2026-12-02T11:12:00.000+09:00"),
            "extra metadata key": lambda i: i["metadata"].update(linkedin={}), "thread item extra key": lambda i: i["metadata"]["twitter"]["thread"][1].update(x=1),
            "no metadata": lambda i: i.pop("metadata"), "channelId empty": lambda i: i.update(channelId=""),
        }
        for name, f in cases.items():
            with self.subTest(name=name):
                r = self.raw(MUTATION, {"i": mod(f)})
                self.assertEqual((r.http, r.kind), (400, "http_error"))
        self.assertEqual(self.fb.posts, {})
        self.assertEqual(self.raw(MUTATION, {}).http, 400)
        self.assertEqual(self.raw(MUTATION, {"i": "x"}).http, 400)

    def test_posts_input_checks(self):
        good = {"i": {"organizationId": "org1", "filter": {"channelIds": ["ch1"], "status": SIX, "dueAt": {"start": "2026-12-05T00:00:00.000Z", "end": "2026-12-06T00:00:00.000Z"}}}, "f": 100, "a": None}
        self.assertEqual(self.raw(POSTS_Q, good).http, 200)

        def mod(f):
            v = copy.deepcopy(good)
            f(v)
            return v

        cases = {"no organizationId": lambda v: v["i"].pop("organizationId"), "empty organizationId": lambda v: v["i"].update(organizationId=""),
                 "five states": lambda v: v["i"]["filter"].update(status=SIX[:-1]), "no status": lambda v: v["i"]["filter"].pop("status"),
                 "other state": lambda v: v["i"]["filter"].update(status=SIX[:-1] + ["failed"]), "no filter": lambda v: v["i"].pop("filter"),
                 "no i": lambda v: v.pop("i")}
        for name, f in cases.items():
            with self.subTest(name=name):
                self.assertEqual(self.raw(POSTS_Q, mod(f)).http, 400)

    def test_gate_holds_the_response_until_set(self):
        pid = self.fb.add_post(text="t")
        gate = self.fb.gate("post")
        out = []
        t = threading.Thread(target=lambda: out.append(buffer.get_post(self.bc(timeout=10), pid)))
        t.start()
        deadline = time.monotonic() + 3
        while not self.fb.calls("post") and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertEqual(len(self.fb.calls("post")), 1)  # 要求は届いている
        time.sleep(0.3)
        self.assertTrue(t.is_alive())
        self.assertEqual(out, [])
        # 別の op は止まらない
        self.assertEqual(self.raw("{ account { id } }", {}).kind, "ok")
        gate.set()
        t.join(5)
        self.assertFalse(t.is_alive())
        self.assertEqual(out[0]["result"], "ok")
        self.assertEqual(buffer.get_post(self.bc(), pid)["result"], "ok")  # set の後は止まらない

    def test_script_order_callable_and_fall_back_to_state(self):
        pid = self.fb.add_post(text="state")
        seen = []

        def late(fb, req):
            seen.append(req["op"])
            fb.add_post(id="late", text="added in callback")
            return None

        self.fb.script("post", {"body": {"data": {"post": {"id": "s1", "status": "scheduled", "dueAt": "2026-12-05T00:00:00.000Z", "text": "scripted"}}}},
                       late)
        self.assertEqual(buffer.get_post(self.bc(), "zzz")["post"]["text"], "scripted")
        self.assertEqual(buffer.get_post(self.bc(), "late")["post"]["text"], "added in callback")
        self.assertEqual(seen, ["post"])
        self.assertEqual(buffer.get_post(self.bc(), pid)["post"]["text"], "state")  # 台本が尽きたら状態から

    def test_headers_and_defaults(self):
        status, headers, _ = buffer.urllib_transport(self.fb.url, json.dumps({"query": "{ account { id } }"}).encode(), {"Authorization": "Bearer x"}, 5)
        rl = buffer.parse_ratelimit([v for k, v in headers if k.lower() == "ratelimit"])
        self.assertEqual(sorted(rl), ["15m", "24h", "30d"])
        self.assertTrue(all(w["remaining"] >= 1000 for w in rl.values()))
        self.fb.script("account", {"body": {"data": {}}, "headers": []})
        _, headers, _ = buffer.urllib_transport(self.fb.url, json.dumps({"query": "{ account { id } }"}).encode(), {"Authorization": "Bearer x"}, 5)
        self.assertEqual([k for k, _ in headers if k.lower() == "ratelimit"], [])

    def test_requests_are_recorded_and_ops_are_told_apart(self):
        self.fb.add_post(text="t")
        self.fb.script("dailyPostingLimits", {"body": {"data": {"dailyPostingLimits": []}}})
        queries = {
            "account": "{ account { id organizations { id name channelCount limits { scheduledPosts scheduledThreadsPerChannel channels } } } }",
            "channels": "query($i: ChannelsInput!) { channels(input: $i) { id service } }",
            "dailyPostingLimits": "query($i: DailyPostingLimitsInput!) { dailyPostingLimits(input: $i) { channelId } }",
            "post": "query($i: PostId!) { post(input: {id: $i}) { id status } }",
            "posts": POSTS_Q, "createPost": MUTATION,
            "deletePost": "mutation($i: DeletePostInput!) { deletePost(input: $i) { __typename } }",
        }
        variables = {"account": {}, "posts": {"i": {"organizationId": "org1", "filter": {"status": SIX}}}, "createPost": {"i": CI}}
        for op, q in queries.items():
            self.raw(q, variables.get(op, {"i": "post1"}))
        self.assertEqual([r["op"] for r in self.fb.requests], list(queries))
        self.assertEqual(len(self.fb.calls("posts")), 1)
        self.assertEqual(self.fb.requests[0]["query"], queries["account"])
        self.assertEqual(self.fb.requests[0]["variables"], {})
        self.assertEqual(self.fb.requests[0]["auth"], f"Bearer {KEY}")
        self.assertEqual(self.raw("{ somethingElse { id } }", {}).http, 400)

    def test_add_post_defaults_and_attributes(self):
        pid = self.fb.add_post()
        p = self.fb.posts[pid]
        self.assertEqual((p["status"], p["channelId"], p["sentAt"], p["externalLink"], p["error"]), ("scheduled", "ch1", None, None, None))
        self.assertEqual((self.fb.organization_id, self.fb.channel_id, self.fb.page_size), ("org1", "ch1", 100))
        self.assertTrue(self.fb.url.startswith("http://127.0.0.1:") and self.fb.url.endswith("/"))
        self.assertNotEqual(self.fb.add_post(), pid)
        self.assertEqual(buffer.get_post(self.bc(), pid)["result"], "ok")

    def test_delete_default_rules(self):
        ids = {s: self.fb.add_post(status=s) for s in ("scheduled", "draft", "needs_approval", "error", "sending", "sent")}
        for s, pid in ids.items():
            r = buffer.delete_post(self.bc(), pid)
            self.assertEqual(r["result"], "ok" if s in ("scheduled", "draft", "needs_approval", "error") else "unknown", s)


if __name__ == "__main__":
    unittest.main()
