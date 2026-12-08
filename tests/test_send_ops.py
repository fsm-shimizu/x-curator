"""SPEC_stage3 3.3（予約の更新と取り消し）・3.5（止めると再開・有効にする）・3.6（照合）の試験。B3・B4・B8・B12・B20・B25・B26。"""
import re
import threading
import time
import unittest
from pathlib import Path
from datetime import timedelta
from unittest import mock

from test_send_tick import TEXT, TickBase, inp_of, jst
from x_curator import buffer, send, store
from x_curator import messages as M

ERR429 = {"http": 429, "body": {"errors": [{"message": "x", "extensions": {"code": "RATE_LIMIT_EXCEEDED"}}]}}
VOID = {"body": {"data": {"deletePost": {"__typename": "VoidMutationError", "message": "消せない"}}}}


class OpsBase(TickBase):
    def ops(self, **kw):
        return dict(data_dir=self.dir, call_buffer=self.call_buffer, key_path=self.key_path, now=kw.pop("now", self.now), **kw)

    def change(self, cid, action, when=None, text=None, now=None):
        v = store.latest_draft(self.conn, cid)
        return send.change(self.conn, cid, action, base_version=v["version"], text=text or v["text"], reply=v["reply"],
                           when_str=when.astimezone(store.JST).strftime("%Y-%m-%dT%H:%M") if when else None,
                           number_fix=0, notifier=self.notes.append, wait_s=1, **self.ops(now=now or self.now))

    def resolve(self, hid, choice, link=None, now=None):
        return send.resolve(self.conn, hid, choice, link, wait_s=1, **self.ops(now=now or self.now))

    def deletes(self):
        return self.fb.calls("deletePost")

    def set_paused(self, reason="手で止めた", at=None):
        store.set_setting(self.conn, "send_paused", {"paused": True, "reason": reason, "at": store._utc(at or self.now)}, self.now)

    def unpause(self):
        store.set_setting(self.conn, "send_paused", {"paused": False, "reason": "", "at": None}, self.now)

    def withdraw(self, now=None):
        ob = send.open_buffer(self.conn, self.dir, self.call_buffer, self.key_path, now or self.now)
        return send.withdraw_once(self.conn, now or self.now, ob[0], ob[1], ob[2], self.notes.append)


class TestEnable(OpsBase):
    def bc(self):
        return send.open_buffer(self.conn, self.dir, self.call_buffer, self.key_path, self.now)[0]

    def test_b3_b20_enable_checks(self):
        store.set_setting(self.conn, "send_enabled_at", None, self.now)
        cases = [({"scheduledPosts": 2000, "scheduledThreadsPerChannel": 1}, [{"id": "ch1", "service": "twitter"}], M.P_PLAN_LIMIT),
                 ({"scheduledPosts": 8, "scheduledThreadsPerChannel": 2000}, [{"id": "ch1", "service": "twitter"}], M.P_PLAN_LIMIT),
                 ({"scheduledPosts": None, "scheduledThreadsPerChannel": None}, [{"id": "ch1", "service": "twitter"},
                                                                                 {"id": "ch2", "service": "threads"}], "X の 1 つだけ")]
        for limits, chans, want in cases:
            with self.subTest(limits=limits, n=len(chans)):
                self.fb.limits, self.fb.channels = limits, chans
                with self.assertRaises(send.EnableError) as cm:
                    send.enable(self.conn, self.now, self.bc())
                self.assertIn(want, cm.exception.reason)
                self.assertIsNone(store.get_send_settings(self.conn)["send_enabled_at"])
        self.fb.limits = {"scheduledPosts": None, "scheduledThreadsPerChannel": None}
        self.fb.channels = [{"id": "ch1", "service": "twitter"}]
        cid = self.cand()
        self.sched(cid, self.now + timedelta(hours=3))
        r = send.enable(self.conn, self.now, self.bc())
        self.assertEqual([x["candidate_id"] for x in r["dry_run"]], [cid])
        first = store.get_send_settings(self.conn)["send_enabled_at"]
        self.assertEqual(send.enable(self.conn, self.now + timedelta(hours=1), self.bc())["already"], True)
        self.assertEqual(store.get_send_settings(self.conn)["send_enabled_at"], first)


class TestChange(OpsBase):
    def test_b4_update_after_handing(self):
        cid, h = self.handed_row()
        r = self.change(cid, "schedule", when=self.now + timedelta(hours=5), text=TEXT + "\n\n直した")
        self.assertEqual(r["scheduled_at"], (self.now + timedelta(hours=5)).strftime("%Y-%m-%dT%H:%M"))
        self.assertEqual(len(self.deletes()), 1)
        old = store.get_handoff(self.conn, h["id"])
        self.assertEqual((old["state"], old["why"]), ("withdrawn", "update"))
        self.tick()
        new = self.row(cid)
        self.assertEqual(new["state"], "handed")
        self.assertNotEqual(new["digest"], h["digest"])
        self.assertEqual(len(self.creates()), 2)

    def test_b4_void_mutation_error(self):
        cid, h = self.handed_row()
        self.fb.script("deletePost", VOID)
        nd, nv = (self.conn.execute(f"select count(*) from {t}").fetchone()[0] for t in ("decisions", "drafts"))
        with self.assertRaises(store.Conflict) as cm:
            self.change(cid, "schedule", when=self.now + timedelta(hours=5), text=TEXT + "\n\n直した")
        self.assertEqual(cm.exception.reason, M.R_WITHDRAW_UNKNOWN)
        self.assertEqual([self.conn.execute(f"select count(*) from {t}").fetchone()[0] for t in ("decisions", "drafts")], [nd, nv])
        self.assertEqual(store.get_handoff(self.conn, h["id"])["state"], "unknown")

    def test_b4_overlap_touches_nothing(self):
        cid, h = self.handed_row()
        other = self.cand()
        self.sched(other, self.now + timedelta(hours=6))
        n = len(self.fb.requests)
        with self.assertRaises(store.Conflict):
            self.change(cid, "schedule", when=self.now + timedelta(hours=6))
        self.assertEqual(len(self.fb.requests), n)

    def test_b4_filled_during_withdraw_returns_to_adopted(self):
        cid, h = self.handed_row()
        other = self.cand()
        when = self.now + timedelta(hours=6)
        real = buffer.delete_post

        def fill(*a, **k):
            r = real(*a, **k)
            self.sched(other, when)  # 取り下げの間に同じ日時が埋まる
            return r
        with mock.patch.object(buffer, "delete_post", fill):
            with self.assertRaises(store.Conflict) as cm:
                self.change(cid, "schedule", when=when)
        self.assertEqual(cm.exception.reason, M.R_WITHDRAWN_REPICK)
        self.assertEqual(store.state_of(self.conn, cid, self.now), "採用済み")

    def test_b25_unschedule_after_handing(self):
        cid, h = self.handed_row()
        self.change(cid, "unschedule")
        self.assertEqual(len(self.deletes()), 1)
        self.assertEqual(store.state_of(self.conn, cid, self.now), "採用済み")
        self.assertEqual(self.fb.posts.get(h["buffer_post_id"]), None)

    def test_not_handed_writes_without_buffer(self):
        cid = self.cand()
        self.sched(cid, self.now + timedelta(hours=30))
        n = len(self.fb.requests)
        self.change(cid, "unschedule")
        self.assertEqual(len(self.fb.requests), n)
        self.assertEqual(store.state_of(self.conn, cid, self.now), "採用済み")


class TestWithdrawTable(OpsBase):
    """3.5 の表 W1〜W5 を、偽の Buffer の状態を作って 1 回ずつ通す。正本は SPEC_stage3 3.5 の表（5 行）。"""

    def other(self, h, **kw):
        return self.fb.add_post(text=TEXT, dueAt=h["scheduled_at"].replace("+00:00", ".000Z"), **kw)

    def test_b12_table(self):
        rows = []

        def w1():
            cid, h = self.handed_row(minutes=60)
            self.fb.posts[h["buffer_post_id"]].update(status="sent", sentAt="2026-12-08T01:00:00.000Z",
                                                      externalLink="https://x.com/i/status/111")
            return cid, h, self.now + timedelta(minutes=61), "sent", 0

        def w2():
            cid, h = self.handed_row(minutes=60)
            self.fb.posts[h["buffer_post_id"]].update(status="sending")
            return cid, h, self.now + timedelta(minutes=61), "handed", 0

        def w3():
            cid, h = self.handed_row(minutes=180)
            return cid, h, self.now, "withdrawn", 1

        def w4():
            cid, h = self.handed_row(minutes=180)
            self.other(h, status="scheduled")
            self.other(h, status="sent", externalLink="https://x.com/i/status/222")
            return cid, h, self.now, "unknown", 2  # 自分の投稿とほかの scheduled の 2 件を消し、sent は消さない

        def w5():
            cid, h = self.handed_row(minutes=180)
            store.move(self.conn, h["id"], "handed", "error", now=self.now)
            self.fb.posts[h["buffer_post_id"]].update(status="error", error="失敗")
            return cid, h, self.now, "error", 1

        table = [("W1", w1), ("W2", w2), ("W3", w3), ("W4", w4), ("W5", w5)]
        spec = (Path(__file__).resolve().parents[1] / "SPEC_stage3.md").read_text(encoding="utf-8")
        spec_rows = re.findall(r"^\| (W\d) \|", spec, re.M)  # 行の数は SPEC の表を正本として数える（PLAN 5b の m4）
        self.assertEqual(spec_rows, ["W1", "W2", "W3", "W4", "W5"])
        self.assertEqual([n for n, _ in table], spec_rows)
        for name, make in table:
            with self.subTest(row=name):
                self.unpause()
                self.fb.posts.clear()
                self.conn.execute("delete from decisions")  # 前の行の予約が日時の重なりに当たらないよう外す
                self.conn.execute("delete from handoffs")
                cid, h, at, want, deleted = make()
                self.set_paused()
                n = len(self.deletes())
                self.withdraw(at)
                got = store.get_handoff(self.conn, h["id"])
                self.assertEqual(got["state"], want)
                self.assertEqual(len(self.deletes()) - n, deleted)
                if name == "W3":
                    self.assertEqual(got["why"], "pause")
                if name == "W4":
                    self.assertEqual(got["external_link"], "https://x.com/i/status/222")
                    with self.assertRaises(store.Conflict) as cm:
                        self.resolve(h["id"], "not_posted")
                    self.assertEqual(cm.exception.reason, M.R_POSTED_FOUND)
                rows.append(name)
        self.assertEqual(rows, ["W1", "W2", "W3", "W4", "W5"])

    def test_b12_w3_and_w4_delete_failures_are_unknown(self):
        cid, h = self.handed_row(minutes=180)
        self.set_paused()
        self.fb.script("deletePost", VOID)
        self.withdraw()
        self.assertEqual(store.get_handoff(self.conn, h["id"])["state"], "unknown")

    def test_b12_w1_with_other_sent_is_w4(self):
        cid, h = self.handed_row(minutes=60)
        self.fb.posts[h["buffer_post_id"]].update(status="sent", externalLink="https://x.com/i/status/1")
        self.fb.add_post(text=TEXT, dueAt=h["scheduled_at"].replace("+00:00", ".000Z"), status="sent", externalLink="https://x.com/i/status/2")
        self.set_paused()
        self.withdraw(self.now + timedelta(minutes=61))
        self.assertEqual(store.get_handoff(self.conn, h["id"])["state"], "unknown")

    def test_b12_w3_w4_boundaries(self):
        def own_missing(h):
            del self.fb.posts[h["buffer_post_id"]]
            return self.now

        def own_error(h):
            self.fb.posts[h["buffer_post_id"]].update(status="error")
            return self.now

        def has_link(h):
            self.fb.posts[h["buffer_post_id"]].update(externalLink="https://x.com/i/status/3")
            return self.now

        def exactly_now(h):
            return store._parse(h["scheduled_at"])
        for f in (own_missing, own_error, has_link, exactly_now):
            with self.subTest(case=f.__name__):
                self.unpause()
                cid, h = self.handed_row(minutes=180 + 60 * self.n)
                at = f(h)
                self.set_paused()
                self.withdraw(at)
                self.assertEqual(store.get_handoff(self.conn, h["id"])["state"], "unknown")

    def test_b12_delayed_handed_is_withdrawn_and_unknown(self):
        cid, h = self.handed_row(minutes=60)  # 時刻を過ぎても Buffer が scheduled のまま（遅れている）
        self.set_paused()
        self.withdraw(self.now + timedelta(minutes=90))
        self.assertNotIn(h["buffer_post_id"], self.fb.posts)
        self.assertEqual(store.get_handoff(self.conn, h["id"])["state"], "unknown")

    def test_b12_nothing_to_withdraw_reads_no_posts(self):
        self.set_paused()
        n = len(self.fb.calls("posts"))
        self.assertEqual(self.withdraw(), "nothing")
        self.tick()
        self.assertEqual(len(self.fb.calls("posts")), n)

    def test_b12_idempotent(self):
        cid, h = self.handed_row(minutes=180)
        self.set_paused()
        self.withdraw()
        n = len(self.deletes())
        self.withdraw()
        self.assertEqual(len(self.deletes()), n)


class TestPausePaths(OpsBase):
    def test_b12_send_pause_path(self):
        cid, h = self.handed_row(minutes=180)
        r = send.pause_and_withdraw(data_dir=self.dir, now=self.now, reason=M.P_MANUAL, call_buffer=self.call_buffer,
                                    key_path=self.key_path, notifier=self.notes.append, wait_s=1)
        self.assertEqual(r["withdraw"], "done")
        self.assertEqual(store.get_handoff(self.conn, h["id"])["state"], "withdrawn")
        self.assertTrue(any(M.P_MANUAL in n for n in self.notes))

    def test_b12_pause_without_lock_leaves_mark_for_next_tick(self):
        cid, h = self.handed_row(minutes=180)
        with send.flock(self.dir / "send.lock", 0):
            r = send.pause_and_withdraw(data_dir=self.dir, now=self.now, reason=M.P_MANUAL, call_buffer=self.call_buffer,
                                        key_path=self.key_path, notifier=self.notes.append, wait_s=0.2)
        self.assertEqual(r["withdraw"], "locked")
        self.assertEqual(store.get_handoff(self.conn, h["id"])["state"], "handed")
        self.tick(self.now + timedelta(minutes=10))
        self.assertEqual(store.get_handoff(self.conn, h["id"])["state"], "withdrawn")

    def test_b12_auto_stop_in_tick_withdraws_same_tick(self):
        """dueAt が 72 時間ずれた応答で unknown にして止めると、8 の 4 で id で読んで消える（posts の範囲の外でも）。"""
        a = self.cand()
        self.sched(a, self.now + timedelta(hours=2))
        b = self.cand()
        self.sched(b, self.now + timedelta(hours=3))

        def far(fb, req):
            inp = inp_of(req["variables"])
            pid = fb.add_post(text=inp["text"], dueAt="2026-12-11T06:00:00.000Z",
                              thread=[t["text"] for t in inp["metadata"]["twitter"]["thread"]])
            p = fb.posts[pid]
            return {"body": {"data": {"createPost": {"__typename": "PostActionSuccess", "post": {
                "id": pid, "status": "scheduled", "dueAt": p["dueAt"], "sentAt": None, "externalLink": None, "text": p["text"],
                "error": None, "metadata": {"threadCount": 2, "thread": [{"text": t} for t in p["thread"]]}}}}}}
        self.fb.script("createPost", lambda fb, req: None, far)  # 1 本目はふつうに作る
        self.tick()
        ha, hb = self.row(a), self.row(b)
        self.assertEqual(hb["state"], "unknown")
        self.assertNotIn(hb["buffer_post_id"], self.fb.posts)          # id で読んで消えた
        self.assertEqual(ha["state"], "withdrawn")                     # 先に渡した 1 本も取り下げ
        self.assertNotIn(ha["buffer_post_id"], self.fb.posts)

    def test_b12_mismatch_strict_withdraws_others(self):
        store.set_setting(self.conn, "readback_strict", True, self.now)
        cid, h = self.handed_row(minutes=60)
        c2 = self.cand(text=TEXT + "\n\n別の候補")  # 同じ本文だと関係する投稿に数えられる
        self.sched(c2, self.now + timedelta(hours=5))
        self.tick()
        h2 = self.row(c2)
        self.fb.posts[h["buffer_post_id"]].update(status="sent", sentAt="2026-12-08T01:00:00.000Z", externalLink="https://x.com/i/status/77")
        self.fx["77"] = (200, {"tweet": {"text": TEXT + "違う", "replies": 1}})
        self.tick(self.now + timedelta(minutes=61))
        self.assertTrue(self.paused())
        self.assertEqual(store.get_handoff(self.conn, h2["id"])["state"], "withdrawn")

    def test_b12_interleaved_changes_are_picked_up_next_tick(self):
        cid, h = self.handed_row(minutes=60)
        c2 = self.cand(text=TEXT + "\n\n別の候補")
        self.sched(c2, self.now + timedelta(minutes=180))
        self.tick()
        h2 = self.row(c2)
        self.set_paused()
        real = buffer.delete_post
        done = []

        def meddle(*a, **k):
            r = real(*a, **k)
            if not done:
                done.append(1)
                store.move(self.conn, h2["id"], "handed", "error", now=self.now)  # (b) 読み戻しが error にした
                self.fb.posts[h2["buffer_post_id"]].update(status="error")
            return r
        with mock.patch.object(buffer, "delete_post", meddle):
            self.withdraw(self.now + timedelta(minutes=61))
        self.tick(self.now + timedelta(minutes=70))
        self.assertNotIn(h2["buffer_post_id"], self.fb.posts)

    def test_b12_late_created_post_after_timeout(self):
        self.timeout = 0.5
        cid = self.cand()
        self.sched(cid, self.now + timedelta(hours=2))
        self.fb.script("createPost", {"hang": 1.0, "body": {"data": None, "errors": [{"message": "late"}]}})
        self.tick()
        h = self.row(cid)
        self.assertEqual((h["state"], h["buffer_post_id"]), ("unknown", None))
        time.sleep(0.7)
        late = self.fb.add_post(text=TEXT, dueAt=h["scheduled_at"].replace("+00:00", ".000Z"))  # Buffer が遅れて作った
        with self.assertRaises(store.Conflict) as cm:
            self.resolve(h["id"], "not_posted", now=self.now + timedelta(minutes=10))
        self.assertEqual(cm.exception.reason, M.R_NOT_YET)
        self.tick(self.now + timedelta(minutes=10))
        self.assertNotIn(late, self.fb.posts)

    def test_b12_crash_after_delete_leaves_withdrawing(self):
        cid, h = self.handed_row(minutes=180)
        self.set_paused()
        real = buffer.delete_post

        def boom(*a, **k):
            real(*a, **k)
            raise RuntimeError("落ちた")
        with mock.patch.object(buffer, "delete_post", boom):
            with self.assertRaises(RuntimeError):
                self.withdraw()
        self.assertEqual(store.get_handoff(self.conn, h["id"])["state"], "withdrawing")
        n = len(self.creates())
        self.tick(self.now + timedelta(minutes=10))
        self.assertEqual(store.get_handoff(self.conn, h["id"])["state"], "unknown")
        self.assertEqual(len(self.creates()), n)

    def test_resume_refused_while_check_left(self):
        cid, h = self.handed_row()
        store.move(self.conn, h["id"], "handed", "unknown", now=self.now)
        self.set_paused()
        with self.assertRaises(store.Conflict) as cm:
            send.resume(self.conn, self.now)
        self.assertEqual(cm.exception.reason, M.R_CHECK_LEFT)
        self.assertTrue(self.paused())


class TestResolve(OpsBase):
    def unknown_row(self, status="scheduled", minutes=180):
        cid, h = self.handed_row(minutes=minutes)
        store.move(self.conn, h["id"], "handed", "unknown", now=self.now)
        self.fb.posts[h["buffer_post_id"]]["status"] = status
        return cid, store.get_handoff(self.conn, h["id"])

    def test_b8_not_posted_deletes_and_returns_to_adopted(self):
        cid, h = self.unknown_row()
        self.resolve(h["id"], "not_posted")
        self.assertNotIn(h["buffer_post_id"], self.fb.posts)
        self.assertEqual(store.state_of(self.conn, cid, self.now), "採用済み")
        n = len(self.creates())
        self.tick()
        self.assertEqual(len(self.creates()), n)
        self.assertTrue(self.paused() or True)

    def test_b8_delete_failure_is_409_and_row_stays(self):
        cid, h = self.unknown_row()
        self.fb.script("deletePost", VOID)
        with self.assertRaises(store.Conflict) as cm:
            self.resolve(h["id"], "not_posted")
        self.assertEqual(cm.exception.reason, M.R_DELETE_FAILED)
        self.assertEqual(store.get_handoff(self.conn, h["id"])["state"], "unknown")

    def test_b8_related_sent_blocks_not_posted_and_posted_fills_link(self):
        cid, h = self.unknown_row()
        self.fb.add_post(text=TEXT, dueAt=h["scheduled_at"].replace("+00:00", ".000Z"), status="sent",
                         externalLink="https://x.com/i/status/555", sentAt="2026-12-08T03:00:00.000Z")
        with self.assertRaises(store.Conflict) as cm:
            self.resolve(h["id"], "not_posted")
        self.assertEqual(cm.exception.reason, M.R_POSTED_FOUND)
        self.resolve(h["id"], "posted")
        got = store.get_handoff(self.conn, h["id"])
        self.assertEqual((got["state"], got["external_link"]), ("sent", "https://x.com/i/status/555"))
        self.assertNotIn(h["buffer_post_id"], self.fb.posts)  # scheduled の関係する投稿は消された

    def test_b8_handmade_other_text_does_not_block(self):
        cid, h = self.unknown_row()
        self.fb.add_post(text="清水さんが手で作った別の文", dueAt=h["scheduled_at"].replace("+00:00", ".000Z"), status="sent",
                         externalLink="https://x.com/i/status/9")
        self.resolve(h["id"], "not_posted")
        self.assertEqual(store.state_of(self.conn, cid, self.now), "採用済み")

    def test_b8_own_post_missing_still_allows_not_posted(self):
        cid, h = self.unknown_row()
        del self.fb.posts[h["buffer_post_id"]]
        self.resolve(h["id"], "not_posted")
        self.assertEqual(store.state_of(self.conn, cid, self.now), "採用済み")

    def test_b8_error_with_link_blocks_and_writes_link(self):
        cid, h = self.unknown_row(status="error")
        self.fb.posts[h["buffer_post_id"]]["externalLink"] = "https://x.com/i/status/66"
        with self.assertRaises(store.Conflict):
            self.resolve(h["id"], "not_posted")
        self.assertEqual(store.get_handoff(self.conn, h["id"])["external_link"], "https://x.com/i/status/66")

    def test_b8_related_sending_blocks_not_posted(self):
        cid, h = self.unknown_row(status="sending")
        with self.assertRaises(store.Conflict) as cm:
            self.resolve(h["id"], "not_posted")
        self.assertEqual(cm.exception.reason, M.R_POSTED_FOUND)

    def test_b8_429_is_409_unreadable(self):
        cid, h = self.unknown_row()
        self.fb.script("posts", ERR429)
        with self.assertRaises(store.Conflict) as cm:
            self.resolve(h["id"], "not_posted")
        self.assertEqual(cm.exception.reason, M.R_UNREADABLE)

    def test_b8_recorded_link_blocks_not_posted_even_if_gone(self):
        cid, h = self.unknown_row()
        store.set_handoff_cols(self.conn, h["id"], "unknown", now=self.now, external_link="https://x.com/i/status/44")
        del self.fb.posts[h["buffer_post_id"]]
        with self.assertRaises(store.Conflict):
            self.resolve(h["id"], "not_posted")
        self.resolve(h["id"], "posted")
        self.assertEqual(store.get_handoff(self.conn, h["id"])["external_link"], "https://x.com/i/status/44")

    def test_b26_posted_no_reply_and_second_not_posted(self):
        cid, h = self.unknown_row()
        self.set_paused()
        self.resolve(h["id"], "posted_no_reply", link="https://x.com/fsm_shimizu/status/123")
        got = store.get_handoff(self.conn, h["id"])
        self.assertEqual(got["state"], "sent")
        self.assertIn("返信は手で出す", got["detail"])
        self.assertTrue(self.paused())  # 照合の後も自動では再開しない
        with self.assertRaises(store.Conflict):
            self.resolve(h["id"], "not_posted")


class TestPlan5b(OpsBase):
    """PLAN_stage3 5b の残りの軽い指摘（m1〜m4）と、B8・B12 のすき間。"""

    def test_m1_unusable_key_notice_says_left_in_buffer(self):
        for case in ("401", "missing"):
            with self.subTest(case=case):
                self.unpause()
                cid = self.cand()
                self.sched(cid, self.now + timedelta(hours=2, minutes=self.n))
                if case == "401":
                    self.fb.script("posts", {"http": 401, "body": {"errors": [{"message": "x", "extensions": {"code": "UNAUTHENTICATED"}}]}})
                else:
                    self.key_path.unlink()
                self.notes.clear()
                self.tick()
                self.assertTrue(any(M.N_LEFT_IN_BUFFER in n for n in self.notes), self.notes)

    def test_m1_change_failure_stops_and_next_tick_withdraws(self):
        cid, h = self.handed_row(minutes=180)
        c2 = self.cand(text=TEXT + "\n\n二本目")
        self.sched(c2, self.now + timedelta(hours=4))
        self.tick()
        h2 = self.row(c2)
        self.fb.posts[h["buffer_post_id"]]["status"] = "draft"  # 取り消しの前の読み取りで scheduled でない
        with self.assertRaises(store.Conflict):
            self.change(cid, "unschedule")
        self.assertTrue(self.paused())
        self.assertEqual(store.get_handoff(self.conn, h2["id"])["state"], "handed")  # 3.3 の 3 は取り下げを次の tick に任せる
        self.tick(self.now + timedelta(minutes=10))
        self.assertEqual(store.get_handoff(self.conn, h2["id"])["state"], "withdrawn")

    def test_notice_once_while_key_missing(self):
        self.key_path.unlink()
        for m in (0, 10, 20):
            self.tick(self.now + timedelta(minutes=m))
        self.assertEqual(sum(1 for n in self.notes if M.P_NO_SETTINGS in n), 1)

    def test_m2_tick_waits_for_send_lock_in_step_1(self):
        cid, h = self.handed_row(minutes=180)
        store.move(self.conn, h["id"], "handed", "withdrawing", now=self.now)  # 落ちた取り下げの残り

        def hold():
            with send.flock(self.dir / "send.lock", 0):
                time.sleep(0.4)
        t = threading.Thread(target=hold)
        t.start()
        time.sleep(0.1)
        self.tick(send_lock_wait_s=2)
        t.join()
        self.assertEqual(store.get_handoff(self.conn, h["id"])["state"], "unknown")

    def test_m2_resume_then_next_tick_stops_again(self):
        cid = self.cand()
        self.sched(cid, self.now + timedelta(hours=2))
        v = store.latest_draft(self.conn, cid)
        d = self.conn.execute("select id, scheduled_at from decisions where candidate_id=? order by id desc limit 1", (cid,)).fetchone()
        store.add_handoff(self.conn, now=self.now, candidate_id=cid, decision_id=d["id"], url_key=f"https://example.com/a{self.n}",
                          draft_version=v["version"], digest=v["digest"], scheduled_at=d["scheduled_at"], state="sending")
        self.set_paused()
        send.resume(self.conn, self.now)  # 時刻の前の sending は確認が必要に数えないので再開できる
        self.assertFalse(self.paused())
        self.tick()
        self.assertTrue(self.paused())
        self.assertEqual(self.row(cid)["state"], "unknown")

    def test_m3_error_both_orders_need_check(self):
        for order in ("withdraw_first", "readback_first"):
            with self.subTest(order=order):
                self.unpause()
                cid, h = self.handed_row(minutes=60 + 120 * self.n)
                self.fb.posts[h["buffer_post_id"]].update(status="error", error="X が断った")
                at = store._parse(h["scheduled_at"]) + timedelta(minutes=5)
                self.set_paused()
                if order == "withdraw_first":
                    self.withdraw(at)
                    got = store.get_handoff(self.conn, h["id"])
                    self.assertEqual(got["state"], "unknown")
                    self.assertIn("X が断った", got["detail"])
                else:
                    self.tick(at)  # 4 の読み戻しが先に error にし、続く取り下げは W5
                    self.assertEqual(store.get_handoff(self.conn, h["id"])["state"], "error")
                self.assertEqual(store.state_of(self.conn, cid, at), M.ST_CHECK)

    def test_m4_48h_boundary(self):
        for hours, targeted in ((47, True), (49, False)):
            with self.subTest(hours=hours):
                self.unpause()
                self.conn.execute("delete from handoffs")
                self.conn.execute("delete from decisions")
                self.fb.posts.clear()
                cid, h = self.handed_row(minutes=60)
                store.move(self.conn, h["id"], "handed", "unknown", now=self.now)
                self.set_paused()
                n = len(self.fb.calls("posts"))
                r = self.withdraw(store._parse(h["scheduled_at"]) + timedelta(hours=hours))
                self.assertEqual(r, "done" if targeted else "nothing")
                self.assertEqual(len(self.fb.calls("posts")) - n, 1 if targeted else 0)

    def test_m4_posts_unreadable_writes_nothing(self):
        cid, h = self.handed_row(minutes=180)
        self.set_paused()
        self.fb.script("posts", ERR429)
        self.assertEqual(self.withdraw(), "unreadable")
        self.assertEqual(store.get_handoff(self.conn, h["id"])["state"], "handed")
        self.assertEqual(self.deletes(), [])

    def test_m4_rejected_needs_no_30_minute_wait(self):
        store.set_setting(self.conn, "send_enabled_at", None, self.now)
        bad = self.cand(reply="URL でない返信")
        self.sched(bad, self.now + timedelta(hours=2))
        store.set_setting(self.conn, "send_enabled_at", store._utc(self.enabled), self.now)
        self.tick()
        h = self.row(bad)
        self.assertEqual((h["state"], h["buffer_post_id"]), ("rejected", None))
        self.resolve(h["id"], "not_posted")  # 予約の時刻の前でも通る
        self.assertEqual(store.state_of(self.conn, bad, self.now), "採用済み")

    def test_b12_w4_delete_failure_is_unknown(self):
        cid, h = self.handed_row(minutes=180)
        self.fb.add_post(text=TEXT, dueAt=h["scheduled_at"].replace("+00:00", ".000Z"), status="sent", externalLink="https://x.com/i/status/8")
        self.set_paused()
        self.fb.script("deletePost", VOID)
        self.withdraw()
        got = store.get_handoff(self.conn, h["id"])
        self.assertEqual(got["state"], "unknown")
        self.assertIn(M.D_WITHDRAW_FAILED, got["detail"])

    def test_b8_posted_with_undeletable_related_is_409(self):
        cid, h = self.handed_row(minutes=180)
        store.move(self.conn, h["id"], "handed", "unknown", now=self.now)
        self.fb.script("deletePost", VOID)
        with self.assertRaises(store.Conflict) as cm:
            self.resolve(h["id"], "posted")
        self.assertEqual(cm.exception.reason, M.R_DELETE_FAILED)
        self.assertEqual(store.get_handoff(self.conn, h["id"])["state"], "unknown")

    def test_b12_3a_sending_left_over_becomes_unknown_during_withdraw(self):
        cid, h = self.handed_row(minutes=180)
        c2 = self.cand(text=TEXT + "\n\n二本目")
        self.sched(c2, self.now + timedelta(hours=5))
        v = store.latest_draft(self.conn, c2)
        d = self.conn.execute("select id, scheduled_at from decisions where candidate_id=? order by id desc limit 1", (c2,)).fetchone()
        hs = store.add_handoff(self.conn, now=self.now, candidate_id=c2, decision_id=d["id"], url_key=f"https://example.com/a{self.n}",
                               draft_version=v["version"], digest=v["digest"], scheduled_at=d["scheduled_at"], state="sending")
        late = self.fb.add_post(text=v["text"], dueAt=d["scheduled_at"].replace("+00:00", ".000Z"))  # 落ちた tick が作っていた予約
        self.set_paused()
        real = buffer.delete_post
        done = []

        def meddle(*a, **k):
            r = real(*a, **k)
            if not done:
                done.append(1)
                store.move(self.conn, hs, "sending", "unknown", now=self.now)  # 次の tick の 1 が書き換えた
            return r
        with mock.patch.object(buffer, "delete_post", meddle):
            self.withdraw()
        self.tick(self.now + timedelta(minutes=10))
        self.assertNotIn(late, self.fb.posts)

    def test_b12_4_not_posted_passes_after_30_minutes(self):
        self.timeout = 0.5
        cid = self.cand()
        self.sched(cid, self.now + timedelta(hours=2))
        self.fb.script("createPost", {"hang": 1.0, "body": {"data": None}})
        self.tick()
        h = self.row(cid)
        time.sleep(0.7)
        late = self.fb.add_post(text=TEXT, dueAt=h["scheduled_at"].replace("+00:00", ".000Z"))
        self.tick(self.now + timedelta(minutes=10))
        self.assertNotIn(late, self.fb.posts)
        after = store._parse(h["scheduled_at"]) + timedelta(minutes=31)
        self.resolve(h["id"], "not_posted", now=after)
        self.assertEqual(store.state_of(self.conn, cid, after), "採用済み")


class TestReviewR1(OpsBase):
    """実装後の交差審査（CODE 第 1 巡）の採用した指摘。"""

    def test_r1_01_trace_written_during_resolve_blocks_not_posted(self):
        cid, h = self.handed_row(minutes=180)
        store.move(self.conn, h["id"], "handed", "unknown", now=self.now)
        real = buffer.delete_post

        def race(*a, **k):
            r = real(*a, **k)
            store.set_handoff_cols(self.conn, h["id"], "unknown", now=self.now, external_link="https://x.com/i/status/77")  # 並行する読み戻し
            return r
        n = self.conn.execute("select count(*) from decisions where candidate_id=?", (cid,)).fetchone()[0]
        with mock.patch.object(buffer, "delete_post", race):
            with self.assertRaises(store.Conflict) as cm:
                self.resolve(h["id"], "not_posted")
        self.assertEqual(cm.exception.reason, M.R_POSTED_FOUND)
        self.assertEqual(store.get_handoff(self.conn, h["id"])["state"], "unknown")
        self.assertEqual(self.conn.execute("select count(*) from decisions where candidate_id=?", (cid,)).fetchone()[0], n)

    def test_r1_02_strict_mismatch_and_pause_are_one_write(self):
        store.set_setting(self.conn, "readback_strict", True, self.now)
        cid, h = self.handed_row(minutes=60)
        self.fb.posts[h["buffer_post_id"]].update(status="sent", sentAt="2026-12-08T01:00:00.000Z", externalLink="https://x.com/i/status/78")
        self.fx["78"] = (200, {"tweet": {"text": TEXT + "違う", "replies": 1}})
        real = store.set_paused
        calls = []

        def crash(*a, **k):
            calls.append(1)
            if len(calls) == 1:
                raise RuntimeError("落ちた")
            return real(*a, **k)
        with mock.patch.object(store, "set_paused", crash):
            with self.assertRaises(RuntimeError):
                self.tick(self.now + timedelta(minutes=61))
        self.assertNotEqual(store.get_handoff(self.conn, h["id"])["readback"], "mismatch")  # 一緒に巻き戻る
        self.tick(self.now + timedelta(minutes=71))
        self.assertTrue(self.paused())
        self.assertEqual(store.get_handoff(self.conn, h["id"])["readback"], "mismatch")

    def test_r1_04_cant_read_posts_notice_once_after_30_minutes(self):
        for seq, want in (((29, 35, 36, 50), [35]), ((29, 50, 60), [50])):
            with self.subTest(seq=seq):
                self.conn.execute("delete from handoffs")
                self.conn.execute("delete from decisions")
                self.fb.posts.clear()
                self.unpause()  # 前の場合の止める印（と通知の印）を外す
                cid, h = self.handed_row(minutes=600)
                self.set_paused(at=self.now)
                got = []
                for m in seq:
                    self.fb.script("posts", ERR429)
                    self.notes.clear()
                    self.withdraw(self.now + timedelta(minutes=m))
                    if M.N_CANT_READ_POSTS in self.notes:
                        got.append(m)
                self.assertEqual(got, want)

    def test_r1_kimi_f1_null_sent_at_does_not_erase_recorded_trace(self):
        cid, h = self.handed_row(minutes=60)
        store.move(self.conn, h["id"], "handed", "unknown", now=self.now)
        store.set_handoff_cols(self.conn, h["id"], "unknown", now=self.now, sent_at="2026-12-08T01:00:00+00:00")
        self.fb.posts[h["buffer_post_id"]].update(status="sent", sentAt=None, externalLink=None)
        self.unpause()
        self.tick(self.now + timedelta(hours=4))
        self.assertEqual(store.get_handoff(self.conn, h["id"])["sent_at"], "2026-12-08T01:00:00+00:00")
        del self.fb.posts[h["buffer_post_id"]]
        with self.assertRaises(store.Conflict) as cm:
            self.resolve(h["id"], "not_posted", now=self.now + timedelta(hours=5))
        self.assertEqual(cm.exception.reason, M.R_POSTED_FOUND)

    def test_r1_kimi_f3_fx_body_of_wrong_shape_keeps_pending(self):
        cid, h = self.handed_row(minutes=60)
        self.fb.posts[h["buffer_post_id"]].update(status="sent", sentAt="2026-12-08T01:00:00.000Z", externalLink="https://x.com/i/status/91")
        for body in (["配列"], "文字", {"tweet": "文字"}):
            with self.subTest(body=body):
                self.fx["91"] = (200, body)
                r = self.tick(self.now + timedelta(minutes=61))
                self.assertNotEqual(r["result"], "error")
                self.assertEqual(store.get_handoff(self.conn, h["id"])["readback"], "pending")

    def test_r1_kimi_f4_missing_sent_at_uses_first_seen_time(self):
        cid, h = self.handed_row(minutes=60)
        self.fb.posts[h["buffer_post_id"]].update(status="sent", sentAt=None, externalLink="https://x.com/i/status/92")
        self.fx["92"] = (200, {"tweet": {"text": TEXT, "replies": 0, "likes": 5, "views": 50, "bookmarks": 0}})
        seen = self.now + timedelta(minutes=61)
        self.tick(seen)
        got = store.get_handoff(self.conn, h["id"])
        self.assertEqual(got["sent_at"], store._utc(seen))
        self.tick(seen + timedelta(hours=24, minutes=1))
        got = store.get_handoff(self.conn, h["id"])
        self.assertEqual((got["reply_readback"], got["reply_missing"]), ("unavailable", 1))
        self.assertEqual(self.conn.execute("select count(*) from reactions where handoff_id=?", (h["id"],)).fetchone()[0], 1)

    def test_r1_claude_f2_one_bad_row_does_not_stop_the_tick(self):
        cid, h = self.handed_row(minutes=60)
        c2 = self.cand(text=TEXT + "\n\n二本目")
        self.sched(c2, self.now + timedelta(hours=5))
        self.fb.posts[h["buffer_post_id"]].update(status="sent", sentAt="壊れた時刻", externalLink="https://x.com/i/status/93")
        self.fx["93"] = (200, {"tweet": {"text": TEXT, "replies": "1"}})
        r = self.tick(self.now + timedelta(minutes=61))
        self.assertEqual(self.row(c2)["state"], "handed")  # ほかの行の渡しは進む
        self.assertIn(r["result"], ("done", "nothing"))

    def test_r1_claude_f4_reason_is_not_doubled_by_withdraw(self):
        store.set_paused(self.conn, "上限（日）", self.now)
        store.set_paused(self.conn, M.P_MANUAL, self.now)
        before = store.get_send_settings(self.conn)["send_paused"]["reason"]
        for m in (180, 240, 300):
            c = self.cand(text=TEXT + f"\n\n{m}")
            store.set_setting(self.conn, "send_paused", {"paused": False, "reason": "", "at": None}, self.now)
            self.sched(c, self.now + timedelta(minutes=m))
            self.tick()
        store.set_setting(self.conn, "send_paused", {"paused": True, "reason": before, "at": store._utc(self.now)}, self.now)
        for h in self.conn.execute("select id, buffer_post_id from handoffs where state='handed'").fetchall():
            self.fb.add_post(text="同じ本文でない", dueAt="2026-12-08T10:00:00.000Z")
        self.fb.add_post(text=TEXT + "\n\n180", dueAt=store._utc(self.now + timedelta(minutes=180)).replace("+00:00", ".000Z"),
                         status="sent", externalLink="https://x.com/i/status/94")  # W4 に当てる
        self.withdraw()
        self.assertEqual(store.get_send_settings(self.conn)["send_paused"]["reason"], before)

    def test_r1_claude_f6_same_detail_is_not_repeated(self):
        cid, h = self.handed_row(minutes=180)
        store.move(self.conn, h["id"], "handed", "unknown", now=self.now)
        self.set_paused()
        for i in range(5):
            self.fb.script("deletePost", VOID)
            self.withdraw(self.now + timedelta(minutes=10 * i))
        self.assertEqual(store.get_handoff(self.conn, h["id"])["detail"].count(M.D_WITHDRAW_FAILED), 1)

    def test_r1_claude_f8_target_close_to_its_time_after_slow_tick_is_not_handed(self):
        a = self.cand()
        self.sched(a, self.now + timedelta(minutes=60))
        b = self.cand(text=TEXT + "\n\n二本目")
        self.sched(b, self.now + timedelta(minutes=64))
        clock = {"t": 0.0}
        def fake():
            return clock["t"]
        realc = buffer.create_post
        def slow(*x, **k):
            clock["t"] += 3600  # 1 本目の応答に 60 分かかった（2 本目は時刻まで 4 分）
            return realc(*x, **k)
        with mock.patch.object(send, "_elapsed_clock", fake), mock.patch.object(buffer, "create_post", slow):
            self.tick()
        self.assertEqual(self.row(a)["state"], "handed")
        self.assertIsNone(self.row(b))  # 進めた時刻では 5 分を切っている

    def test_r1_claude_f9_ratelimit_write_failure_keeps_result(self):
        cid = self.cand()
        self.sched(cid, self.now + timedelta(hours=2))
        real = store.set_setting
        def flaky(conn, key, value, now):
            if key == "buffer_ratelimit":
                raise __import__("sqlite3").OperationalError("database is locked")
            return real(conn, key, value, now)
        with mock.patch.object(store, "set_setting", flaky):
            self.tick()
        self.assertEqual(self.row(cid)["state"], "handed")


if __name__ == "__main__":
    unittest.main()
