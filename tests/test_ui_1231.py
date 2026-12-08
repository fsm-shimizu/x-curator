"""2026-12-03 12:31 清水さんの画面の直し（編集済みの札・下書きを元に戻す・下書きなしの欄・上下の余白）の試験。"""
import re
import unittest
from datetime import timedelta
from pathlib import Path

from test_send_tick import TickBase
from x_curator import store

STATIC = Path(__file__).resolve().parents[1] / "src/x_curator/static"


class TestEdited(TickBase):
    def item(self, cid):
        return store._item(self.conn, cid, self.now)

    def test_edited_and_original(self):
        cid = self.cand()
        v1 = store.latest_draft(self.conn, cid)
        it = self.item(cid)
        self.assertFalse(it["edited"])
        self.assertEqual(it["original"], {"text": v1["text"], "reply": v1["reply"]})
        store.save_draft(self.conn, self.dir, cid, 1, v1["text"] + "直した", v1["reply"], "", 0, self.now)
        self.assertTrue(self.item(cid)["edited"])
        store.save_draft(self.conn, self.dir, cid, 2, v1["text"], v1["reply"], "", 0, self.now)  # 元に戻す（中身が最初の下書きと同じ）
        it = self.item(cid)
        self.assertEqual(it["draft"]["version"], 3)
        self.assertFalse(it["edited"])


class TestCalendar(TickBase):
    def test_cal_has_posted_count_per_day(self):
        """カレンダーに投稿済みの数（青）と候補の数（緑）を出す（2026-12-03 13:33 清水さん）。投稿済みは出た日（日本時間）で数える。"""
        a, b = self.cand(), self.cand()
        self.sched(a, self.now + timedelta(hours=3))
        h = self.handed_row()[1]
        store.move(self.conn, h["id"], "handed", "sent", now=self.now)
        view = store.day_view(self.conn, self.dir, "2026-12-08", self.now + timedelta(days=1))
        cal = {x["day"]: x for x in view["cal"]}
        self.assertEqual(cal["2026-12-08"]["posted"], 1)
        self.assertIn("open", cal["2026-12-08"])


class TestStatic(unittest.TestCase):
    def test_no_none_box_and_safe_area(self):
        html = (STATIC / "page.html").read_text()
        css = (STATIC / "page.css").read_text()
        js = (STATIC / "page.js").read_text()
        self.assertNotIn("none-box", html + js)  # 「下書きなし」の欄は画面に出さない（清水さん「いらなくない？」）
        self.assertIn("viewport-fit=cover", html)
        self.assertRegex(css, r"safe-area-inset-top")
        self.assertRegex(css, r"safe-area-inset-bottom")


    def test_posted_tab_is_list_only(self):
        js = (STATIC / "page.js").read_text()
        css = (STATIC / "page.css").read_text()
        self.assertIn('listOnly = tab === "posted"', js)  # 投稿済みは一覧だけ（2026-12-03 12:41 清水さん）
        self.assertRegex(css, r"\.split\.list-only \.pane\{display:none\}")


if __name__ == "__main__":
    unittest.main()
