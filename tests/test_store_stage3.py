"""SPEC_stage3 3.1（表の定義の版 3）と 3.3・3.4（状態と操作）の store の部分の試験。B9・B3・B14・B24・B26。"""
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from x_curator import messages as M
from x_curator import store

JST = ZoneInfo("Asia/Tokyo")
LIVE = ("sending", "handed", "withdrawing", "sent", "unknown", "error")


def jst(s):
    return datetime.fromisoformat(s).replace(tzinfo=JST)


TEXT = "要旨の 1 行。\n\n意見。\n\n▼ 要点\n・作業時間は 608 秒から 865 秒"
BODY = "The time went from 608 seconds to 865 seconds."


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.conn = store.open_db(self.dir / "state.sqlite")
        self.now = jst("2026-12-08T09:00")

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def cand(self, url="https://example.com/a", day="2026-12-08", text=TEXT):
        store.add_article(self.conn, {"source_url": url, "title": "題 " + url, "source_id": "hn", "score": 300,
                                      "published_at": "2026-12-06T00:00:00+00:00", "excerpt": "", "content_len": None},
                          run_id=1, url_key=url)
        cid = store.add_candidates(self.conn, day, [{"url_key": url, "area": "開発", "rank": 1}], run_id=1)[0]
        store.set_body(self.conn, self.dir, cid, "ok", None, BODY)
        store.add_llm_draft(self.conn, self.dir, cid, text, url, [])
        return cid

    def handoff(self, cid, state, decision_id=None, scheduled_at=None, **cols):
        d = self.conn.execute("select * from decisions where candidate_id=? order by id desc limit 1", (cid,)).fetchone()
        v = store.latest_draft(self.conn, cid)
        url_key = self.conn.execute("select url_key from candidates where id=?", (cid,)).fetchone()["url_key"]
        return store.add_handoff(self.conn, candidate_id=cid, decision_id=decision_id or (d["id"] if d else 0),
                                 url_key=url_key, draft_version=v["version"], digest=v["digest"],
                                 scheduled_at=scheduled_at or (d["scheduled_at"] if d and d["scheduled_at"] else store._utc(self.now)),
                                 state=state, now=self.now, **cols)


class TestSchemaV3(Base):
    def test_b9_second_live_row_for_same_url_key_is_refused(self):
        for first in LIVE:
            with self.subTest(first=first):
                cid = self.cand(url=f"https://example.com/{first}")
                self.handoff(cid, first)
                with self.assertRaises(sqlite3.IntegrityError):
                    self.handoff(cid, "sending")

    def test_b9_second_expired_for_same_decision_is_refused(self):
        cid = self.cand()
        self.handoff(cid, "expired", decision_id=7)
        with self.assertRaises(sqlite3.IntegrityError):
            self.handoff(cid, "expired", decision_id=7)
        self.handoff(cid, "expired", decision_id=8)  # 別の判断なら書ける

    def test_b9_not_live_rows_allow_a_next_row(self):
        for i, first in enumerate(("withdrawn", "expired", "rejected")):
            with self.subTest(first=first):
                cid = self.cand(url=f"https://example.com/n{i}")
                self.handoff(cid, first, decision_id=100 + i)
                self.handoff(cid, "sending", decision_id=200 + i)

    def test_move_changes_only_from_the_expected_state(self):
        cid = self.cand()
        hid = self.handoff(cid, "sending")
        n = self.conn.execute("select count(*) from handoff_events").fetchone()[0]
        self.assertFalse(store.move(self.conn, hid, "handed", "unknown", now=self.now))
        self.assertEqual(store.get_handoff(self.conn, hid)["state"], "sending")
        self.assertEqual(self.conn.execute("select count(*) from handoff_events").fetchone()[0], n)
        self.assertTrue(store.move(self.conn, hid, "sending", "handed", now=self.now, buffer_post_id="p1", detail="渡した"))
        row = store.get_handoff(self.conn, hid)
        self.assertEqual((row["state"], row["buffer_post_id"]), ("handed", "p1"))
        ev = self.conn.execute("select * from handoff_events order by id desc limit 1").fetchone()
        self.assertEqual((ev["handoff_id"], ev["from_state"], ev["to_state"]), (hid, "sending", "handed"))

    def test_move_inside_callers_transaction_rolls_back_with_it(self):
        cid = self.cand()
        hid = self.handoff(cid, "sending")
        self.conn.execute("begin immediate")
        self.assertTrue(store.move(self.conn, hid, "sending", "handed", now=self.now))
        self.conn.execute("rollback")
        self.assertEqual(store.get_handoff(self.conn, hid)["state"], "sending")

    def test_add_handoff_writes_an_event(self):
        cid = self.cand()
        hid = self.handoff(cid, "sending")
        ev = self.conn.execute("select * from handoff_events where handoff_id=?", (hid,)).fetchall()
        self.assertEqual([(e["from_state"], e["to_state"]) for e in ev], [(None, "sending")])

    def test_detail_is_cut_to_500_chars(self):
        cid = self.cand()
        hid = self.handoff(cid, "sending")
        store.move(self.conn, hid, "sending", "unknown", now=self.now, detail="あ" * 600)
        self.assertEqual(len(store.get_handoff(self.conn, hid)["detail"]), 500)

    def test_no_delete_function_for_handoffs(self):
        names = [n for n in dir(store) if not n.startswith("_")]
        self.assertTrue(names)
        # 通知を受ける端末の登録（push_subs）は、端末が通知を切ったときや送り先が消えたときに外す（記事の記録ではない）
        self.assertEqual([n for n in names if ("delete" in n.lower() or "remove" in n.lower()) and n not in ("remove_push_sub", "remove_source")], [])

    def test_v2_record_moves_to_v3_with_backup_and_keeps_rows(self):
        with tempfile.TemporaryDirectory() as t:
            p = Path(t) / "state.sqlite"
            conn = sqlite3.connect(p)
            for v in (1, 2):
                for sql in store.MIGRATIONS[v]:
                    conn.execute(sql)
            conn.execute("insert into settings(key, value, updated_at) values ('slots', '{\"start\": 9, \"end\": 21, \"step\": 3}', 'x')")
            conn.execute("pragma user_version=2")
            conn.commit()
            conn.close()
            conn = store.open_db(p)
            self.assertEqual(conn.execute("pragma user_version").fetchone()[0], store.SCHEMA_VERSION)
            self.assertEqual(store.get_slots(conn)["start"], 9)
            for table in ("handoffs", "handoff_events", "reactions"):
                self.assertEqual(conn.execute(f"select count(*) from {table}").fetchone()[0], 0)
            conn.close()
            backups = list((Path(t) / "backups").glob(f"state-*before-v{store.SCHEMA_VERSION}.sqlite"))
            self.assertEqual(len(backups), 1)
            b = sqlite3.connect(backups[0])
            self.assertEqual(b.execute("pragma user_version").fetchone()[0], 2)
            b.close()

    def test_reactions_unique_per_kind(self):
        cid = self.cand()
        hid = self.handoff(cid, "sent")
        store.add_reaction(self.conn, hid, "24h", {"likes": 1, "views": 2, "bookmarks": 0}, ok=1, now=self.now)
        with self.assertRaises(sqlite3.IntegrityError):
            store.add_reaction(self.conn, hid, "24h", {"likes": 1, "views": 2, "bookmarks": 0}, ok=1, now=self.now)


class TestSendSettings(Base):
    def test_defaults(self):
        s = store.get_send_settings(self.conn)
        self.assertIsNone(s["send_enabled_at"])
        self.assertFalse(s["send_paused"]["paused"])
        self.assertFalse(s["readback_strict"])
        self.assertIsNone(s["buffer_ratelimit"])

    def test_pause_writes_and_second_pause_adds_reason(self):
        store.set_paused(self.conn, "上限", self.now)
        s = store.get_send_settings(self.conn)["send_paused"]
        self.assertTrue(s["paused"])
        self.assertEqual(s["reason"], "上限")
        store.set_paused(self.conn, "手で止めた", self.now + timedelta(minutes=1))
        s = store.get_send_settings(self.conn)["send_paused"]
        self.assertIn("上限", s["reason"])
        self.assertIn("手で止めた", s["reason"])
        self.assertEqual(s["at"], store._utc(self.now + timedelta(minutes=1)))

    def test_pause_inside_callers_transaction(self):
        self.conn.execute("begin immediate")
        store.set_paused(self.conn, "上限", self.now)
        self.conn.execute("rollback")
        self.assertFalse(store.get_send_settings(self.conn)["send_paused"]["paused"])

    def test_set_setting_roundtrip(self):
        store.set_setting(self.conn, "readback_strict", True, self.now)
        store.set_setting(self.conn, "send_enabled_at", store._utc(self.now), self.now)
        s = store.get_send_settings(self.conn)
        self.assertTrue(s["readback_strict"])
        self.assertEqual(s["send_enabled_at"], store._utc(self.now))


class Stage3(Base):
    """出す機能が有効な記録。有効にしたのは now の 1 時間前。"""

    def setUp(self):
        super().setUp()
        self.enabled = self.now - timedelta(hours=1)
        store.set_setting(self.conn, "send_enabled_at", store._utc(self.enabled), self.now)

    def sched(self, cid, when, now=None):
        v = store.latest_draft(self.conn, cid)
        store.schedule(self.conn, cid, v["version"], v["text"], v["reply"], when.strftime("%Y-%m-%dT%H:%M"), 0, now or self.now)
        return self.conn.execute("select * from decisions where candidate_id=? order by id desc limit 1", (cid,)).fetchone()

    def tab_of(self, view, cid):
        return [k for k in ("candidates", "adopted", "scheduled", "posted", "none") if any(i["id"] == cid for i in view[k])]

    def item(self, view, cid):
        return next(i for k in ("candidates", "adopted", "scheduled", "posted", "none") for i in view[k] if i["id"] == cid)


# 3.4.1 の表（行・時刻 → 状態・札・タブ・操作）。正本は SPEC_stage3 3.4.1。行は (最新の受け渡しの状態, why, 時刻が後か, 状態, 札, タブ)
TABLE_341 = [
    (None, None, True, "予約済み", None, "scheduled"),
    (None, None, False, M.ST_EXPIRED, None, "adopted"),
    ("withdrawn", "pause", True, "予約済み", None, "scheduled"),
    ("withdrawn", "retry", False, M.ST_EXPIRED, None, "adopted"),
    ("sending", None, True, "予約済み", M.TAG_SENDING, "scheduled"),
    ("withdrawing", None, True, "予約済み", M.TAG_SENDING, "scheduled"),
    ("sending", None, False, M.ST_CHECK, None, "scheduled"),
    ("withdrawing", None, False, M.ST_CHECK, None, "scheduled"),
    ("handed", None, True, "予約済み", M.TAG_HANDED, "scheduled"),
    ("handed", None, False, "予約済み", M.TAG_WAITING, "scheduled"),
    ("sent", None, True, "投稿済み", None, "posted"),
    ("sent", None, False, "投稿済み", None, "posted"),
    ("unknown", None, True, M.ST_CHECK, None, "scheduled"),
    ("error", None, False, M.ST_CHECK, None, "scheduled"),
    ("rejected", None, True, M.ST_CHECK, None, "scheduled"),
    ("expired", None, True, M.ST_EXPIRED, None, "adopted"),
    ("expired", None, False, M.ST_EXPIRED, None, "adopted"),
]


class TestStage3States(Stage3):
    def test_b26_table_341(self):
        self.assertEqual(len(TABLE_341), 17)
        for i, (state, why, future, want, tag, tab) in enumerate(TABLE_341):
            with self.subTest(i=i, state=state, why=why, future=future):
                cid = self.cand(url=f"https://example.com/t{i}")
                when = self.now + timedelta(days=i, hours=2)  # 1 日の枠（9 本）に当たらないよう日を分ける
                d = self.sched(cid, when)
                if state:
                    self.handoff(cid, state, decision_id=d["id"], why=why, external_link="https://x.com/i/status/1" if state == "sent" else None)
                at = self.now if future else when + timedelta(minutes=1)
                self.assertEqual(store.state_of(self.conn, cid, at), want)
                view = store.day_view(self.conn, self.dir, "2026-12-08", at)
                self.assertEqual(self.tab_of(view, cid), [tab])
                it = self.item(view, cid)
                self.assertEqual(it["state"], want)
                self.assertEqual(it["tag"], tag)
                if want in (M.ST_CHECK,) or (state == "handed" and not future) or want == "投稿済み":
                    self.assertEqual(it["actions"], [])
                if state == "sent":
                    self.assertEqual(it["external_link"], "https://x.com/i/status/1")

    def test_b3_dry_run_reservation(self):
        cid = self.cand()
        when = self.now + timedelta(hours=3)
        v = store.latest_draft(self.conn, cid)
        store.schedule(self.conn, cid, v["version"], v["text"], v["reply"], when.strftime("%Y-%m-%dT%H:%M"), 0,
                       self.enabled - timedelta(hours=1))  # 有効にする前の予約
        self.assertEqual(store.state_of(self.conn, cid, self.now), M.ST_DRY_RUN)
        it = self.item(store.day_view(self.conn, self.dir, "2026-12-08", self.now), cid)
        self.assertEqual((it["tag"], it["actions"]), (M.TAG_DRY_RUN, ["schedule", "unschedule"]))
        later = when + timedelta(minutes=1)
        self.assertEqual(store.state_of(self.conn, cid, later), M.ST_EXPIRED)  # 投稿済みにならない
        self.assertEqual(self.tab_of(store.day_view(self.conn, self.dir, "2026-12-08", later), cid), ["adopted"])

    def test_b3_old_reservation_before_enabling_is_posted(self):
        cid = self.cand()
        old_now = self.enabled - timedelta(hours=3)
        when = self.enabled - timedelta(hours=1)  # 時刻が send_enabled_at 以前
        v = store.latest_draft(self.conn, cid)
        store.schedule(self.conn, cid, v["version"], v["text"], v["reply"], when.strftime("%Y-%m-%dT%H:%M"), 0, old_now)
        view = store.day_view(self.conn, self.dir, "2026-12-08", self.now)
        self.assertEqual(self.tab_of(view, cid), ["posted"])
        self.assertEqual(self.item(view, cid)["state"], "投稿済み")

    def test_b11_expired_can_be_rescheduled(self):
        cid = self.cand()
        when = self.now + timedelta(hours=1)
        d = self.sched(cid, when)
        self.handoff(cid, "expired", decision_id=d["id"])
        later = self.now + timedelta(minutes=58)
        self.assertEqual(store.actions_of(self.conn, cid, later), ["schedule", "unschedule"])
        self.sched(cid, later + timedelta(hours=2), now=later)
        self.assertEqual(store.state_of(self.conn, cid, later), "予約済み")

    def test_tab_order_adopted_posted_scheduled(self):
        # 採用済みは入った時刻、投稿済みは出た時刻の新しい順に上から、予約済みは予約の時刻の早い順（2026-12-07 清水さん）
        a, b, e = (self.cand(url=f"https://example.com/ad{x}") for x in "abe")
        for i, cid in enumerate((b, a), start=1):  # 時刻切れ（now）の後に b、その後に a を採用する
            store.decide(self.conn, cid, 1, "adopt", self.now + timedelta(minutes=i))
        de = self.sched(e, self.now + timedelta(hours=1))
        self.handoff(e, "expired", decision_id=de["id"])                # 時刻切れ。採用済みに入ったのは now
        p1, p2 = (self.cand(url=f"https://example.com/po{x}") for x in "12")
        d1 = self.sched(p1, self.now + timedelta(hours=3))             # 予約は p1 が早いが、出たのは p2 が後
        d2 = self.sched(p2, self.now + timedelta(hours=2))
        self.handoff(p1, "sent", decision_id=d1["id"], sent_at="2026-12-08T09:00:00.000Z", external_link="https://x.com/i/status/1")
        self.handoff(p2, "sent", decision_id=d2["id"], sent_at="2026-12-08T10:00:00.000Z", external_link="https://x.com/i/status/2")
        s1, s2 = (self.cand(url=f"https://example.com/sc{x}") for x in "12")
        self.sched(s1, self.now + timedelta(hours=6))
        self.sched(s2, self.now + timedelta(hours=5))
        at = self.now + timedelta(hours=4)
        view = store.day_view(self.conn, self.dir, "2026-12-08", at)
        self.assertEqual([i["id"] for i in view["adopted"]], [a, b, e])
        self.assertEqual([i["id"] for i in view["posted"]], [p2, p1])
        self.assertEqual([i["id"] for i in view["scheduled"]], [s2, s1])

    def test_expired_default_slot_is_a_free_future_slot(self):
        # 時刻切れの既定の枠は過ぎた日時でなく、今から 15 分より後の空いた枠（右スワイプで予約し直す。2026-12-07 清水さん）
        cid = self.cand()
        when = self.now + timedelta(hours=1)
        d = self.sched(cid, when)
        self.handoff(cid, "expired", decision_id=d["id"])
        later = when + timedelta(minutes=1)
        got = store.default_slot(self.conn, cid, later)
        self.assertIsNotNone(got)
        at = datetime.strptime(got, "%Y-%m-%dT%H:%M").replace(tzinfo=store.JST)
        self.assertGreater(at, later + store.LEAD)
        self.assertIsNone(store._slot_reason(self.conn, cid, at, later))
        self.assertEqual(self.item(store.day_view(self.conn, self.dir, "2026-12-08", later), cid)["default_slot"], got)
        self.sched(cid, at, now=later)
        self.assertEqual(store.state_of(self.conn, cid, later), "予約済み")

    def test_b26_caps_count_check_and_dry_run_but_not_expired(self):
        a, b, c, e = (self.cand(url=f"https://example.com/{x}") for x in "abce")
        da = self.sched(a, self.now + timedelta(hours=2))
        self.handoff(a, "unknown", decision_id=da["id"])                 # 確認が必要
        v = store.latest_draft(self.conn, b)
        store.schedule(self.conn, b, v["version"], v["text"], v["reply"],
                       (self.now + timedelta(hours=3)).strftime("%Y-%m-%dT%H:%M"), 0, self.enabled - timedelta(hours=1))  # 試運転
        dc = self.sched(c, self.now + timedelta(hours=4))
        self.handoff(c, "expired", decision_id=dc["id"])                 # 時刻切れ
        self.sched(e, self.now + timedelta(hours=5))                     # 予約済み
        got = set(store._scheduled_all(self.conn, self.now))
        self.assertEqual(got, {a, b, e})

    def test_not_enabled_keeps_stage1_state(self):
        store.set_setting(self.conn, "send_enabled_at", None, self.now)
        cid = self.cand()
        when = self.now + timedelta(hours=2)
        self.sched(cid, when)
        later = when + timedelta(minutes=1)
        self.assertEqual(store.state_of(self.conn, cid, later), "予約済み")
        view = store.day_view(self.conn, self.dir, "2026-12-08", later)
        self.assertEqual(self.item(view, cid)["state"], "投稿済み")


class TestStage3Operations(Stage3):
    def handed(self, minutes=120, url="https://example.com/a"):
        cid = self.cand(url=url)
        d = self.sched(cid, self.now + timedelta(minutes=minutes))
        hid = self.handoff(cid, "handed", decision_id=d["id"], buffer_post_id="p1")
        return cid, hid

    def test_b14_ten_minutes_left_no_actions_and_409(self):
        cid, hid = self.handed(minutes=120)
        at = self.now + timedelta(minutes=111)  # 時刻まで 9 分
        self.assertEqual(store.actions_of(self.conn, cid, self.now), ["schedule", "unschedule"])
        self.assertEqual(store.actions_of(self.conn, cid, at), [])
        v = store.latest_draft(self.conn, cid)
        with self.assertRaises(store.Conflict) as cm:
            store.check_change(self.conn, cid, "unschedule", base_version=v["version"], now=at)
        self.assertEqual(cm.exception.reason, M.R_TEN_MIN)

    def test_b14_lead_of_30_minutes(self):
        cid = self.cand()
        v = store.latest_draft(self.conn, cid)
        with self.assertRaises(store.Conflict) as cm:
            store.schedule(self.conn, cid, v["version"], v["text"], v["reply"],
                           (self.now + timedelta(minutes=14)).strftime("%Y-%m-%dT%H:%M"), 0, self.now)
        self.assertEqual(cm.exception.reason, M.R_LEAD)
        store.schedule(self.conn, cid, v["version"], v["text"], v["reply"],
                       (self.now + timedelta(minutes=16)).strftime("%Y-%m-%dT%H:%M"), 0, self.now)

    def test_next_slot_is_the_nearest_after_15_minutes(self):
        """7:40 に予約すると 8:00 に入る（2026-12-03 清水さん「次の直近の枠に入るように」）。時刻まで 15 分を切る枠は飛ばす。"""
        cid = self.cand()
        self.assertEqual(store.default_slot(self.conn, cid, jst("2026-12-08T07:40")), "2026-12-08T08:00")
        self.assertEqual(store.default_slot(self.conn, cid, jst("2026-12-08T07:46")), "2026-12-08T10:00")

    def test_default_slot_respects_lead(self):
        store.set_slots(self.conn, 8, 19, 1, self.now)
        cid = self.cand()
        now = jst("2026-12-08T09:45")
        self.assertEqual(store.default_slot(self.conn, cid, now), "2026-12-08T11:00")  # 10:00 は 30 分より前

    def test_b14_bulk_with_handed_candidate_is_409(self):
        cid, _ = self.handed()
        other = self.cand(url="https://example.com/b")
        items = [{"candidate_id": other, "base_version": 1, "scheduled_at": (self.now + timedelta(hours=5)).strftime("%Y-%m-%dT%H:%M")},
                 {"candidate_id": cid, "base_version": 1, "scheduled_at": (self.now + timedelta(hours=6)).strftime("%Y-%m-%dT%H:%M")}]
        n = self.rows("decisions")
        with self.assertRaises(store.Conflict):
            store.schedule_bulk(self.conn, items, self.now)
        self.assertEqual(self.rows("decisions"), n)

    def rows(self, table):
        return self.conn.execute(f"select count(*) from {table}").fetchone()[0]

    def test_b26_guard_direct_calls_on_live_handoff(self):
        for i, st in enumerate(("handed", "unknown", "sending")):
            with self.subTest(st=st):
                cid = self.cand(url=f"https://example.com/g{i}")
                d = self.sched(cid, self.now + timedelta(hours=2 + i))
                self.handoff(cid, st, decision_id=d["id"])
                v = store.latest_draft(self.conn, cid)
                n = self.rows("decisions")
                with self.assertRaises(store.Conflict):
                    store.schedule(self.conn, cid, v["version"], v["text"], v["reply"],
                                   (self.now + timedelta(hours=8)).strftime("%Y-%m-%dT%H:%M"), 0, self.now)
                with self.assertRaises(store.Conflict):
                    store.decide(self.conn, cid, v["version"], "unschedule", self.now)
                self.assertEqual(self.rows("decisions"), n)

    def test_check_change_reasons_by_handoff_state(self):
        for i, (st, want) in enumerate((("sending", M.R_HANDOFF), ("withdrawing", M.R_HANDOFF), ("unknown", M.R_HANDOFF),
                                        ("error", M.R_HANDOFF), ("rejected", M.R_HANDOFF), ("sent", store.R_STATE))):
            with self.subTest(st=st):
                cid = self.cand(url=f"https://example.com/c{i}")
                d = self.sched(cid, self.now + timedelta(hours=2 + i))
                self.handoff(cid, st, decision_id=d["id"])
                with self.assertRaises(store.Conflict) as cm:
                    store.check_change(self.conn, cid, "unschedule", base_version=1, now=self.now)
                self.assertEqual(cm.exception.reason, want)

    def test_check_and_apply_in_one_transaction_without_handoff(self):
        cid = self.cand()
        self.sched(cid, self.now + timedelta(hours=2))
        v = store.latest_draft(self.conn, cid)
        when = (self.now + timedelta(hours=4)).strftime("%Y-%m-%dT%H:%M")
        self.conn.execute("begin immediate")
        ref = store.check_change(self.conn, cid, "schedule", base_version=v["version"], text=v["text"], reply=v["reply"],
                                 when_str=when, now=self.now)
        self.assertIsNone(ref)
        r = store.apply_change(self.conn, cid, "schedule", base_version=v["version"], text=v["text"], reply=v["reply"],
                               when_str=when, number_fix=0, now=self.now, data_dir=self.dir, ref=None)
        self.conn.execute("commit")
        self.assertEqual(r["scheduled_at"], when)
        self.assertEqual(store.default_slot(self.conn, cid, self.now), when)

    def test_apply_change_after_withdraw_writes_withdrawn_and_decision(self):
        cid, hid = self.handed()
        v = store.latest_draft(self.conn, cid)
        when = (self.now + timedelta(hours=6)).strftime("%Y-%m-%dT%H:%M")
        ref = store.check_change(self.conn, cid, "schedule", base_version=v["version"], text=v["text"], reply=v["reply"],
                                 when_str=when, now=self.now)
        self.assertEqual((ref["hid"], ref["buffer_post_id"]), (hid, "p1"))
        self.assertTrue(store.move(self.conn, hid, "handed", "withdrawing", now=self.now))
        self.conn.execute("begin immediate")
        r = store.apply_change(self.conn, cid, "schedule", base_version=v["version"], text=v["text"], reply=v["reply"],
                               when_str=when, number_fix=0, now=self.now, data_dir=self.dir, ref=ref)
        self.conn.execute("commit")
        self.assertNotIn("conflict", r)
        row = store.get_handoff(self.conn, hid)
        self.assertEqual((row["state"], row["why"]), ("withdrawn", "update"))
        self.assertEqual(store.state_of(self.conn, cid, self.now), "予約済み")
        self.assertEqual(store.default_slot(self.conn, cid, self.now), when)

    def test_apply_change_recheck_fails_returns_to_adopted(self):
        cid, hid = self.handed()
        other = self.cand(url="https://example.com/b")
        v = store.latest_draft(self.conn, cid)
        when_dt = self.now + timedelta(hours=6)
        when = when_dt.strftime("%Y-%m-%dT%H:%M")
        ref = store.check_change(self.conn, cid, "schedule", base_version=v["version"], text=v["text"], reply=v["reply"],
                                 when_str=when, now=self.now)
        store.move(self.conn, hid, "handed", "withdrawing", now=self.now)
        self.sched(other, when_dt)  # 取り下げの間に同じ日時が埋まる
        self.conn.execute("begin immediate")
        r = store.apply_change(self.conn, cid, "schedule", base_version=v["version"], text=v["text"], reply=v["reply"],
                               when_str=when, number_fix=0, now=self.now, data_dir=self.dir, ref=ref)
        self.conn.execute("commit")
        self.assertEqual(r["conflict"], M.R_WITHDRAWN_REPICK)
        self.assertEqual(store.state_of(self.conn, cid, self.now), "採用済み")
        self.assertEqual(store.get_handoff(self.conn, hid)["state"], "withdrawn")

    def test_reply_check_at_schedule_time(self):
        cid = self.cand()
        v = store.latest_draft(self.conn, cid)
        with self.assertRaises(store.Conflict) as cm:
            store.schedule(self.conn, cid, v["version"], v["text"], "URL ではない返信", (self.now + timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M"), 0, self.now)
        self.assertEqual(cm.exception.reason, M.R_REPLY)


if __name__ == "__main__":
    unittest.main()
