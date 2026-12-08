"""SPEC 3.8 の段階 2 の集計の試験（A19）。"""
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from x_curator import report, store

JST = ZoneInfo("Asia/Tokyo")
TEXT = "要旨。\n\n意見。\n\n▼ 要点\n・5.5 と 608"


def jst(s):
    return datetime.fromisoformat(s).replace(tzinfo=JST)


class TestReport(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.conn = store.open_db(self.dir / "state.sqlite")

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def cand(self, day, url):
        store.add_article(self.conn, {"source_url": url, "title": "t", "source_id": "hn", "score": 300,
                                      "published_at": "2026-12-01T00:00:00+00:00", "excerpt": "", "content_len": None},
                          run_id=1, url_key=url)
        cid = store.add_candidates(self.conn, day, [{"url_key": url, "area": "開発", "rank": 1}], run_id=1)[0]
        store.set_body(self.conn, self.dir, cid, "ok", None, "608")
        store.add_llm_draft(self.conn, self.dir, cid, TEXT, url, [], now=jst(day + "T06:00"))
        return cid

    def row(self, rows, day):
        return next(r for r in rows if r["day"] == day)

    def test_a19(self):
        a = self.cand("2026-12-02", "https://e.com/a")      # 直さずに予約（12-03 に）、12-04 に取り消し
        store.schedule(self.conn, a, 1, TEXT, "https://e.com/a", "2026-12-10T12:00", 0, jst("2026-12-03T10:00"))
        store.decide(self.conn, a, 1, "unschedule", jst("2026-12-04T10:00"))
        b = self.cand("2026-12-03", "https://e.com/b")      # 赤い 5.5 を直して印を付け、理由を書き、直して予約
        store.save_draft(self.conn, self.dir, b, 1, TEXT.replace("5.5", "5"), "https://e.com/b", "版を直した", 1, jst("2026-12-03T11:00"))
        store.schedule(self.conn, b, 2, TEXT.replace("5.5", "5") + "。", "https://e.com/b", "2026-12-10T17:00", 0, jst("2026-12-03T11:05"))
        c = self.cand("2026-12-03", "https://e.com/c")      # 赤でない 608 を直して印、却下
        store.save_draft(self.conn, self.dir, c, 1, TEXT.replace("608", "609"), "https://e.com/c", "", 1, jst("2026-12-03T12:00"))
        store.decide(self.conn, c, 2, "reject", jst("2026-12-03T12:05"))
        d = self.cand("2026-12-03", "https://e.com/d")      # 予約の後に予約の更新で数字を直して印
        store.schedule(self.conn, d, 1, TEXT, "https://e.com/d", "2026-12-11T12:00", 0, jst("2026-12-03T13:00"))
        store.schedule(self.conn, d, 1, TEXT.replace("608", "607"), "https://e.com/d", "2026-12-11T12:00", 1, jst("2026-12-03T13:10"))
        e = self.cand("2026-12-04", "https://e.com/e")      # 予約を取り消した後に、直して予約し直した（予約の後の誤りに数えない）
        store.schedule(self.conn, e, 1, TEXT, "https://e.com/e", "2026-12-12T12:00", 0, jst("2026-12-04T09:00"))
        store.decide(self.conn, e, 1, "unschedule", jst("2026-12-04T09:10"))
        store.schedule(self.conn, e, 1, TEXT.replace("608", "606"), "https://e.com/e", "2026-12-12T12:00", 1, jst("2026-12-04T09:20"))
        self.conn.execute("insert into drops(run_id, url_key, reason) values (5, 'x', '点数'), (6, 'y', '点数'), (6, 'z', '既出')")
        self.conn.execute("insert into runs(day, kind, started_at, status) values ('2026-12-03','daily','2026-12-02T21:00:00+00:00','failed')")
        self.conn.execute("update runs set id=5 where id=(select max(id) from runs)")
        self.conn.execute("insert into runs(id, day, kind, started_at, status) values (6, '2026-12-03','daily','2026-12-02T22:00:00+00:00','ok')")

        rows = report.table(self.conn, 14, "2026-12-08")
        self.assertEqual(len(rows), 14)
        self.assertEqual([r["day"] for r in rows][0], "2026-11-25")
        r3 = self.row(rows, "2026-12-03")
        self.assertEqual((r3["candidates"], r3["scheduled_unedited"], r3["scheduled_edited"]), (3, 1, 2))
        self.assertEqual(r3["rejected"], 1)
        self.assertEqual((r3["number_errors"], r3["number_errors_red"], r3["number_errors_other"]), (3, 1, 2))
        self.assertEqual(r3["number_errors_after_schedule"], 1)
        self.assertEqual((r3["edits"], r3["edits_with_note"]), (4, 1))
        self.assertEqual(r3["drops"], {"点数": 1, "既出": 1})
        r4 = self.row(rows, "2026-12-04")
        self.assertEqual((r4["number_errors"], r4["number_errors_after_schedule"]), (1, 0))
        r2 = self.row(rows, "2026-12-02")
        self.assertEqual((r2["candidates"], r2["scheduled_unedited"] + r2["scheduled_edited"]), (1, 0))
        self.assertEqual(self.row(rows, "2026-11-30")["candidates"], 0)
        total_edits = sum(r["edits"] for r in rows)
        self.assertEqual(total_edits, self.conn.execute("select count(*) from drafts where author='human'").fetchone()[0])
        self.assertEqual(report.days_with_schedule(rows), 2)

    def test_r1_05_drops_of_the_last_run_that_passed_selection(self):
        self.conn.execute("insert into runs(id, day, kind, started_at, status) values (11,'2026-12-05','daily','2026-12-04T21:00:00+00:00','failed')")
        self.conn.execute("insert into drops(run_id, url_key, reason) values (11, 'x', '点数')")
        self.conn.execute("insert into runs(id, day, kind, started_at, status) values (12,'2026-12-05','daily','2026-12-04T22:00:00+00:00','ok')")
        self.conn.execute("insert into judgments(run_id, url_key, area, rank) values (12, 'y', '開発', 1)")
        rows = report.table(self.conn, 14, "2026-12-08")
        self.assertEqual(self.row(rows, "2026-12-05")["drops"], {})


class TestReportStage3(unittest.TestCase):
    """SPEC_stage3 3.8・B17 の集計の部分。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.conn = store.open_db(Path(self.tmp.name) / "state.sqlite")
        self.now = jst("2026-12-08T09:00")
        self.n = 0

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def h(self, when, path, **cols):
        """path の順に状態を移した受け渡しの行を作る。"""
        self.n += 1
        hid = store.add_handoff(self.conn, now=self.now, candidate_id=self.n, decision_id=self.n, url_key=f"u{self.n}",
                                draft_version=1, digest="d", scheduled_at=store._utc(jst(when)), state=path[0])
        for a, b in zip(path, path[1:]):
            store.move(self.conn, hid, a, b, now=self.now)
        if cols:
            store.set_handoff_cols(self.conn, hid, path[-1], now=self.now, **cols)
        return hid

    def test_b17_columns_and_counts(self):
        a = self.h("2026-12-07T10:00", ["sending", "handed", "sent"], readback="match")
        b = self.h("2026-12-07T12:00", ["sending", "handed", "sent"], readback="mismatch", reply_missing=1)
        self.h("2026-12-07T14:00", ["expired"])
        self.h("2026-12-08T07:00", ["sending", "unknown"])      # 8 時より前は前の運用の日（12-07）
        self.h("2026-12-08T10:00", ["sending", "handed", "withdrawing", "withdrawn"])
        store.add_reaction(self.conn, a, "24h", {"likes": 2, "views": 10, "bookmarks": 0}, ok=1, now=self.now)
        store.add_reaction(self.conn, b, "24h", {"likes": 4, "views": 30, "bookmarks": 1}, ok=1, now=self.now)
        store.add_reaction(self.conn, b, "7d", {"likes": 9, "views": 99, "bookmarks": 9}, ok=0, now=self.now)
        rows = report.stage3_table(self.conn, 2, "2026-12-08")
        self.assertEqual([r["day"] for r in rows], ["2026-12-07", "2026-12-08"])
        r7, r8 = rows
        self.assertEqual((r7["handed"], r7["sent"], r7["expired"], r7["needs_check"], r7["mismatch"], r7["reply_missing"]),
                         (2, 2, 1, 1, 1, 1))
        self.assertEqual((r7["likes_24h_sum"], r7["likes_24h_median"], r7["views_24h_median"]), (6, 3, 20))
        self.assertEqual(r7["likes_7d_sum"], 0)  # ok=0 は数えない
        self.assertEqual((r8["handed"], r8["sent"]), (1, 0))
        n_sent = self.conn.execute("select count(*) from handoffs where state='sent'").fetchone()[0]
        self.assertEqual(sum(r["sent"] for r in rows), n_sent)
        self.assertEqual(set(report.STAGE3_COLS), set(r7))


if __name__ == "__main__":
    unittest.main()
