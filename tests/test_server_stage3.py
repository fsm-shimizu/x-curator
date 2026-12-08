"""SPEC_stage3 3.6・3.7 の確認画面のサーバーの試験。B8（再開の 409）・B12（画面の止める）・B14・B18・B26。"""
import json
import os
import unittest
from datetime import timedelta
from pathlib import Path

from fakebuffer import FakeBuffer
import test_server as T
from test_server import NOW
from x_curator import buffer, server, store
from x_curator import messages as M

KEY = "TEST-KEY-MARK-7f3a"


class S3(T.Base):
    """出す機能が有効な記録と、偽の Buffer を詰めたサーバー。"""

    def setUp(self):
        self.fb = FakeBuffer().__enter__()
        self.notes = []
        orig = server.make_server
        tmp_key = {}

        def make(data_dir, **kw):
            kp = Path(data_dir).parent / "buffer.env"
            kp.write_text(f"BUFFER_API_KEY={KEY}\n")
            os.chmod(kp, 0o600)
            (Path(data_dir) / "buffer.json").write_text(json.dumps({"organization_id": self.fb.organization_id,
                                                                    "channel_id": self.fb.channel_id}))
            conn = store.open_db(Path(data_dir) / "state.sqlite")
            store.set_setting(conn, "send_enabled_at", store._utc(NOW - timedelta(days=1)), NOW)
            conn.close()
            ctx = {"call_buffer": lambda q, v, *, key: buffer.call(q, v, endpoint=self.fb.url, key=key,
                                                                   transport=buffer.urllib_transport, timeout=3),
                   "key_path": kp, "notifier": self.notes.append}
            return orig(data_dir, send_ctx=ctx, **kw)
        server.make_server = make
        try:
            super().setUp()
        finally:
            server.make_server = orig

    def tearDown(self):
        super().tearDown()
        self.fb.__exit__(None, None, None)

    def db(self):
        return store.open_db(self.dir / "state.sqlite")

    def sched(self, cid, when):
        c = self.db()
        v = store.latest_draft(c, cid)
        store.schedule(c, cid, v["version"], v["text"], v["reply"], when.strftime("%Y-%m-%dT%H:%M"), 0, NOW)
        c.close()

    def handoff(self, cid, state, **cols):
        c = self.db()
        d = c.execute("select * from decisions where candidate_id=? order by id desc limit 1", (cid,)).fetchone()
        v = store.latest_draft(c, cid)
        url = c.execute("select url_key from candidates where id=?", (cid,)).fetchone()["url_key"]
        hid = store.add_handoff(c, now=NOW, candidate_id=cid, decision_id=d["id"], url_key=url, draft_version=v["version"],
                                digest=v["digest"], scheduled_at=d["scheduled_at"], state=state, **cols)
        c.close()
        return hid

    def paused(self):
        c = self.db()
        try:
            return store.get_send_settings(c)["send_paused"]["paused"]
        finally:
            c.close()


class TestStage3Routes(S3):
    def test_day_has_send_state_and_check_count(self):
        self.sched(self.cids[0], NOW + timedelta(hours=2))
        self.handoff(self.cids[0], "unknown")
        st, _, js = self.req("GET", "/api/day?d=2026-12-08", origin=None)
        self.assertEqual(st, 200)
        self.assertEqual({k: js["send"][k] for k in ("enabled", "paused", "reason", "check_count")},
                         {"enabled": True, "paused": False, "reason": "", "check_count": 1})  # 文言（texts）は Task 10 の試験で見る
        it = next(i for i in js["scheduled"] if i["id"] == self.cids[0])
        self.assertEqual((it["state"], it["actions"]), (M.ST_CHECK, []))

    def test_b12_pause_route_writes_mark_and_withdraws(self):
        self.sched(self.cids[0], NOW + timedelta(hours=3))
        pid = self.fb.add_post(text="x", dueAt=store._utc(NOW + timedelta(hours=3)))
        hid = self.handoff(self.cids[0], "handed", buffer_post_id=pid)
        st, _, js = self.req("POST", "/api/send/pause", {})
        self.assertEqual(st, 200)
        self.assertTrue(self.paused())
        self.assertEqual(js["withdraw"], "done")
        c = self.db()
        self.assertEqual(store.get_handoff(c, hid)["state"], "withdrawn")
        c.close()

    def test_b8_resume_409_while_check_left_then_ok(self):
        self.sched(self.cids[0], NOW + timedelta(hours=3))
        hid = self.handoff(self.cids[0], "rejected")
        self.req("POST", "/api/send/pause", {})
        st, _, js = self.req("POST", "/api/send/resume", {})
        self.assertEqual((st, js["reason"]), (409, M.R_CHECK_LEFT))
        st, _, js = self.req("POST", "/api/handoff/resolve", {"handoff_id": hid, "choice": "not_posted"})
        self.assertEqual(st, 200, js)
        self.assertTrue(self.paused())  # 照合の後も自動では再開しない
        self.assertEqual(self.req("POST", "/api/send/resume", {})[0], 200)
        self.assertFalse(self.paused())

    def test_handoff_get_lists_related(self):
        self.sched(self.cids[0], NOW + timedelta(hours=3))
        c = self.db()
        text = store.latest_draft(c, self.cids[0])["text"]
        c.close()
        pid = self.fb.add_post(text=text, dueAt=store._utc(NOW + timedelta(hours=3)))
        self.fb.add_post(text="手で作った別の予約", dueAt=store._utc(NOW + timedelta(hours=4)))
        hid = self.handoff(self.cids[0], "unknown", buffer_post_id=pid)
        st, _, js = self.req("GET", f"/api/handoff?id={hid}", origin=None)
        self.assertEqual(st, 200)
        self.assertEqual([r["id"] for r in js["related"]], [pid])
        self.assertEqual([f["head"] for f in js["foreign"]], ["手で作った別の予約"])

    def test_b14_decide_unschedule_409_within_10_minutes(self):
        self.sched(self.cids[0], NOW + timedelta(minutes=40))
        self.handoff(self.cids[0], "handed", buffer_post_id="p1")
        self.srv.fixed_now = NOW + timedelta(minutes=31)
        st, _, js = self.req("POST", "/api/decide", {"candidate_id": self.cids[0], "draft_version": 1, "action": "unschedule"})
        self.assertEqual((st, js["reason"]), (409, M.R_TEN_MIN))
        day = self.req("GET", "/api/day?d=2026-12-08", origin=None)[2]
        self.assertEqual(next(i for i in day["scheduled"] if i["id"] == self.cids[0])["actions"], [])

    def test_b14_lead_and_bulk(self):
        st, _, js = self.req("POST", "/api/schedule", {"candidate_id": self.cids[0], "base_version": 1, "text": "要旨。\n\n意見。",
                                                       "reply": "https://example.com/0",
                                                       "scheduled_at": (NOW + timedelta(minutes=14)).strftime("%Y-%m-%dT%H:%M")})
        self.assertEqual((st, js["reason"]), (409, M.R_LEAD))
        self.sched(self.cids[0], NOW + timedelta(hours=3))
        self.handoff(self.cids[0], "handed", buffer_post_id="p1")
        items = [{"candidate_id": self.cids[0], "base_version": 1, "scheduled_at": (NOW + timedelta(hours=6)).strftime("%Y-%m-%dT%H:%M")}]
        self.assertEqual(self.req("POST", "/api/schedule_bulk", {"items": items})[0], 409)

    def test_b26_slots_no_day_cap(self):
        for i, h in enumerate((10, 12)):
            self.sched(self.cids[i], NOW.replace(hour=h) + timedelta(days=1))
        st, _, js = self.req("POST", "/api/slots", {"start": 8, "end": 9, "step": 2})  # 枠 1 本でも、日の本数の上限は無いので受ける
        self.assertEqual(st, 200, js)

    def test_b18_outside_origin_and_token_are_403(self):
        self.sched(self.cids[0], NOW + timedelta(hours=3))
        hid = self.handoff(self.cids[0], "unknown")
        for path, body in (("/api/handoff/resolve", {"handoff_id": hid, "choice": "not_posted"}), ("/api/send/pause", {}),
                           ("/api/send/resume", {})):
            with self.subTest(path=path):
                self.assertEqual(self.req("POST", path, body, origin="http://evil.example")[0], 403)
                self.assertEqual(self.req("POST", path, body, cookie="xc=wrong")[0], 403)
        self.assertFalse(self.paused())
        c = self.db()
        self.assertEqual(store.get_handoff(c, hid)["state"], "unknown")
        c.close()


class TestStage3PageData(S3):
    """Task 10：画面が使う材料（文言・状態の種類・Mac の口か・30 分より前の枠を出さない）。"""

    def test_day_send_texts_come_from_messages(self):
        js = self.req("GET", "/api/day?d=2026-12-08", origin=None)[2]["send"]
        t = js["texts"]
        self.assertNotIn("mac", js)  # 照合と再開は Mac とスマートフォンで同じに出す（2026-12-05）
        self.assertEqual((t["pause"], t["resume"], t["pause_q"], t["pause_note"], t["pause_ok"], t["timeout"]),
                         (M.BTN_PAUSE, M.BTN_RESUME, M.Q_PAUSE, M.PAUSE_NOTE, M.BTN_PAUSE_OK, M.TIMEOUT))
        self.assertEqual(t["choices"], M.CHOICES)
        self.assertEqual((t["related"], t["foreign"], t["x_link"], t["show"]), (M.HEAD_RELATED, M.HEAD_FOREIGN, M.LINK_X, M.BAND_SHOW))

    def test_day_bands_are_formatted(self):
        self.sched(self.cids[0], NOW + timedelta(hours=2))
        self.handoff(self.cids[0], "unknown")
        self.req("POST", "/api/send/pause", {})
        t = self.req("GET", "/api/day?d=2026-12-08", origin=None)[2]["send"]["texts"]
        self.assertEqual(t["paused_band"], M.BAND_PAUSED.format(reason=M.P_MANUAL))
        self.assertEqual(t["check_band"], M.BAND_CHECK.format(n=1))

    def test_items_have_kind(self):
        self.sched(self.cids[0], NOW + timedelta(hours=2))
        self.handoff(self.cids[0], "unknown")
        self.sched(self.cids[1], NOW + timedelta(hours=3))
        self.handoff(self.cids[1], "handed", buffer_post_id="p1")
        js = self.req("GET", "/api/day?d=2026-12-08", origin=None)[2]
        kinds = {i["id"]: i["kind"] for i in js["scheduled"]}
        self.assertEqual(kinds, {self.cids[0]: "check", self.cids[1]: "handed"})

    def test_free_slots_are_after_lead(self):
        js = self.req("GET", "/api/day?d=2026-12-08", origin=None)[2]
        lim = (NOW + timedelta(minutes=15)).strftime("%Y-%m-%dT%H:%M")
        self.assertTrue(js["free_slots"])
        self.assertTrue(all(s > lim for s in js["free_slots"]))


class TestStage3Remote(S3):
    """登録済みの端末（本人の見出し＋端末の合言葉）からも照合の画面・照合・再開が通る（2026-12-05 清水さん）。
    未登録の端末・本人の見出しが無い要求・ほかの Origin は 403。登録の許可は Mac の口だけのまま。"""
    remote = T.TestRemote.remote
    ME = T.TestRemote.ME
    ts = T.TestRemote.ts
    pair = T.TestRemote.pair

    def stuck(self, state="rejected", **cols):
        """止まっていて、確認が必要な候補が 1 件ある状態を作る。"""
        self.sched(self.cids[0], NOW + timedelta(hours=3))
        hid = self.handoff(self.cids[0], state, **cols)
        self.assertEqual(self.req("POST", "/api/send/pause", {})[0], 200)
        return hid

    def state(self, hid):
        c = self.db()
        try:
            return store.get_handoff(c, hid)["state"]
        finally:
            c.close()

    def test_remote_resolve_and_resume(self):
        hid = self.stuck()
        dev = self.pair()
        st, _, js = self.ts("GET", f"/api/handoff?id={hid}", cookie=dev, origin=None)
        self.assertEqual(st, 200, js)
        self.assertIn("related", js)
        day = self.ts("GET", "/api/day?d=2026-12-08", cookie=dev, origin=None)[2]
        self.assertNotIn("mac", day["send"])
        self.assertEqual(self.ts("POST", "/api/send/resume", {}, cookie=dev)[2]["reason"], M.R_CHECK_LEFT)  # 確認が残れば 409
        st, _, js = self.ts("POST", "/api/handoff/resolve", {"handoff_id": hid, "choice": "not_posted"}, cookie=dev)
        self.assertEqual(st, 200, js)
        self.assertNotEqual(self.state(hid), "rejected")
        self.assertTrue(self.paused())  # 照合の後も自動では再開しない
        self.assertEqual(self.ts("POST", "/api/send/resume", {}, cookie=dev)[0], 200)
        self.assertFalse(self.paused())

    def test_remote_not_yet_rule_kept(self):
        # buffer_post_id の無い unknown は、予約の時刻の 30 分後までは「出ていない」を選べない（R_NOT_YET）。口によらない
        hid = self.stuck("unknown")
        dev = self.pair()
        st, _, js = self.ts("POST", "/api/handoff/resolve", {"handoff_id": hid, "choice": "not_posted"}, cookie=dev)
        self.assertEqual((st, js["reason"]), (409, M.R_NOT_YET))
        self.assertEqual(self.state(hid), "unknown")

    def test_remote_refused_without_device_or_identity_or_origin(self):
        hid = self.stuck()
        dev = self.pair()
        cases = {
            "未登録の端末": dict(cookie=None),
            "違う合言葉": dict(cookie="xcd=wrong"),
            "本人の見出しが無い": dict(cookie=dev, headers=None),
            "別人の見出し": dict(cookie=dev, headers={"Tailscale-User-Login": "other@example.com"}),
        }
        for name, kw in cases.items():
            with self.subTest(name):
                self.assertEqual(self.ts("GET", f"/api/handoff?id={hid}", origin=None, **kw)[0], 403)
                self.assertEqual(self.ts("POST", "/api/handoff/resolve", {"handoff_id": hid, "choice": "not_posted"}, **kw)[0], 403)
                self.assertEqual(self.ts("POST", "/api/send/resume", {}, **kw)[0], 403)
        for origin in ("https://evil.example", None, f"http://127.0.0.1:{self.port}"):
            with self.subTest(origin=origin):
                self.assertEqual(self.ts("POST", "/api/handoff/resolve", {"handoff_id": hid, "choice": "not_posted"},
                                         cookie=dev, origin=origin)[0], 403)
                self.assertEqual(self.ts("POST", "/api/send/resume", {}, cookie=dev, origin=origin)[0], 403)
        self.assertEqual(self.state(hid), "rejected")
        self.assertTrue(self.paused())

    def test_pair_approve_stays_mac_only(self):
        dev = self.pair()
        st, _, js = self.ts("POST", "/api/pair/request", {})
        self.assertEqual(self.ts("POST", "/api/pair/approve", {"code": js["code"]}, cookie=dev)[0], 403)
        self.assertIn(js["code"], self.req("GET", "/api/day?d=2026-12-08", origin=None)[2]["pair_pending"])  # 許可されていない

    def test_remote_pause_still_ok(self):
        dev = self.pair()
        self.assertEqual(self.ts("POST", "/api/send/pause", {}, cookie=dev)[0], 200)
        self.assertTrue(self.paused())


if __name__ == "__main__":
    unittest.main()
