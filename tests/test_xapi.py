"""xapi（SPEC_analytics 2.1）の鍵の読み書き・更新・読み取りの試験。送り手は偽物で、外へは出ない。"""
import json
import os
import stat
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from x_curator import xapi

NOW = datetime(2026, 12, 3, 5, 0, tzinfo=timezone.utc)
SECRET = "SEKRET-client-xyz"


def tok(**kw):
    t = {"access_token": "AT-old", "refresh_token": "RT-old",
         "expires_at": (NOW + timedelta(hours=1)).isoformat(), "user_id": "1614776054866120705", "username": "fsm_shimizu"}
    t.update(kw)
    return t


class Fake:
    def __init__(self, *replies):
        self.replies = list(replies)
        self.calls = []

    def __call__(self, method, url, body, headers, timeout):
        self.calls.append((method, url, body, headers))
        status, obj = self.replies.pop(0)
        return status, (json.dumps(obj).encode() if obj is not None else b"")


class TokenFileTest(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.TemporaryDirectory()
        self.p = Path(self.d.name) / "x-oauth.json"

    def tearDown(self):
        self.d.cleanup()

    def test_write_then_read_is_600(self):
        xapi.write_token(tok(), self.p)
        self.assertEqual(stat.S_IMODE(os.stat(self.p).st_mode), 0o600)
        self.assertEqual(xapi.read_token(self.p)["refresh_token"], "RT-old")

    def test_mode_not_600_is_refused(self):
        xapi.write_token(tok(), self.p)
        os.chmod(self.p, 0o644)
        with self.assertRaises(xapi.TokenFileError) as c:
            xapi.read_token(self.p)
        self.assertEqual(c.exception.reason, "mode")

    def test_missing_and_format(self):
        with self.assertRaises(xapi.TokenFileError) as c:
            xapi.read_token(self.p)
        self.assertEqual(c.exception.reason, "missing")
        self.p.write_text("{}")
        os.chmod(self.p, 0o600)
        with self.assertRaises(xapi.TokenFileError) as c:
            xapi.read_token(self.p)
        self.assertEqual(c.exception.reason, "format")


class EnsureAccessTest(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.TemporaryDirectory()
        self.p = Path(self.d.name) / "x-oauth.json"

    def tearDown(self):
        self.d.cleanup()

    def test_fresh_token_is_used_as_is(self):
        xapi.write_token(tok(), self.p)
        f = Fake()
        self.assertEqual(xapi.ensure_access(path=self.p, transport=f, now=NOW, client=lambda: ("CID", SECRET))["access_token"], "AT-old")
        self.assertEqual(f.calls, [])

    def test_near_expiry_refreshes_and_writes_before_return(self):
        xapi.write_token(tok(expires_at=(NOW + timedelta(minutes=4)).isoformat()), self.p)
        f = Fake((200, {"access_token": "AT-new", "refresh_token": "RT-new", "expires_in": 7200}))
        t = xapi.ensure_access(path=self.p, transport=f, now=NOW, client=lambda: ("CID", SECRET))
        self.assertEqual(t["access_token"], "AT-new")
        on_disk = xapi.read_token(self.p)
        self.assertEqual(on_disk["refresh_token"], "RT-new")
        self.assertEqual(stat.S_IMODE(os.stat(self.p).st_mode), 0o600)
        method, url, body, headers = f.calls[0]
        self.assertTrue(url.endswith("/2/oauth2/token"))
        self.assertIn(b"grant_type=refresh_token", body)
        self.assertTrue(headers["Authorization"].startswith("Basic "))

    def test_refresh_401_is_auth_expired_and_file_untouched(self):
        xapi.write_token(tok(expires_at=(NOW - timedelta(minutes=1)).isoformat()), self.p)
        f = Fake((401, {"error": "invalid_request"}))
        with self.assertRaises(xapi.AuthExpired) as c:
            xapi.ensure_access(path=self.p, transport=f, now=NOW, client=lambda: ("CID", SECRET))
        self.assertNotIn(SECRET, str(c.exception))
        self.assertEqual(xapi.read_token(self.p)["refresh_token"], "RT-old")


class OpClientTest(unittest.TestCase):
    def test_reads_two_fields_from_agent_vault(self):
        seen = []
        out = xapi.op_client(lambda a: (seen.append(a), {"username": "CID\n", "credential": SECRET + "\n"}[a[-1]])[1])
        self.assertEqual(out, ("CID", SECRET))
        self.assertEqual([a[-1] for a in seen], ["username", "credential"])

    def test_empty_value_is_refused_without_value_in_message(self):
        with self.assertRaises(xapi.ClientError) as c:
            xapi.op_client(lambda a: "")
        self.assertNotIn(SECRET, str(c.exception))


class UserTweetsTest(unittest.TestCase):
    def test_reads_window_with_fields(self):
        f = Fake((200, {"data": [{"id": "1", "public_metrics": {"impression_count": 3}}]}))
        out = xapi.user_tweets(tok(), NOW - timedelta(minutes=2), NOW + timedelta(minutes=10), transport=f)
        self.assertEqual(out[0]["id"], "1")
        url = f.calls[0][1]
        self.assertIn("/2/users/1614776054866120705/tweets?", url)
        self.assertIn("start_time=2026-12-03T04%3A58%3A00Z", url)
        self.assertIn("non_public_metrics", url)
        self.assertEqual(f.calls[0][3]["Authorization"], "Bearer AT-old")

    def test_empty_result_is_empty_list(self):
        self.assertEqual(xapi.user_tweets(tok(), NOW, NOW, transport=Fake((200, {"meta": {"result_count": 0}}))), [])

    def test_errors(self):
        with self.assertRaises(xapi.XApiError) as c:
            xapi.user_tweets(tok(), NOW, NOW, transport=Fake((429, None)))
        self.assertEqual(c.exception.kind, "ratelimit")
        with self.assertRaises(xapi.XApiError) as c:
            xapi.user_tweets(tok(), NOW, NOW, transport=Fake((403, {"title": "Client Forbidden"})))
        self.assertEqual((c.exception.kind, c.exception.status, c.exception.title), ("unauthorized", 403, "Client Forbidden"))
        with self.assertRaises(xapi.XApiError) as c:
            xapi.user_tweets(tok(), NOW, NOW, transport=Fake((200, {"data": "x"})))
        self.assertEqual(c.exception.kind, "shape")

        def boom(*a):
            raise OSError("down")
        with self.assertRaises(xapi.XApiError) as c:
            xapi.user_tweets(tok(), NOW, NOW, transport=boom)
        self.assertEqual(c.exception.kind, "transport")

    def test_only_api_or_local(self):
        with self.assertRaises(ValueError):
            xapi.user_tweets(tok(), NOW, NOW, base="https://evil.example", transport=Fake())
        xapi.user_tweets(tok(), NOW, NOW, base="http://127.0.0.1:9", transport=Fake((200, {"data": []})))


class MeAndExchangeTest(unittest.TestCase):
    def test_exchange_and_me(self):
        f = Fake((200, {"access_token": "A", "refresh_token": "R", "expires_in": 7200}),
                 (200, {"data": {"id": "9", "username": "fsm_shimizu"}}))
        t = xapi.exchange_code("CODE", "VER", "CID", SECRET, transport=f, now=NOW)
        self.assertEqual(t["refresh_token"], "R")
        self.assertIn(b"code_verifier=VER", f.calls[0][2])
        self.assertEqual(xapi.me("A", transport=f)["username"], "fsm_shimizu")


if __name__ == "__main__":
    unittest.main()
