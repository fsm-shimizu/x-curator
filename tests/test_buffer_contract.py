"""消費側から見た buffer.py の契約の試験（PLAN_stage3 Task 2 の受け入れ。J1）。

主レーンが docs/CONTRACT.md 6 節だけから、レーンの実装を見る前に書いた。受け入れのときに tests/ へ写して流す。
"""
import unittest
from datetime import datetime, timezone

from x_curator import buffer
from fakebuffer import FakeBuffer

KEY = "TEST-KEY-MARK-7f3a"


def utc(s):
    return datetime.fromisoformat(s).replace(tzinfo=timezone.utc)


class TestContract(unittest.TestCase):
    def setUp(self):
        self.fb = FakeBuffer().__enter__()
        self.bc = lambda q, v: buffer.call(q, v, endpoint=self.fb.url, key=KEY, transport=buffer.urllib_transport, timeout=5)

    def tearDown(self):
        self.fb.__exit__(None, None, None)

    def test_get_post_not_found_after_delete(self):
        pid = self.fb.add_post(text="本文", dueAt="2026-12-10T00:00:00.000Z", status="scheduled")
        self.assertEqual(buffer.get_post(self.bc, pid)["result"], "ok")
        self.assertEqual(buffer.delete_post(self.bc, pid)["result"], "ok")
        r = buffer.get_post(self.bc, pid)
        self.assertEqual(r["result"], "not_found")
        self.assertIsNone(r["post"])

    def test_get_post_unreadable_on_429(self):
        pid = self.fb.add_post(text="本文", dueAt="2026-12-10T00:00:00.000Z")
        self.fb.script("post", {"http": 429, "body": {"errors": [{"message": "x", "extensions": {"code": "RATE_LIMIT_EXCEEDED"}}]}})
        r = buffer.get_post(self.bc, pid)
        self.assertEqual((r["result"], r["kind"]), ("unreadable", "rate_limited"))

    def test_list_posts_two_pages_half_open(self):
        self.fb.page_size = 2
        for h in ("00", "01", "02", "03"):
            self.fb.add_post(text="t" + h, dueAt=f"2026-12-10T{h}:00:00.000Z")
        r = buffer.list_posts(self.bc, organization_id=self.fb.organization_id, channel_id=self.fb.channel_id,
                              start=utc("2026-12-10T00:00"), end=utc("2026-12-10T03:00"))
        self.assertEqual(r["result"], "ok")
        self.assertEqual(sorted(p["text"] for p in r["posts"]), ["t00", "t01", "t02"])
        self.assertGreaterEqual(len(self.fb.calls("posts")), 2)
        self.assertTrue({"15m", "24h", "30d"} <= set(r["ratelimit"]))

    def test_list_posts_401_and_429_are_told_apart(self):
        for http, code, want in ((401, "UNAUTHENTICATED", "unauthorized"), (429, "RATE_LIMIT_EXCEEDED", "rate_limited")):
            with self.subTest(want=want):
                self.fb.script("posts", {"http": http, "body": {"errors": [{"message": "x", "extensions": {"code": code}}]}})
                r = buffer.list_posts(self.bc, organization_id=self.fb.organization_id, channel_id=self.fb.channel_id,
                                      start=utc("2026-12-10T00:00"), end=utc("2026-12-11T00:00"))
                self.assertEqual((r["result"], r["posts"]), (want, []))

    def test_account_channels_returns_limits_including_null(self):
        self.fb.limits = {"scheduledPosts": None, "scheduledThreadsPerChannel": 1}
        self.fb.channels = [{"id": "ch1", "service": "twitter"}, {"id": "ch2", "service": "threads"}]
        r = buffer.account_channels(self.bc)
        self.assertEqual(r["result"], "ok")
        org = r["organizations"][0]
        self.assertEqual(org["limits"], {"scheduledPosts": None, "scheduledThreadsPerChannel": 1})
        self.assertEqual([c["service"] for c in org["channels"]], ["twitter", "threads"])

    def test_create_post_ok_then_post_readable(self):
        due = utc("2026-12-10T05:00")
        r = buffer.create_post(self.bc, channel_id=self.fb.channel_id, text="本文\n\n▼ 要点", reply="https://example.com/a", due_at=due)
        self.assertEqual(r["result"], "ok")
        self.assertEqual(buffer.get_post(self.bc, r["post"]["id"])["post"]["status"], "scheduled")
        self.assertEqual(self.fb.calls("createPost")[0]["auth"], "Bearer " + KEY)


    def test_delete_success_type_with_error_kind_is_unknown(self):
        """成功の型でも、応答が 429・401・GraphQL の誤りを伴えば消せたと言わない（交差審査 Kimi F2）。"""
        pid = self.fb.add_post(text="本文", dueAt="2026-12-10T00:00:00.000Z")
        for http, errs in ((429, [{"message": "x", "extensions": {"code": "RATE_LIMIT_EXCEEDED"}}]), (401, []),
                           (200, [{"message": "部分的な誤り"}])):
            with self.subTest(http=http):
                self.fb.script("deletePost", {"http": http, "body": {"data": {"deletePost": {"__typename": "DeletePostSuccess", "id": pid}},
                                                                      "errors": errs}})
                self.assertEqual(buffer.delete_post(self.bc, pid)["result"], "unknown")
        self.fb.script("deletePost", {"body": {"data": {"deletePost": {"__typename": "DeletePostSuccess", "id": "ほかの id"}}}})
        self.assertEqual(buffer.delete_post(self.bc, pid)["result"], "unknown")

    def test_create_typed_success_without_id_and_error_code_is_unknown(self):
        """createPost が成功の型を返し post.id が無く、errors に code が付く応答は、予約ができたかもしれないので unknown（交差審査 Claude F1）。"""
        for http, code in ((200, "NOT_FOUND"), (200, "FORBIDDEN"), (200, "RATE_LIMIT_EXCEEDED"), (429, "RATE_LIMIT_EXCEEDED")):
            with self.subTest(code=code, http=http):
                self.fb.script("createPost", {"http": http, "body": {"data": {"createPost": {"__typename": "PostActionSuccess", "post": None}},
                                                                      "errors": [{"message": "x", "extensions": {"code": code}}]}})
                r = buffer.create_post(self.bc, channel_id=self.fb.channel_id, text="本文", reply="https://example.com/a",
                                       due_at=utc("2026-12-10T05:00"))
                self.assertEqual((r["result"], r["post"]), ("unknown", None))

if __name__ == "__main__":
    unittest.main()
