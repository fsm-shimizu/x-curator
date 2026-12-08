"""投稿の数字の道筋（GET /api/metrics・GET /api/analytics）の試験。形の正本は docs/CONTRACT.md 7.2。"""
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from unittest import mock

import test_server_stage3 as S
from test_send_tick import TickBase
from test_server import NOW
from x_curator import analytics, server, store

TWEET = "2128051581081849957"  # snowflake から出た時刻を求める（metrics.posted_at）


class Base(TickBase):
    def sent(self, tweet_id=TWEET):
        cid, h = self.handed_row()
        store.move(self.conn, h["id"], "handed", "sent", now=self.now,
                   external_link=f"https://x.com/1614776054866120705/status/{tweet_id}")
        return cid, h["id"]


class TestShapes(Base):
    def test_metrics_rows_and_link_clicks(self):
        cid, hid = self.sent()
        store.add_post_metric(self.conn, hid, "1h", True, self.now, {"impressions": 31, "likes": 1, "url_clicks": None,
                                                                    "reply_url_clicks": 2, "replies": 1})
        store.add_post_metric(self.conn, hid, "1d", False, self.now, detail="読めませんでした")
        out = analytics.metrics_of(self.conn, hid)
        self.assertEqual(out["handoff_id"], hid)
        self.assertEqual([r["kind"] for r in out["rows"]], ["1h", "1d"])
        r = out["rows"][0]
        self.assertEqual((r["impressions"], r["link_clicks"], r["ok"]), (31, 2, 1))
        self.assertNotIn("url_clicks", r)
        self.assertIsNone(out["rows"][1]["link_clicks"])  # 両方 null なら null

    def test_summary_totals_by_day_and_posts(self):
        cid, hid = self.sent()
        posted = analytics.metrics.posted_at(TWEET).astimezone(store.JST)
        now = posted + timedelta(days=2)
        store.add_post_metric(self.conn, hid, "1h", True, self.now, {"impressions": 10})
        store.add_post_metric(self.conn, hid, "1d", True, self.now, {"impressions": 31, "likes": 2, "url_clicks": 1})
        s = analytics.summary(self.conn, 7, now, connected=True)
        self.assertEqual((s["connected"], s["days"]), (True, 7))
        self.assertEqual(len(s["by_day"]), 7)  # 記事の無い日も 0 で並べる
        self.assertEqual(sum(d["impressions"] for d in s["by_day"]), 31)
        self.assertEqual(s["by_day"][-1]["date"], now.date().isoformat())
        self.assertEqual(s["totals"]["impressions"], 31)  # 最新の種類（1d）だけを足す
        self.assertEqual(s["totals"]["link_clicks"], 1)
        p = s["posts"][0]
        self.assertEqual((p["handoff_id"], p["candidate_id"], p["kind"]), (hid, cid, "1d"))
        self.assertEqual(p["posted_at"], posted.strftime("%Y-%m-%dT%H:%M"))
        self.assertEqual(p["head"], store.latest_draft(self.conn, cid)["text"].split("\n")[0])
        self.assertTrue(p["url"].endswith(TWEET))
        self.assertEqual(p["category"], "開発")

    def test_outside_period_and_no_numbers(self):
        cid, hid = self.sent()
        posted = analytics.metrics.posted_at(TWEET).astimezone(store.JST)
        s = analytics.summary(self.conn, 7, posted + timedelta(days=8), connected=True)
        self.assertEqual(s["posts"], [])
        s = analytics.summary(self.conn, 28, posted + timedelta(days=8), connected=True)
        self.assertEqual((s["posts"][0]["kind"], s["posts"][0]["impressions"]), (None, None))  # 数字がまだ無い
        self.assertEqual(s["totals"]["impressions"], 0)

    def test_followers_base_and_by_day(self):
        today = self.now.astimezone(store.JST).date()
        for i, n in ((10, 100), (6, 104), (2, 110), (0, 113)):  # 10 日前は 7 日の期間の外（起点）
            self.conn.execute("insert into follower_counts(day, count, fetched_at) values (?,?,'x')",
                              ((today - timedelta(days=i)).isoformat(), n))
        f = analytics.summary(self.conn, 7, self.now, connected=True)["followers"]
        self.assertEqual(f["base"], {"day": (today - timedelta(days=10)).isoformat(), "count": 100})
        self.assertEqual([r["count"] for r in f["by_day"]], [104, 110, 113])
        f90 = analytics.summary(self.conn, 90, self.now, connected=True)["followers"]
        self.assertIsNone(f90["base"])  # 期間の前に行が無い
        self.assertEqual(len(f90["by_day"]), 4)

    def test_not_connected_and_bad_days(self):
        s = analytics.summary(self.conn, 7, self.now, connected=False)
        self.assertEqual((s["connected"], s["posts"], s["by_day"]), (False, [], []))
        for bad in (0, 30, 365):
            with self.assertRaises(store.BadInput):
                analytics.summary(self.conn, bad, self.now, connected=True)


class TestRoutes(S.S3):
    def test_routes_from_mac(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        tok = Path(tmp.name) / "x-oauth.json"
        with mock.patch.object(server, "X_TOKEN_PATH", tok):
            st, _, js = self.req("GET", "/api/analytics?days=7", origin=None)
            self.assertEqual((st, js["connected"]), (200, False))
            tok.write_text("{}")
            st, _, js = self.req("GET", "/api/analytics?days=28", origin=None)
            self.assertEqual((st, js["connected"], js["days"]), (200, True, 28))
            self.assertEqual(self.req("GET", "/api/analytics?days=30", origin=None)[0], 400)
        st, _, js = self.req("GET", "/api/metrics?handoff_id=1", origin=None)
        self.assertEqual((st, js), (200, {"handoff_id": 1, "rows": []}))
        self.assertEqual(self.req("GET", "/api/metrics?handoff_id=x", origin=None)[0], 400)
        self.assertNotIn("/api/analytics", server.MAC_ONLY)

    def test_posted_items_carry_latest_numbers(self):
        """投稿済みの行に最新の数字を載せる（2026-12-03 14:43 清水さん「見本ok」：見本の A）。"""
        self.sched(self.cids[0], NOW + timedelta(hours=2))
        hid = self.handoff(self.cids[0], "sent", external_link=f"https://x.com/u/status/{TWEET}")
        c = self.db()
        store.add_post_metric(c, hid, "1h", True, NOW, {"impressions": 212, "likes": 3, "url_clicks": 1, "reply_url_clicks": 5})
        c.close()
        day = self.req("GET", "/api/day?d=2026-12-08", origin=None)[2]
        later = [i for i in day["posted"] + day["scheduled"] if i["id"] == self.cids[0]]
        self.assertTrue(later)
        nums = later[0]["nums"]
        self.assertEqual((nums["impressions"], nums["likes"], nums["link_clicks"]), (212, 3, 6))
        self.assertNotIn("/api/metrics", server.MAC_ONLY)


if __name__ == "__main__":
    unittest.main()
