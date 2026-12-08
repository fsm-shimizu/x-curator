"""「今すぐ投稿」の試験（2026-12-03 清水さん。WORKS/post-now/SPEC-draft.md・確認リスト 20261203-1140-post-now）。"""
import unittest
from datetime import timedelta
from unittest import mock

import test_server_stage3 as S
from test_send_ops import OpsBase
from test_send_tick import TEXT, inp_of, jst
from test_server import NOW
from x_curator import buffer, send, store
from x_curator import messages as M

REJECT = {"body": {"data": {"createPost": {"__typename": "InvalidInputError", "message": "だめ"}}}}


class Base(OpsBase):
    def now_post(self, cid, now=None, version=None):
        v = store.latest_draft(self.conn, cid)
        return send.post_now(self.conn, cid, base_version=version or v["version"], notifier=self.notes.append, wait_s=1,
                             **self.ops(now=now or self.now))

    def due(self):
        return [inp_of(c["variables"])["dueAt"] for c in self.creates()]


class TestPostNow(Base):
    def test_candidate_adopted_and_scheduled_all_hand_now(self):
        self.now = jst("2026-12-08T09:00:30")  # 分の途中で押しても、Buffer へは分ちょうどの時刻で渡す
        for st in ("未確認", "採用済み", "予約済み"):
            with self.subTest(st=st):
                cid = self.cand()
                v = store.latest_draft(self.conn, cid)
                if st == "採用済み":
                    store.decide(self.conn, cid, v["version"], "adopt", self.now)
                if st == "予約済み":
                    self.sched(cid, self.now + timedelta(hours=30))  # まだ渡していない予約
                self.assertEqual(store.state_of(self.conn, cid, self.now), st)
                n = len(self.creates())
                r = self.now_post(cid)
                self.assertEqual(r["scheduled_at"], "2026-12-08T09:03")
                self.assertEqual(len(self.creates()), n + 1)
                self.assertEqual(self.due()[-1], "2026-12-08T00:03:00.000Z")
                h = self.row(cid)
                self.assertEqual((h["state"], h["why"]), ("handed", "now"))
                self.assertEqual(store.state_of(self.conn, cid, self.now), "予約済み")
                self.conn.execute("delete from handoffs where id=?", (h["id"],))  # 次の小さな試験の同じ時刻と重ねない

    def test_handed_reservation_is_withdrawn_first(self):
        cid, h = self.handed_row(minutes=120)
        r = self.now_post(cid)
        self.assertEqual(len(self.deletes()), 1)
        old = store.get_handoff(self.conn, h["id"])
        self.assertEqual((old["state"], old["why"]), ("withdrawn", "update"))
        new = self.row(cid)
        self.assertEqual((new["state"], new["why"]), ("handed", "now"))
        self.assertEqual(r["scheduled_at"], "2026-12-08T09:02")
        self.assertEqual(len(self.creates()), 2)
        self.assertIsNone(self.fb.posts.get(h["buffer_post_id"]))

    def test_withdraw_failure_hands_nothing(self):
        cid, h = self.handed_row(minutes=120)
        self.fb.script("deletePost", S_VOID)
        with self.assertRaises(store.Conflict) as cm:
            self.now_post(cid)
        self.assertEqual(cm.exception.reason, M.R_WITHDRAW_UNKNOWN)
        self.assertEqual(len(self.creates()), 1)

    def test_refused_cases_touch_nothing(self):
        cid10, _ = self.handed_row(minutes=20)  # 時刻まで 10 分を切った予約はそのまま出す
        cid = self.cand()
        n = len(self.fb.requests)
        with self.assertRaises(store.Conflict) as cm:
            self.now_post(cid10, now=self.now + timedelta(minutes=11))
        self.assertEqual(cm.exception.reason, M.R_TEN_MIN)
        self.set_paused()
        with self.assertRaises(store.Conflict) as cm:
            self.now_post(cid)
        self.assertEqual(cm.exception.reason, M.R_PAUSED_NOW)
        self.unpause()
        with self.assertRaises(store.Conflict) as cm:
            self.now_post(cid, version=99)
        self.assertEqual(cm.exception.reason, store.R_STALE)
        store.decide(self.conn, cid, 1, "reject", self.now)
        with self.assertRaises(store.Conflict):
            self.now_post(cid)
        long = self.cand(text="あ" * 701)
        with self.assertRaises(store.Conflict) as cm:
            self.now_post(long)
        self.assertEqual(cm.exception.reason, M.D_OVER_700)
        store.set_setting(self.conn, "send_enabled_at", None, self.now)
        with self.assertRaises(store.Conflict):
            self.now_post(self.cand())
        self.assertEqual(len(self.fb.requests), n)
        self.assertEqual(self.conn.execute("select count(*) from decisions where action='schedule'").fetchone()[0], 1)

    def test_twice_posts_once(self):
        cid = self.cand()
        self.now_post(cid)
        with self.assertRaises(store.Conflict):
            self.now_post(cid)
        self.assertEqual(len(self.creates()), 1)

    def test_not_counted_in_day_cap_and_does_not_block_others(self):
        day = self.now.replace(hour=0)
        for i, hh in enumerate((10, 11, 12, 13, 14, 15, 16, 17, 18)):  # 日の枠（9 本）が埋まっていても
            self.n += 1
            store.add_handoff(self.conn, now=self.now, candidate_id=0, decision_id=20000 + i, url_key=f"live{i}",
                              draft_version=1, digest="d", scheduled_at=store._utc(day + timedelta(hours=hh)),
                              state="handed", buffer_post_id=f"x{i}")
        cid = self.cand()
        self.now_post(cid)
        self.assertEqual(self.row(cid)["state"], "handed")
        self.conn.execute("delete from handoffs where url_key='live0'")
        other = self.cand()
        self.sched(other, day + timedelta(hours=20))  # 今すぐ投稿の分は、ほかの予約の数えに入れない
        self.tick()
        self.assertEqual(self.row(other)["state"], "handed")
        self.assertFalse(self.paused())

    def test_results_other_than_handed(self):
        cid = self.cand()
        self.fb.script("createPost", REJECT)
        with self.assertRaises(store.Conflict):
            self.now_post(cid)
        self.assertEqual(self.row(cid)["state"], "rejected")
        cid2 = self.cand()
        self.unpause()
        self.fb.script("createPost", {"http": 429, "body": {"errors": [{"message": "x", "extensions": {"code": "RATE_LIMIT_EXCEEDED"}}]}})
        with self.assertRaises(store.Conflict) as cm:
            self.now_post(cid2)
        self.assertEqual(cm.exception.reason, M.R_BUSY)
        self.assertEqual(self.row(cid2)["state"], "withdrawn")

    def test_tick_during_create_leaves_sending_row_alone(self):
        cid = self.cand()
        real = buffer.create_post
        seen = {}

        def slow(*a, **k):
            seen["tick"] = self.tick(send_lock_wait_s=0.2)  # 渡している最中の tick は send.lock を待ち、sending の行に触れない
            seen["state"] = self.row(cid)["state"]
            return real(*a, **k)
        with mock.patch.object(buffer, "create_post", slow):
            self.now_post(cid)
        self.assertEqual(seen["state"], "sending")
        self.assertEqual(self.row(cid)["state"], "handed")
        self.assertFalse(self.paused())


S_VOID = {"body": {"data": {"deletePost": {"__typename": "VoidMutationError", "message": "消せない"}}}}


class TestRoute(S.S3):
    def test_post_now_route_from_phone_too(self):
        cid = self.cids[0]
        c = self.db()
        v = store.latest_draft(c, cid)["version"]
        c.close()
        st, _, js = self.req("POST", "/api/post_now", {"candidate_id": cid, "base_version": v})
        self.assertEqual(st, 200, js)
        self.assertEqual(len(self.fb.calls("createPost")), 1)
        st, _, js = self.req("POST", "/api/post_now", {"candidate_id": cid, "base_version": v})
        self.assertEqual(st, 409)
        self.assertEqual(self.req("POST", "/api/post_now", {"candidate_id": "x", "base_version": v})[0], 400)
        self.assertEqual(self.req("POST", "/api/post_now", {"candidate_id": cid, "base_version": v}, origin="http://evil.example")[0], 403)
        self.assertNotIn("/api/post_now", __import__("x_curator.server", fromlist=["MAC_ONLY"]).MAC_ONLY)


if __name__ == "__main__":
    unittest.main()
