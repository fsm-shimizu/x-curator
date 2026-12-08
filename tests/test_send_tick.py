"""SPEC_stage3 3.2（send --tick）・3.4.3（読み戻し）・3.4.4（時刻切れ）の試験。B1・B2・B3・B5・B6・B7・B10・B11・B13・B15・B16・B17・B25。

Buffer は偽の Buffer（tests/fakebuffer.py。127.0.0.1 の HTTP の試験サーバー）、fxTwitter は辞書を引く関数に差し替える。
"""
import json
import os
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock
from zoneinfo import ZoneInfo

from fakebuffer import FakeBuffer
from x_curator import buffer, send, store
from x_curator import messages as M

JST = ZoneInfo("Asia/Tokyo")
KEY = "TEST-KEY-MARK-7f3a"
TEXT = "要旨の 1 行。\n\n意見。\n\n▼ 要点\n・作業時間は 608 秒から 865 秒"


def jst(s):
    return datetime.fromisoformat(s).replace(tzinfo=JST)


def inp_of(variables):
    """createPost の入力（変数の名前に依らず、text を持つ dict）。"""
    return variables if "text" in variables else next(v for v in variables.values() if isinstance(v, dict) and "text" in v)


class TickBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name) / "data"
        self.dir.mkdir()
        self.conn = store.open_db(self.dir / "state.sqlite")
        self.now = jst("2026-12-08T09:00")
        self.enabled = self.now - timedelta(days=1)
        store.set_setting(self.conn, "send_enabled_at", store._utc(self.enabled), self.now)
        self.fb = FakeBuffer().__enter__()
        self.key_path = Path(self.tmp.name) / "buffer.env"
        self.key_path.write_text(f"BUFFER_API_KEY={KEY}\n")
        os.chmod(self.key_path, 0o600)
        (self.dir / "buffer.json").write_text(json.dumps({"organization_id": self.fb.organization_id,
                                                          "channel_id": self.fb.channel_id}))
        self.notes = []
        self.fx = {}
        self.timeout = 3
        self.n = 0

    def tearDown(self):
        self.fb.__exit__(None, None, None)
        self.conn.close()
        self.tmp.cleanup()

    def call_buffer(self, q, v, *, key):
        return buffer.call(q, v, endpoint=self.fb.url, key=key, transport=buffer.urllib_transport, timeout=self.timeout)

    def fetch_fx(self, sid):
        r = self.fx.get(sid, (404, {"code": 404, "message": "NOT_FOUND", "tweet": None}))
        if isinstance(r, Exception):
            raise r
        return r

    def tick(self, now=None, **kw):
        kw.setdefault("send_lock_wait_s", 1)
        return send.tick(data_dir=self.dir, now=now or self.now, call_buffer=self.call_buffer, fetch_fx=self.fetch_fx,
                         notifier=self.notes.append, key_path=self.key_path, **kw)

    def cand(self, text=TEXT, reply=None):
        self.n += 1
        url = f"https://example.com/a{self.n}"
        store.add_article(self.conn, {"source_url": url, "title": "題", "source_id": "hn", "score": 300,
                                      "published_at": "2026-12-06T00:00:00+00:00", "excerpt": "", "content_len": None},
                          run_id=1, url_key=url)
        cid = store.add_candidates(self.conn, "2026-12-08", [{"url_key": url, "area": "開発", "rank": self.n}], run_id=1)[0]
        store.set_body(self.conn, self.dir, cid, "ok", None, "body")
        store.add_llm_draft(self.conn, self.dir, cid, text, reply or url, [])
        return cid

    def sched(self, cid, when, now=None):
        v = store.latest_draft(self.conn, cid)
        store.schedule(self.conn, cid, v["version"], v["text"], v["reply"], when.astimezone(JST).strftime("%Y-%m-%dT%H:%M"),
                       0, now or self.now)

    def row(self, cid):
        return store.latest_handoff(self.conn, cid)

    def paused(self):
        return store.get_send_settings(self.conn)["send_paused"]["paused"]

    def creates(self):
        return self.fb.calls("createPost")

    def handed_row(self, minutes=120):
        cid = self.cand()
        self.sched(cid, self.now + timedelta(minutes=minutes))
        self.tick()
        h = self.row(cid)
        self.assertEqual(h["state"], "handed")
        return cid, h


class TestHand(TickBase):
    def test_b1_hands_within_24h_once(self):
        ids = [self.cand() for _ in range(4)]
        for i, cid in enumerate(ids[:3]):
            self.sched(cid, self.now + timedelta(hours=2 + i))
        self.sched(ids[3], self.now + timedelta(hours=25))
        r = self.tick()
        self.assertEqual(r["result"], "done")
        self.assertEqual([self.row(c)["state"] if self.row(c) else None for c in ids], ["handed"] * 3 + [None])
        inp = inp_of(self.creates()[0]["variables"])
        want = json.loads((Path(__file__).parent / "fixtures/buffer/create-input.json").read_text())
        self.assertEqual(set(inp), set(want))
        self.assertEqual((inp["mode"], inp["schedulingType"], inp["assets"], inp["needsApproval"]),
                         ("customScheduled", "automatic", [], False))
        self.assertEqual([t["assets"] for t in inp["metadata"]["twitter"]["thread"]], [[], []])
        self.assertEqual(len(self.creates()), 3)
        self.tick()
        self.assertEqual(len(self.creates()), 3)

    def test_b3_dry_run_and_disabled_and_update(self):
        cid = self.cand()
        self.sched(cid, self.now + timedelta(hours=3), now=self.enabled - timedelta(hours=1))  # 有効にする前の予約
        self.tick()
        self.assertEqual(self.creates(), [])
        self.assertEqual(store.state_of(self.conn, cid, self.now), M.ST_DRY_RUN)
        self.sched(cid, self.now + timedelta(hours=4))  # 予約を更新すると出す対象になる
        self.tick()
        self.assertEqual(self.row(cid)["state"], "handed")
        store.set_setting(self.conn, "send_enabled_at", None, self.now)
        other = self.cand()
        self.sched(other, self.now + timedelta(hours=5))
        self.assertEqual(self.tick()["result"], "disabled")
        self.assertIsNone(self.row(other))

    def test_b5_update_between_select_and_confirm(self):
        cid = self.cand()
        self.sched(cid, self.now + timedelta(hours=2))
        real = send._targets
        done = []

        def targets(conn, now, limit=send.MAX_PER_TICK):
            out = real(conn, now, limit)
            if not done and limit:
                done.append(1)
                v = store.latest_draft(self.conn, cid)
                store.schedule(self.conn, cid, v["version"], v["text"] + "\n\n直した", v["reply"],
                               (self.now + timedelta(hours=3)).astimezone(JST).strftime("%Y-%m-%dT%H:%M"), 0, self.now)
            return out
        with mock.patch.object(send, "_targets", targets):
            self.tick()
        self.assertEqual(self.creates(), [])
        self.tick()
        self.assertEqual(len(self.creates()), 1)
        self.assertTrue(inp_of(self.creates()[0]["variables"])["text"].endswith("直した"))
        self.assertEqual(self.row(cid)["digest"], store.latest_draft(self.conn, cid)["digest"])

    def test_b6_crash_after_create_post(self):
        cid = self.cand()
        self.sched(cid, self.now + timedelta(hours=2))
        real = buffer.create_post

        def boom(*a, **k):
            real(*a, **k)
            raise RuntimeError("落ちた")
        with mock.patch.object(buffer, "create_post", boom):
            with self.assertRaises(RuntimeError):
                self.tick()
        self.assertEqual(self.row(cid)["state"], "sending")
        self.tick(self.now + timedelta(minutes=10))
        self.assertEqual(self.row(cid)["state"], "unknown")
        self.assertTrue(self.paused())
        self.assertEqual(len(self.creates()), 1)

    def _b2(self, use_lock):
        cid = self.cand()
        self.sched(cid, self.now + timedelta(hours=2))
        gate = self.fb.gate("createPost")
        out = {}
        t = threading.Thread(target=lambda: out.setdefault("r", self.tick(use_tick_lock=use_lock)))
        t.start()
        for _ in range(200):
            if self.creates():
                break
            time.sleep(0.02)
        self.assertEqual(self.row(cid)["state"], "sending")
        r2 = self.tick(use_tick_lock=use_lock)
        state_during = self.row(cid)["state"]
        gate.set()
        t.join(10)
        return cid, r2, state_during

    def test_b2_tick_lock(self):
        cid, r2, during = self._b2(True)
        self.assertEqual(r2["result"], "locked")  # 2 つ目は排他を取れずに何もせず終わる
        self.assertEqual(during, "sending")
        self.assertEqual(self.row(cid)["state"], "handed")
        self.assertEqual(len(self.creates()), 1)

    def test_b2_control_without_tick_lock(self):
        """対照：tick.lock を取らない版では 2 つ目が locked で終わらない（B2 の試験の locked が tick.lock を見ていることの確かめ）。
        sending の行の後始末は send.lock の中に移した（「今すぐ投稿」も send.lock の中で sending を作るため。2026-12-03）ので、
        tick.lock が無くても 1 つ目の sending には触れない。"""
        cid, r2, during = self._b2(False)
        self.assertNotEqual(r2["result"], "locked")
        self.assertEqual(during, "sending")


class TestCreatePostResults(TickBase):
    def one(self):
        cid = self.cand()
        self.sched(cid, self.now + timedelta(hours=2, minutes=self.n))
        return cid

    def test_b7_unknown_rejected_and_stop(self):
        cases = [("UnexpectedError", "unknown"), ("RestProxyError", "unknown"), ("InvalidInputError", "rejected")]
        for typ, want in cases:
            with self.subTest(typ=typ):
                store.set_setting(self.conn, "send_paused", {"paused": False, "reason": "", "at": None}, self.now)
                cid = self.one()
                self.fb.script("createPost", {"body": {"data": {"createPost": {"__typename": typ, "message": "だめ"}}}})
                self.tick()
                self.assertEqual(self.row(cid)["state"], want)
                self.assertTrue(self.paused())
                other = self.one()
                n = len(self.creates())
                self.tick()
                self.assertEqual(len(self.creates()), n)
                self.assertIsNone(self.row(other))
                store.decide(self.conn, other, 1, "unschedule", self.now)  # 次の subTest の対象に混ざらないよう外す

    def test_b7_timeout_is_unknown(self):
        self.timeout = 0.5
        cid = self.one()
        self.fb.script("createPost", {"hang": 1.5, "body": {"data": None}})
        self.tick()
        self.assertEqual(self.row(cid)["state"], "unknown")
        self.assertTrue(self.paused())

    def test_b7_429_retries_next_tick(self):
        cid = self.one()
        self.fb.script("createPost", {"http": 429, "body": {"errors": [{"message": "x", "extensions": {"code": "RATE_LIMIT_EXCEEDED"}}]}})
        r = self.tick()
        self.assertEqual(r["result"], "retry")
        h = self.row(cid)
        self.assertEqual((h["state"], h["why"]), ("withdrawn", "retry"))
        self.assertFalse(self.paused())
        self.tick()
        self.assertEqual(self.row(cid)["state"], "handed")
        self.assertEqual(len(self.creates()), 2)

    def test_b7_response_differs_is_unknown_with_id(self):
        def changed(field):
            def f(fb, req):
                inp = inp_of(req["variables"])
                pid = fb.add_post(text=inp["text"], dueAt=inp["dueAt"], status="scheduled",
                                  thread=[t["text"] for t in inp["metadata"]["twitter"]["thread"]])
                post = dict(fb.posts[pid])
                if field == "dueAt":
                    post["dueAt"] = "2026-12-20T00:00:00.000Z"
                elif field == "status":
                    post["status"] = "draft"
                elif field == "text":
                    post["text"] = post["text"] + "x"
                elif field == "reply":
                    post["thread"] = [post["thread"][0], "https://example.com/other"]
                body_post = {k: post.get(k) for k in ("id", "status", "dueAt", "sentAt", "externalLink", "text")}
                body_post["error"] = None
                body_post["metadata"] = {"threadCount": 2, "thread": [{"text": t} for t in post["thread"]]}
                return {"body": {"data": {"createPost": {"__typename": "PostActionSuccess", "post": body_post}}}}
            return f
        for field in ("dueAt", "status", "text", "reply"):
            with self.subTest(field=field):
                store.set_setting(self.conn, "send_paused", {"paused": False, "reason": "", "at": None}, self.now)
                cid = self.one()
                self.fb.script("createPost", changed(field))
                self.tick()
                h = self.row(cid)
                self.assertEqual(h["state"], "unknown")
                self.assertTrue(h["buffer_post_id"])
                self.assertTrue(self.paused())

    def test_b25_reply_check_rejects_without_stopping(self):
        store.set_setting(self.conn, "send_enabled_at", None, self.now)
        bad = self.cand(reply="返信が URL でない")
        self.sched(bad, self.now + timedelta(hours=2))  # 段階 1 の検査で入った版
        store.set_setting(self.conn, "send_enabled_at", store._utc(self.enabled), self.now)
        good = self.cand()
        self.sched(good, self.now + timedelta(hours=3))
        self.tick()
        self.assertEqual(self.row(bad)["state"], "rejected")
        self.assertEqual(self.row(good)["state"], "handed")
        self.assertFalse(self.paused())
        self.assertTrue(any("受け付け" in n for n in self.notes))

    def test_b25_tick_time_limit(self):
        cid = self.one()
        self.timeout = 10
        self.fb.script("createPost", {"hang": 3, "body": {"data": None}})
        r = self.tick(time_limit_s=0.5)
        self.assertEqual(r["result"], "timeout")
        self.assertEqual(self.row(cid)["state"], "sending")
        time.sleep(3)
        self.tick(self.now + timedelta(minutes=10))
        self.assertEqual(self.row(cid)["state"], "unknown")
        self.assertTrue(self.paused())


class TestNoCaps(TickBase):
    """日と月の投稿の上限は外した（2026-12-03 13:33 清水さん「投稿数の上限を撤廃」）。"""

    def test_many_in_a_day_still_hand_and_do_not_pause(self):
        day = self.now.replace(hour=0)
        for i in range(12):
            store.add_handoff(self.conn, now=self.now, candidate_id=0, decision_id=10000 + i, url_key=f"live{i}",
                              draft_version=1, digest="d", scheduled_at=store._utc(day + timedelta(hours=10, minutes=i)),
                              state="handed", buffer_post_id=f"x{i}")
        for h in (16, 17, 18, 19, 20):
            self.fb.add_post(text=f"手 {h}", dueAt=store._utc(day + timedelta(hours=h)))
        cid = self.cand()
        self.sched(cid, day + timedelta(hours=15))
        self.tick()
        self.assertEqual(self.row(cid)["state"], "handed")
        self.assertFalse(self.paused())


class TestExpire(TickBase):
    def test_b11_expired_once_even_when_paused(self):
        for paused in (False, True):
            with self.subTest(paused=paused):
                store.set_setting(self.conn, "send_paused", {"paused": paused, "reason": "x", "at": None}, self.now)
                cid = self.cand()
                self.sched(cid, self.now + timedelta(minutes=4), now=self.now - timedelta(hours=1))
                self.notes.clear()
                self.tick()
                self.assertEqual(self.row(cid)["state"], "expired")
                self.assertEqual(self.notes.count(M.N_EXPIRED), 1)
                self.tick()
                n = self.conn.execute("select count(*) from handoffs where candidate_id=? and state='expired'", (cid,)).fetchone()[0]
                self.assertEqual(n, 1)
                self.assertEqual(self.creates(), [])
                v = store.latest_draft(self.conn, cid)
                self.assertIn("schedule", store.actions_of(self.conn, cid, self.now))


class TestReadback(TickBase):
    def sent(self, h, link="https://x.com/1614776054866120705/status/2127948870466347045"):
        p = self.fb.posts[h["buffer_post_id"]]
        p.update(status="sent", sentAt=store._utc(store._parse(h["scheduled_at"])), externalLink=link)
        return send._status_id(link)

    def at(self, h, minutes):
        return store._parse(h["scheduled_at"]) + timedelta(minutes=minutes)

    def test_b13_match_and_reply(self):
        cid, h = self.handed_row()
        sid = self.sent(h)
        self.fx[sid] = (200, {"code": 200, "tweet": {"text": TEXT, "replies": 1, "likes": 1, "views": 9, "bookmarks": 0}})
        self.tick(self.at(h, 1))
        r = self.row(cid)
        self.assertEqual((r["state"], r["readback"], r["reply_readback"]), ("sent", "match", "unavailable"))
        self.assertTrue(r["external_link"].endswith(sid))

    def test_b13_mismatch_strict_and_not(self):
        for strict in (False, True):
            with self.subTest(strict=strict):
                store.set_setting(self.conn, "readback_strict", strict, self.now)
                store.set_setting(self.conn, "send_paused", {"paused": False, "reason": "", "at": None}, self.now)
                cid, h = self.handed_row(minutes=120 + 60 * self.n)
                sid = self.sent(h, link=f"https://x.com/i/status/9{self.n}")
                self.fx[sid] = (200, {"code": 200, "tweet": {"text": TEXT.replace("▼", "▽"), "replies": 1}})
                self.notes.clear()
                self.tick(self.at(h, 1))
                r = self.row(cid)
                self.assertEqual(r["readback"], "mismatch")
                self.assertEqual(self.paused(), strict)
                if not strict:
                    self.assertEqual(self.notes.count(M.N_MISMATCH), 1)
                    self.tick(self.at(h, 11))
                    self.assertEqual(self.notes.count(M.N_MISMATCH), 1)

    def test_b13_reply_zero_then_24h(self):
        cid, h = self.handed_row()
        sid = self.sent(h)
        self.fx[sid] = (200, {"code": 200, "tweet": {"text": TEXT, "replies": 0}})
        self.tick(self.at(h, 1))
        self.assertEqual(self.row(cid)["reply_readback"], "pending")
        self.assertFalse(self.paused())
        self.tick(self.at(h, 24 * 60 + 1))
        r = self.row(cid)
        self.assertEqual((r["reply_readback"], r["reply_missing"]), ("unavailable", 1))
        self.assertEqual(self.notes.count(M.N_REPLY_MISSING), 1)

    def test_b13_fx_500_then_unavailable(self):
        cid, h = self.handed_row()
        sid = self.sent(h)
        self.fx[sid] = (500, None)
        self.tick(self.at(h, 1))
        self.assertEqual(self.row(cid)["readback"], "pending")
        self.tick(self.at(h, 24 * 60 + 1))
        r = self.row(cid)
        self.assertEqual((r["readback"], r["reply_readback"], r["reply_missing"]), ("unavailable", "unavailable", 0))

    def test_b13_delay_noticed_once_then_sent(self):
        cid, h = self.handed_row()
        self.tick(self.at(h, 31))
        self.tick(self.at(h, 41))
        self.assertEqual(self.notes.count(M.N_DELAY), 1)
        self.assertFalse(self.paused())
        self.assertEqual(self.row(cid)["state"], "handed")
        self.sent(h)
        self.tick(self.at(h, 4 * 60))
        self.assertEqual(self.row(cid)["state"], "sent")

    def test_b13_error_draft_not_found(self):
        for kind in ("error", "draft", "not_found"):
            with self.subTest(kind=kind):
                store.set_setting(self.conn, "send_paused", {"paused": False, "reason": "", "at": None}, self.now)
                cid, h = self.handed_row(minutes=120 + 60 * self.n)
                if kind == "not_found":
                    del self.fb.posts[h["buffer_post_id"]]
                else:
                    self.fb.posts[h["buffer_post_id"]].update(status=kind, error="失敗" if kind == "error" else None)
                self.tick(self.at(h, 1))
                self.assertEqual(self.row(cid)["state"], {"error": "error"}.get(kind, "unknown"))
                self.assertTrue(self.paused())

    def test_b13_unreadable_noticed_after_60_min(self):
        cid, h = self.handed_row()
        for m in (1, 61):
            self.fb.script("post", {"http": 429, "body": {"errors": [{"message": "x", "extensions": {"code": "RATE_LIMIT_EXCEEDED"}}]}})
            self.tick(self.at(h, m))
        self.assertEqual(self.row(cid)["state"], "handed")
        self.assertEqual(self.notes.count(M.N_UNREAD), 1)

    def test_b17_reactions_once_per_point(self):
        cid, h = self.handed_row()
        sid = self.sent(h)
        self.fx[sid] = (200, {"code": 200, "tweet": {"text": TEXT, "replies": 1, "likes": 3, "views": 40, "bookmarks": 1}})
        self.tick(self.at(h, 1))
        hid = self.row(cid)["id"]
        for m in (24 * 60 + 1, 24 * 60 + 11, 7 * 24 * 60 + 1, 7 * 24 * 60 + 11):
            self.tick(self.at(h, m))
        rows = self.conn.execute("select kind, likes, ok from reactions where handoff_id=? order by id", (hid,)).fetchall()
        self.assertEqual([(r["kind"], r["likes"], r["ok"]) for r in rows], [("24h", 3, 1), ("7d", 3, 1)])


class TestRateLimit(TickBase):
    def test_b16_posts_429_or_low_window_does_not_hand(self):
        for case in ("429", "code", "19"):
            with self.subTest(case=case):
                cid = self.cand()
                self.sched(cid, self.now + timedelta(hours=2 + self.n))
                if case == "429":
                    self.fb.script("posts", {"http": 429, "body": {"errors": [{"message": "x", "extensions": {"code": "RATE_LIMIT_EXCEEDED"}}]}})
                elif case == "code":
                    self.fb.script("posts", {"body": {"data": None, "errors": [{"message": "x", "extensions": {"code": "RATE_LIMIT_EXCEEDED"}}]}})
                else:
                    self.fb.ratelimit = ['"15m"; r=19; t=900', '"24h"; r=500; t=100', '"30d"; r=900; t=100']
                self.tick()
                self.assertIsNone(self.row(cid))
                self.assertFalse(self.paused())
        self.fb.ratelimit = ['"15m"; r=20; t=900', '"24h"; r=500; t=100', '"30d"; r=900; t=100']
        self.tick()
        self.assertEqual(self.conn.execute("select count(*) from handoffs where state='handed'").fetchone()[0], 3)

    def test_b16_unknown_rows_not_read_when_30d_low(self):
        cid, h = self.handed_row()
        store.move(self.conn, h["id"], "handed", "unknown", now=self.now)
        store.set_setting(self.conn, "send_paused", {"paused": False, "reason": "", "at": None}, self.now)
        store.set_setting(self.conn, "buffer_ratelimit", {"at": store._utc(self.now), "windows": {"30d": {"remaining": 299, "reset_s": 1}}}, self.now)
        n = len(self.fb.calls("post"))
        self.tick(self.now + timedelta(minutes=10))
        self.assertEqual(len(self.fb.calls("post")), n)
        self.conn.execute("delete from settings where key='buffer_ratelimit'")
        self.tick(self.now + timedelta(minutes=20))
        self.assertEqual(len(self.fb.calls("post")), n + 1)

    def test_b16_delayed_row_read_every_3h(self):
        cid, h = self.handed_row()
        t = store._parse(h["scheduled_at"])
        n = len(self.fb.calls("post"))
        for m in (40, 50, 60, 40 + 180):
            self.tick(t + timedelta(minutes=m))
        self.assertEqual(len(self.fb.calls("post")) - n, 2)  # 40 分と 220 分


class TestKey(TickBase):
    def files_without_key(self):
        for p in Path(self.tmp.name).rglob("*"):
            if p.is_file() and p != self.key_path:
                self.assertNotIn(KEY.encode(), p.read_bytes(), str(p))
        self.assertFalse(any(KEY in n for n in self.notes))
        for r in self.conn.execute("select detail from handoffs"):
            self.assertNotIn(KEY, r["detail"] or "")

    def test_b15_missing_and_644(self):
        for case in ("missing", "644"):
            with self.subTest(case=case):
                store.set_setting(self.conn, "send_paused", {"paused": False, "reason": "", "at": None}, self.now)
                cid = self.cand()
                self.sched(cid, self.now + timedelta(hours=2 + self.n))
                if case == "missing":
                    self.key_path.unlink()
                else:
                    self.key_path.write_text(f"BUFFER_API_KEY={KEY}\n")
                    os.chmod(self.key_path, 0o644)
                self.notes.clear()
                self.tick()
                self.assertIsNone(self.row(cid))
                self.assertTrue(self.paused())
                self.assertTrue(any(M.P_NO_SETTINGS in n for n in self.notes))
                self.files_without_key()

    def test_b15_unauthorized_200_and_401(self):
        for http, code in ((200, "UNAUTHORIZED"), (401, "UNAUTHENTICATED")):
            with self.subTest(http=http):
                store.set_setting(self.conn, "send_paused", {"paused": False, "reason": "", "at": None}, self.now)
                cid = self.cand()
                self.sched(cid, self.now + timedelta(hours=2 + self.n))
                self.fb.script("posts", {"http": http, "body": {"data": None, "errors": [{"message": "Not authorized", "extensions": {"code": code}}]}})
                self.notes.clear()
                self.tick()
                self.assertIsNone(self.row(cid))
                self.assertTrue(self.paused())
                self.assertTrue(any(M.P_BAD_KEY in n for n in self.notes))
                self.files_without_key()


class TestReadbackNormalize(TickBase):
    """K4（2026-12-02 Task 12）：fxTwitter の text は本文の URL を http(s):// 付きの元の形で返すので、URL の頭と末尾の / をそろえて比べる。"""

    def test_bare_domain_and_scheme_match(self):
        body = "要旨。claude.ai と https://draft.co.jp/ を書いた。\n\n▼ 要点\n・&記号"
        cid = self.cand(text=body)
        self.sched(cid, self.now + timedelta(minutes=60))
        self.tick()
        h = self.row(cid)
        self.fb.posts[h["buffer_post_id"]].update(status="sent", sentAt="2026-12-08T01:00:00.000Z", externalLink="https://x.com/i/status/95")
        self.fx["95"] = (200, {"tweet": {"text": "要旨。http://claude.ai と https://draft.co.jp を書いた。\n\n▼ 要点\n・&記号", "replies": 1}})
        self.tick(self.now + timedelta(minutes=61))
        self.assertEqual(self.row(cid)["readback"], "match")

    def test_other_differences_still_mismatch(self):
        self.assertTrue(send.same_readback("a https://x.com/ b", "a x.com b"))
        self.assertFalse(send.same_readback("▼ 要点 claude.ai", "▽ 要点 claude.ai"))
        self.assertFalse(send.same_readback("claude.ai", "claude.com"))
        # X は語の途中のドメインにも頭を付ける（2026-12-06 の handoff 54）
        self.assertTrue(send.same_readback("utm_source=http://chatgpt.com&utm_medium=feed で「http://chatgpt.com / feed」",
                                           "utm_source=chatgpt.com&utm_medium=feed で「chatgpt.com / feed」"))
        self.assertFalse(send.same_readback("utm_source=http://chatgpt.com", "utm_source=chatgpt.co"))



class TestReplyTracking(TickBase):
    def test_reply_url_without_utm_is_handed(self):
        """前に作った下書きの返信に utm_* が残っていても、Buffer へは外して渡す（2026-12-03 清水さん）。"""
        cid = self.cand(reply="https://example.com/z?utm_source=tldr&id=1")
        self.sched(cid, self.now + timedelta(hours=2))
        self.tick()
        self.assertEqual(self.row(cid)["state"], "handed")
        thread = inp_of(self.creates()[0]["variables"])["metadata"]["twitter"]["thread"]
        self.assertEqual(thread[1]["text"], "https://example.com/z?id=1")


if __name__ == "__main__":
    unittest.main()
