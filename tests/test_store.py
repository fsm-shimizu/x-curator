"""SPEC 3.5（記録と状態・予約・直し）の試験。A11・A12・A20・A22・A23・A25 の store の部分と m16・A の守り・表の移行。"""
import os
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from x_curator import draft, store

JST = ZoneInfo("Asia/Tokyo")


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

    def cand(self, day="2026-12-08", url="https://example.com/a", text=TEXT, rank=1):
        """候補 1 本と LLM の版 1 を作り、候補の id を返す。"""
        store.add_article(self.conn, {"source_url": url, "title": "題 " + url, "source_id": "hn", "score": 300,
                                      "published_at": "2026-12-06T00:00:00+00:00", "excerpt": "", "content_len": None}, run_id=1, url_key=store_url_key(url))
        cid = store.add_candidates(self.conn, day, [{"url_key": store_url_key(url), "area": "開発", "rank": rank}], run_id=1)[0]
        store.set_body(self.conn, self.dir, cid, "ok", None, BODY)
        store.add_llm_draft(self.conn, self.dir, cid, text, url, [])
        return cid

    def rows(self, table):
        return self.conn.execute(f"select count(*) from {table}").fetchone()[0]

    def ver(self, cid):
        return store.latest_draft(self.conn, cid)["version"]


def store_url_key(url):
    return url.rstrip("/")


class TestStates(Base):
    def put_state(self, cid, state):
        v = self.ver(cid)
        if state == "採用済み":
            store.decide(self.conn, cid, v, "adopt", self.now)
        elif state == "却下":
            store.decide(self.conn, cid, v, "reject", self.now)
        elif state == "予約済み":
            store.decide(self.conn, cid, v, "adopt", self.now)
            store.schedule(self.conn, cid, v, TEXT, "https://example.com/" + str(cid), "2026-12-09T12:00", 0, self.now)
        elif state == "投稿済み":
            store.decide(self.conn, cid, v, "adopt", jst("2026-12-08T08:00"))
            store.schedule(self.conn, cid, v, TEXT, "https://example.com/" + str(cid), "2026-12-08T08:30", 0, jst("2026-12-08T08:00"))
        elif state == "古い保留":
            self.conn.execute("insert into decisions(candidate_id, draft_version, digest, action, decided_at)"
                              " values (?, 1, 'x', 'hold', '2026-12-08T00:00:00+00:00')", (cid,))

    def test_a11_table(self):
        # 候補（未確認）・採用済み・予約済み・投稿済み・却下。保留は無く、古い保留の記録は候補に戻る
        allowed = {
            "未確認": {"adopt", "reject", "edit", "schedule"},
            "採用済み": {"schedule", "undo", "edit", "reject"},  # 2026-12-02 清水さん：採用済みから左スワイプで却下
            "予約済み": {"schedule", "unschedule"},
            "投稿済み": set(),
            "却下": {"undo"},
            "古い保留": {"adopt", "reject", "edit", "schedule"},
        }
        self.assertGreater(len(allowed), 0)
        for i, (state, ok) in enumerate(allowed.items()):
            with self.subTest(state=state):
                cid = self.cand(url=f"https://example.com/s{i}")
                self.put_state(cid, state)
                self.assertEqual(set(store.actions_of(self.conn, cid, self.now)), ok)
                for action in ["adopt", "reject", "undo", "unschedule", "hold"]:
                    if action in ok:
                        continue
                    with self.assertRaises(store.Conflict):
                        store.decide(self.conn, cid, self.ver(cid), action, self.now)
                if "edit" not in ok:
                    with self.assertRaises(store.Conflict):
                        store.save_draft(self.conn, self.dir, cid, self.ver(cid), TEXT + "x", "https://example.com/x", "", 0, self.now)

    def test_transitions(self):
        cid = self.cand()
        self.assertEqual(store.state_of(self.conn, cid), "未確認")
        store.decide(self.conn, cid, 1, "adopt", self.now)
        self.assertEqual(store.state_of(self.conn, cid), "採用済み")
        store.save_draft(self.conn, self.dir, cid, 1, TEXT + "直す", "https://example.com/a", "", 0, self.now)
        self.assertEqual(store.state_of(self.conn, cid), "採用済み")  # 採用のあとに直しても採用のまま
        store.schedule(self.conn, cid, 2, TEXT + "直す", "https://example.com/a", "2026-12-09T12:00", 0, self.now)
        self.assertEqual(store.state_of(self.conn, cid), "予約済み")
        store.decide(self.conn, cid, 2, "unschedule", self.now)
        self.assertEqual(store.state_of(self.conn, cid), "採用済み")  # 予約を取り消すと採用済みに戻る
        store.decide(self.conn, cid, 2, "undo", self.now)
        self.assertEqual(store.state_of(self.conn, cid), "未確認")
        store.decide(self.conn, cid, 2, "reject", self.now)
        self.assertEqual(store.state_of(self.conn, cid), "却下")

    def test_not_ready_states(self):
        store.add_article(self.conn, {"source_url": "https://e.com/n", "title": "t", "source_id": "hn", "score": 1,
                                      "published_at": "2026-12-06T00:00:00+00:00", "excerpt": "", "content_len": None}, run_id=1, url_key="https://e.com/n")
        c1, c2 = store.add_candidates(self.conn, "2026-12-08", [{"url_key": "https://e.com/n", "area": "開発", "rank": 1},
                                                                {"url_key": "https://e.com/n2", "area": "開発", "rank": 2}], run_id=1)
        self.assertEqual(store.state_of(self.conn, c1), "作成中")
        store.set_body(self.conn, self.dir, c1, "none", "有料", None)
        self.assertEqual(store.state_of(self.conn, c1), "本文なし")
        store.set_body(self.conn, self.dir, c2, "ok", None, BODY)
        store.set_draft_status(self.conn, c2, "limit")
        self.assertEqual(store.state_of(self.conn, c2), "下書きなし")
        self.assertEqual(store.actions_of(self.conn, c2, self.now), [])

    def test_m16_digest_mismatch_is_unconfirmed(self):
        cid = self.cand()
        self.conn.execute("insert into decisions(candidate_id, draft_version, digest, action, scheduled_at, decided_at) "
                          "values (?, 1, 'other', 'schedule', '2026-12-09T03:00:00+00:00', '2026-12-08T00:00:00+00:00')", (cid,))
        self.assertEqual(store.state_of(self.conn, cid), "採用済み")


class TestDraftsAndSchedule(Base):
    def test_a12_old_base_version(self):
        cid = self.cand()
        store.save_draft(self.conn, self.dir, cid, 1, TEXT + "直す", "https://example.com/a", "", 0, self.now)
        d, n = self.rows("drafts"), self.rows("decisions")
        with self.assertRaises(store.Conflict) as e:
            store.save_draft(self.conn, self.dir, cid, 1, TEXT + "別", "https://example.com/a", "", 0, self.now)
        self.assertEqual(e.exception.reason, "ほかの画面で編集されました。再読み込みしてください。")
        with self.assertRaises(store.Conflict):
            store.schedule(self.conn, cid, 1, TEXT, "https://example.com/a", "2026-12-09T12:00", 0, self.now)
        with self.assertRaises(store.Conflict):
            store.decide(self.conn, cid, 1, "adopt", self.now)
        self.assertEqual((self.rows("drafts"), self.rows("decisions")), (d, n))

    def test_a20_save_unchanged_and_changed(self):
        cid = self.cand()
        r = store.save_draft(self.conn, self.dir, cid, 1, TEXT, "https://example.com/a", "理由", 1, self.now)
        self.assertFalse(r["created"])
        r = store.save_draft(self.conn, self.dir, cid, 1, TEXT.replace("\n", "\r\n") + "  \n", " https://example.com/a ", "", 0, self.now)
        self.assertFalse(r["created"])
        self.assertEqual(self.rows("drafts"), 1)
        r = store.save_draft(self.conn, self.dir, cid, 1, TEXT.replace("要旨", "要点"), "https://example.com/a", "語を直した", 1, self.now)
        self.assertTrue(r["created"])
        v = store.latest_draft(self.conn, cid)
        self.assertEqual((v["version"], v["author"], v["via"], v["note"], v["number_fix"]), (2, "human", "edit", "語を直した", 1))
        e = store.edits(self.conn)
        self.assertEqual(len(e), 1)
        self.assertEqual((e[0]["before"]["text"], e[0]["after"]["text"]), (TEXT, TEXT.replace("要旨", "要点")))

    def test_a20_schedule_with_change_is_one_transaction(self):
        cid = self.cand()
        r = store.schedule(self.conn, cid, 1, TEXT + "追記", "https://example.com/a", "2026-12-09T12:00", 0, self.now)
        v = store.latest_draft(self.conn, cid)
        self.assertEqual((v["version"], v["via"]), (2, "compose"))
        last = self.conn.execute("select digest, action from decisions order by id desc limit 1").fetchone()
        self.assertEqual(tuple(last), (v["digest"], "schedule"))
        self.assertTrue(r["created"])

    def test_a20_refused_schedule_writes_nothing(self):
        a, b = self.cand(url="https://example.com/a"), self.cand(url="https://example.com/b")
        store.schedule(self.conn, a, 1, TEXT, "https://example.com/a", "2026-12-09T12:00", 0, self.now)
        d, n = self.rows("drafts"), self.rows("decisions")
        with self.assertRaises(store.Conflict) as e:
            store.schedule(self.conn, b, 1, TEXT + "直した", "https://example.com/b", "2026-12-09T12:00", 0, self.now)
        self.assertEqual(e.exception.reason, "この日時にはほかの予約があります")
        self.assertEqual((self.rows("drafts"), self.rows("decisions")), (d, n))

    def test_s15_break_between_version_and_decision(self):
        cid = self.cand()
        orig = store._insert_decision

        def boom(*a, **k):
            raise RuntimeError("壊す")
        store._insert_decision = boom
        try:
            with self.assertRaises(RuntimeError):
                store.schedule(self.conn, cid, 1, TEXT + "追記", "https://example.com/a", "2026-12-09T12:00", 0, self.now)
        finally:
            store._insert_decision = orig
        self.assertEqual((self.rows("drafts"), self.rows("decisions")), (1, 0))

    def test_a22_refusals(self):
        cases = [
            ("", "日時を選択してください"),
            ("2026-12-08T09:00", "今より後の日時を選択してください"),
        ]
        cid = self.cand()
        for when, reason in cases:
            with self.subTest(when=when), self.assertRaises(store.Conflict) as e:
                store.schedule(self.conn, cid, 1, TEXT, "https://example.com/a", when, 0, self.now)
            self.assertEqual(e.exception.reason, reason)
        with self.assertRaises(store.Conflict) as e:
            store.schedule(self.conn, cid, 1, "あ" * 701, "https://example.com/a", "2026-12-09T12:00", 0, self.now)
        self.assertEqual(e.exception.reason, "700字を超えています")
        store.schedule(self.conn, cid, 1, "あ" * 700, "https://example.com/a", "2026-12-09T12:00", 0, self.now)

    def test_a22_no_day_cap_on_operating_day(self):
        # 既定の時間帯は 8・25・2 の 9 枠。12/8 の運用の日は 12/8 8:00〜12/9 7:59（12/9 0:00 は 12/8 に数える）
        early = jst("2026-12-08T07:00")
        times = ["08:00", "10:00", "12:00", "14:00", "16:00", "18:00", "20:00", "22:00"]
        for i, t in enumerate(times):
            c = self.cand(url=f"https://example.com/d{i}")
            store.schedule(self.conn, c, 1, TEXT, f"https://example.com/d{i}", f"2026-12-08T{t}", 0, early)
        c8 = self.cand(url="https://example.com/d8")
        store.schedule(self.conn, c8, 1, TEXT, "https://example.com/d8", "2026-12-09T00:00", 0, self.now)  # 9 本目（前の日に数える）
        c9 = self.cand(url="https://example.com/d9")
        store.schedule(self.conn, c9, 1, TEXT, "https://example.com/d9", "2026-12-09T01:30", 0, self.now)  # 10 本目も受ける（上限の撤廃。2026-12-03 13:33 清水さん）
        c10 = self.cand(url="https://example.com/d10")
        with self.assertRaises(store.Conflict) as e:
            store.schedule(self.conn, c10, 1, TEXT, "https://example.com/d10", "2026-12-09T01:30", 0, self.now)
        self.assertEqual(e.exception.reason, "この日時にはほかの予約があります")  # 同じ日時だけは断る

    def test_a22_default_slot(self):
        a = self.cand(url="https://example.com/a")
        self.assertEqual(store.default_slot(self.conn, a, jst("2026-12-08T09:00")), "2026-12-08T10:00")
        self.assertEqual(store.default_slot(self.conn, a, jst("2026-12-08T23:30")), "2026-12-09T00:00")
        self.assertEqual(store.default_slot(self.conn, a, jst("2026-12-09T05:00")), "2026-12-09T08:00")
        b = self.cand(url="https://example.com/b")
        store.schedule(self.conn, b, 1, TEXT, "https://example.com/b", "2026-12-08T10:00", 0, self.now)
        self.assertEqual(store.default_slot(self.conn, a, self.now), "2026-12-08T12:00")
        self.assertEqual(store.default_slot(self.conn, b, self.now), "2026-12-08T10:00")
        for i, t in enumerate(["12:00", "14:00", "16:00", "18:00", "20:00", "22:00"]):
            c = self.cand(url=f"https://example.com/c{i}")
            store.schedule(self.conn, c, 1, TEXT, f"https://example.com/c{i}", f"2026-12-08T{t}", 0, self.now)
        c = self.cand(url="https://example.com/c9")
        store.schedule(self.conn, c, 1, TEXT, "https://example.com/c9", "2026-12-09T00:00", 0, self.now)
        c = self.cand(url="https://example.com/c10")
        store.schedule(self.conn, c, 1, TEXT, "https://example.com/c10", "2026-12-08T09:30", 0, self.now)  # 枠の外でも 9 本目
        self.assertEqual(store.default_slot(self.conn, a, self.now), "2026-12-09T08:00")

    def test_a27_slots(self):
        s = store.get_slots(self.conn)
        self.assertEqual((s["start"], s["end"], s["step"], s["hours"]), (8, 25, 2, [8, 10, 12, 14, 16, 18, 20, 22, 24]))
        store.set_slots(self.conn, 6, 22, 3, self.now)
        self.assertEqual(store.get_slots(self.conn)["hours"], [6, 9, 12, 15, 18, 21])
        bad = [(8, 32, 2), (8, 20, 0), (0, 23, 1), (24, 26, 1), (8, 8, 1), (8, 20, 13)]
        self.assertGreater(len(bad), 0)
        for args in bad:
            with self.subTest(args=args), self.assertRaises(store.BadInput):
                store.set_slots(self.conn, *args, self.now)
        self.assertEqual(store.get_slots(self.conn)["hours"], [6, 9, 12, 15, 18, 21])

    def test_a27_changing_slots_keeps_reservations(self):
        cid = self.cand()
        store.schedule(self.conn, cid, 1, TEXT, "https://example.com/a", "2026-12-09T10:00", 0, self.now)
        store.set_slots(self.conn, 9, 21, 3, self.now)
        self.assertEqual(store.jst_minute(store._utc(store.scheduled_at(self.conn, cid))), "2026-12-09T10:00")

    def test_free_slots(self):
        cid = self.cand()
        store.schedule(self.conn, cid, 1, TEXT, "https://example.com/a", "2026-12-08T12:00", 0, self.now)
        f = store.free_slots(self.conn, self.now, 5)
        self.assertEqual(f, ["2026-12-08T10:00", "2026-12-08T14:00", "2026-12-08T16:00", "2026-12-08T18:00", "2026-12-08T20:00"])


class TestBoundaries(Base):
    def test_operating_day_boundary_759_and_800(self):
        early = jst("2026-12-08T07:00")
        for i, t in enumerate(["08:00", "10:00", "12:00", "14:00", "16:00", "18:00", "20:00", "22:00", "23:00"]):
            c = self.cand(url=f"https://example.com/e{i}")
            store.schedule(self.conn, c, 1, TEXT, f"https://example.com/e{i}", f"2026-12-08T{t}", 0, early)
        a, b = self.cand(url="https://example.com/e759"), self.cand(url="https://example.com/e800")
        store.schedule(self.conn, a, 1, TEXT, "https://example.com/e759", "2026-12-09T07:59", 0, early)  # 12/8 の運用の日の 10 本目も受ける（上限の撤廃）
        self.assertEqual(store.op_day(jst("2026-12-09T07:59"), 8).isoformat(), "2026-12-08")
        self.assertEqual(store.op_day(jst("2026-12-09T08:00"), 8).isoformat(), "2026-12-09")
        store.schedule(self.conn, b, 1, TEXT, "https://example.com/e800", "2026-12-09T08:00", 0, early)    # 12/9 の運用の日

    def test_day_view_reads_reservations_once(self):
        for i in range(3):
            self.cand(url=f"https://example.com/v{i}")
        calls = []
        orig = store._scheduled_all
        store._scheduled_all = lambda conn: calls.append(1) or orig(conn)
        try:
            store.day_view(self.conn, self.dir, "2026-12-08", self.now)
        finally:
            store._scheduled_all = orig
        self.assertLessEqual(len(calls), 2)


class TestBulk(Base):
    def items(self, ids, times):
        return [{"candidate_id": c, "base_version": 1, "scheduled_at": t} for c, t in zip(ids, times)]

    def test_a26_all_or_nothing(self):
        ids = [self.cand(url=f"https://example.com/b{i}") for i in range(4)]
        r = store.schedule_bulk(self.conn, self.items(ids[:3], ["2026-12-08T10:00", "2026-12-08T12:00", "2026-12-08T14:00"]), self.now)
        self.assertEqual(r["scheduled"], 3)
        self.assertEqual([store.state_of(self.conn, c) for c in ids[:3]], ["予約済み"] * 3)
        self.assertEqual((self.rows("decisions"), self.rows("drafts")), (3, 4))
        x = [self.cand(url=f"https://example.com/x{i}") for i in range(3)]
        store.decide(self.conn, x[0], 1, "reject", self.now)
        cases = [
            (self.items([x[1], x[0]], ["2026-12-09T08:00", "2026-12-09T10:00"]), x[0], "この操作はできません。再読み込みしてください。"),
            (self.items([x[1], x[2]], ["2026-12-09T08:00", "2026-12-08T10:00"]), x[2], "この日時にはほかの予約があります"),
            (self.items([x[1], x[2]], ["2026-12-09T08:00", "2026-12-09T08:00"]), x[2], "この日時にはほかの予約があります"),
        ]
        for items, bad, reason in cases:
            with self.subTest(reason=reason):
                before = self.rows("decisions")
                with self.assertRaises(store.Conflict) as e:
                    store.schedule_bulk(self.conn, items, self.now)
                self.assertEqual((e.exception.candidate_id, e.exception.reason), (bad, reason))
                self.assertEqual(self.rows("decisions"), before)
        more = [self.cand(url=f"https://example.com/y{i}") for i in range(7)]
        times = ["2026-12-08T16:00", "2026-12-08T18:00", "2026-12-08T20:00", "2026-12-08T22:00", "2026-12-09T00:00",
                 "2026-12-08T11:00", "2026-12-08T13:00"]
        store.schedule_bulk(self.conn, self.items(more, times), self.now)  # 日の枠の数を超えても受ける（上限の撤廃）
        self.assertEqual(sum(1 for c in more if store.state_of(self.conn, c) == "予約済み"), 7)

    def test_bulk_same_candidate_twice(self):
        c = self.cand()
        with self.assertRaises(store.BadInput):
            store.schedule_bulk(self.conn, self.items([c, c], ["2026-12-08T10:00", "2026-12-08T12:00"]), self.now)
        self.assertEqual(self.rows("decisions"), 0)

    def test_bulk_size(self):
        with self.assertRaises(store.BadInput):
            store.schedule_bulk(self.conn, [], self.now)

    def test_a23_update_scheduled(self):
        cid = self.cand()
        store.schedule(self.conn, cid, 1, TEXT, "https://example.com/a", "2026-12-09T12:00", 0, self.now)
        store.schedule(self.conn, cid, 1, TEXT + "直す", "https://example.com/a", "2026-12-09T17:00", 0, self.now)
        v = store.latest_draft(self.conn, cid)
        self.assertEqual(v["version"], 2)
        self.assertEqual(store.state_of(self.conn, cid), "予約済み")
        self.assertEqual(self.conn.execute("select count(*) from decisions where action='schedule'").fetchone()[0], 2)
        with self.assertRaises(store.Conflict):
            store.save_draft(self.conn, self.dir, cid, 2, TEXT + "また", "https://example.com/a", "", 0, self.now)

    def test_bad_input_sizes(self):
        cid = self.cand()
        for text, reply, note in [("あ" * 2001, "https://e.com", ""), (TEXT, "h" * 501, ""), (TEXT, "https://e.com", "n" * 201)]:
            with self.subTest(n=len(text) + len(reply) + len(note)), self.assertRaises(store.BadInput):
                store.save_draft(self.conn, self.dir, cid, 1, text, reply, note, 0, self.now)


class TestList(Base):
    def test_a25_tabs(self):
        def at(s):
            return jst(s)
        c_rej_03 = self.cand(day="2026-12-03", url="https://example.com/r03")
        store.decide(self.conn, c_rej_03, 1, "reject", at("2026-12-03T10:00"))
        c_rej_01 = self.cand(day="2026-12-01", url="https://example.com/r01")
        store.decide(self.conn, c_rej_01, 1, "reject", at("2026-12-01T10:00"))   # 7 日より前の却下は出さない
        c_old = self.cand(day="2026-11-20", url="https://example.com/old")
        store.decide(self.conn, c_old, 1, "adopt", at("2026-11-20T10:00"))       # 採用済みは日を問わず出す
        c_uns = self.cand(day="2026-11-25", url="https://example.com/u")
        store.decide(self.conn, c_uns, 1, "adopt", at("2026-11-25T09:00"))
        store.schedule(self.conn, c_uns, 1, TEXT, "https://example.com/u", "2026-12-20T12:00", 0, at("2026-11-25T10:00"))
        store.decide(self.conn, c_uns, 1, "unschedule", at("2026-12-05T10:00"))  # 取り消すと採用済みへ
        c_post = self.cand(day="2026-12-07", url="https://example.com/p")
        store.decide(self.conn, c_post, 1, "adopt", at("2026-12-07T09:00"))
        store.schedule(self.conn, c_post, 1, TEXT, "https://example.com/p", "2026-12-07T12:00", 0, at("2026-12-07T10:00"))
        c_sched = self.cand(day="2026-12-08", url="https://example.com/s")
        store.decide(self.conn, c_sched, 1, "adopt", self.now)
        store.schedule(self.conn, c_sched, 1, TEXT, "https://example.com/s", "2026-12-09T12:00", 0, self.now)
        c_today = self.cand(day="2026-12-08", url="https://example.com/t")
        view = store.day_view(self.conn, self.dir, "2026-12-08", self.now)
        self.assertEqual([c["id"] for c in view["candidates"]][0], c_today)
        self.assertEqual(set(c["id"] for c in view["candidates"]), {c_today})  # 候補はいつも 1 日分（2026-12-02 清水さん）
        self.assertEqual(set(c["id"] for c in view["adopted"]), {c_old, c_uns})
        self.assertEqual([c["id"] for c in view["scheduled"]], [c_sched])
        self.assertEqual([c["id"] for c in view["posted"]], [c_post])
        self.assertEqual(view["posted"][0]["state"], "投稿済み")
        v03 = store.day_view(self.conn, self.dir, "2026-12-08", self.now, only="2026-12-03")
        self.assertEqual([(c["id"], c["state"]) for c in v03["candidates"]], [(c_rej_03, "却下")])
        # カレンダー：日ごとの未確認の数と候補の数。日を選ぶと、7 日の範囲の外でもその日の候補だけを出す（2026-12-02 清水さん）
        cal = {x["day"]: (x["open"], x["total"]) for x in view["cal"]}
        self.assertEqual(cal["2026-12-08"], (1, 2))
        self.assertEqual(cal["2026-12-01"], (0, 1))
        self.assertEqual([x["day"] for x in view["cal"]], sorted(cal))
        only = store.day_view(self.conn, self.dir, "2026-12-08", self.now, only="2026-12-01")
        self.assertEqual([c["id"] for c in only["candidates"]], [c_rej_01])
        self.assertEqual(set(c["id"] for c in only["adopted"]), {c_old, c_uns})  # ほかのタブは変わらない


class TestGuardsAndSchema(unittest.TestCase):
    def test_prod_guard(self):
        p = Path.home() / "Library/Application Support/x-curator/data/state.sqlite"
        old = os.environ.pop("X_CURATOR_PROD", None)
        try:
            with self.assertRaises(PermissionError):
                store.open_db(p)
        finally:
            if old is not None:
                os.environ["X_CURATOR_PROD"] = old

    def test_v1_records_move_to_v2_with_backup(self):
        with tempfile.TemporaryDirectory() as t:
            p = Path(t) / "state.sqlite"
            conn = sqlite3.connect(p)
            for sql in store.MIGRATIONS[1]:
                conn.execute(sql)
            conn.execute("pragma user_version=1")
            conn.commit()
            conn.close()
            conn = store.open_db(p)
            self.assertEqual(conn.execute("pragma user_version").fetchone()[0], store.SCHEMA_VERSION)  # 段階 3 で 3 に上がった
            self.assertEqual(store.get_slots(conn)["hours"][0], 8)
            conn.close()
            backups = list((Path(t) / "backups").glob("state-*.sqlite"))
            self.assertEqual(len(backups), 1)
            self.assertIn(f"before-v{store.SCHEMA_VERSION}", backups[0].name)
            b = sqlite3.connect(backups[0])
            self.assertEqual(b.execute("pragma user_version").fetchone()[0], 1)  # 移行の前の写し
            b.close()
            store.backup(Path(t), datetime.now(JST).date().isoformat())  # 同じ日の毎朝のバックアップで上書きされない
            self.assertEqual(len(list((Path(t) / "backups").glob("state-*.sqlite"))), 2)

    def test_migration_takes_backup(self):
        with tempfile.TemporaryDirectory() as t:
            p = Path(t) / "state.sqlite"
            store.open_db(p).close()
            orig = dict(store.MIGRATIONS)
            store.MIGRATIONS[store.SCHEMA_VERSION + 1] = ["create table _probe(x)"]
            try:
                conn = store.open_db(p)
                self.assertEqual(conn.execute("pragma user_version").fetchone()[0], store.SCHEMA_VERSION + 1)
                conn.close()
            finally:
                store.MIGRATIONS.clear()
                store.MIGRATIONS.update(orig)
            self.assertEqual(len(list((Path(t) / "backups").glob("state-*.sqlite"))), 1)

    def test_two_processes_opening_an_empty_record_at_once(self):
        import multiprocessing as mp
        with tempfile.TemporaryDirectory() as t:
            p = str(Path(t) / "state.sqlite")
            ctx = mp.get_context("spawn")
            procs = [ctx.Process(target=_open_and_close, args=(p,)) for _ in range(4)]
            for x in procs:
                x.start()
            for x in procs:
                x.join(30)
            self.assertEqual([x.exitcode for x in procs], [0, 0, 0, 0])

    def test_backup_rotation(self):
        with tempfile.TemporaryDirectory() as t:
            d = Path(t)
            store.open_db(d / "state.sqlite").close()
            (d / "backups").mkdir()
            (d / "backups" / "state-2026-10-01.sqlite").write_text("old")
            store.backup(d, "2026-12-08")
            names = sorted(x.name for x in (d / "backups").iterdir())
            self.assertEqual(names, ["state-2026-12-08.sqlite"])

    def test_no_update_or_delete_api(self):
        names = [n for n in dir(store) if not n.startswith("_") and ("update" in n or "delete" in n)]
        self.assertEqual(names, [])


def _open_and_close(p):
    store.open_db(p).close()


class TestDraftPure(unittest.TestCase):
    def test_normalize_and_length(self):
        self.assertEqual(draft.normalize(" a\r\nb\rc \n"), "a\nb\nc")
        self.assertEqual(draft.length("あ😀"), 2)


if __name__ == "__main__":
    unittest.main()
