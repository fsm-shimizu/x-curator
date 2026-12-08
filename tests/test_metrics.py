"""metrics --tick（SPEC_analytics 2.2・2.3、受け入れ基準 A1〜A6・A8〜A10・A12）。X は偽物で、外へは出ない。"""
import json
import os
import sqlite3
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from x_curator import metrics, store, xapi

MAIN = "2128051581081849957"           # 12/2 18:00 の記事の本体（実物の id）
REPLY = "2128051582365229347"
POSTED = metrics.posted_at(MAIN)
SECRET = "SEKRET-client-xyz"


def tweet(i, imp=10, ref=None, url_clicks=None):
    t = {"id": i, "public_metrics": {"impression_count": imp, "like_count": 1, "retweet_count": 2, "reply_count": 1,
                                     "bookmark_count": 3, "quote_count": 0},
         "non_public_metrics": {"impression_count": imp, "user_profile_clicks": 4, "engagements": 5}}
    if url_clicks is not None:
        t["non_public_metrics"]["url_link_clicks"] = url_clicks
    if ref:
        t["referenced_tweets"] = [{"type": "replied_to", "id": ref}]
    return t


class FakeX:
    """`(method, url, body, headers, timeout)` を受けて、登録した応答を順に返す。呼ばれた URL を残す。"""

    def __init__(self, *replies, default=None):
        self.replies = list(replies)
        self.default = default
        self.calls = []

    def __call__(self, method, url, body, headers, timeout):
        self.calls.append((method, url, body, dict(headers)))
        status, obj = self.replies.pop(0) if self.replies else self.default
        return status, (json.dumps(obj).encode() if obj is not None else b"")


def page(*tweets):
    return 200, {"data": list(tweets)}


class Base(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.TemporaryDirectory()
        self.data = Path(self.d.name) / "data"
        self.data.mkdir()
        self.tok = Path(self.d.name) / "x-oauth.json"
        self.notes = []
        conn = store.open_db(self.data / "state.sqlite")
        self.hid = self.add_handoff(conn, MAIN, sent_at=(POSTED + timedelta(hours=5)).isoformat())  # sent_at はずれていてよい
        conn.close()

    def tearDown(self):
        self.d.cleanup()

    def add_handoff(self, conn, main_id, state="sent", sent_at=None):
        now = "2026-12-02T00:00:00+00:00"
        cur = conn.execute(
            "insert into handoffs(candidate_id, decision_id, url_key, draft_version, digest, scheduled_at, state, external_link,"
            " sent_at, created_at, updated_at) values (1, 1, ?, 1, 'd', ?, ?, ?, ?, ?, ?)",
            (f"u{main_id}", now, state, f"https://x.com/1614776054866120705/status/{main_id}", sent_at, now, now))
        return cur.lastrowid

    def write_tok(self, exp_delta=timedelta(hours=1), now=None):
        now = now or POSTED
        xapi.write_token({"access_token": "AT", "refresh_token": "RT", "expires_at": (now + exp_delta).isoformat(),
                          "user_id": "1614776054866120705", "username": "fsm_shimizu"}, self.tok)

    def run_tick(self, now, fake, client=lambda: ("CID", SECRET), followers_done=True):
        if followers_done:  # 投稿の数字の試験では、その日のフォロワー数を取り済みにしておく（フォロワー数は FollowersTest で見る）
            conn = store.open_db(self.data / "state.sqlite")
            store.add_follower_count(conn, now, 1)
            conn.close()
        return metrics.tick(data_dir=self.data, now=now, notifier=self.notes.append, token_path=self.tok,
                            base="http://127.0.0.1:9", transport=fake, client=client)

    def rows(self):
        conn = sqlite3.connect(self.data / "state.sqlite")
        conn.row_factory = sqlite3.Row
        try:
            return {r["kind"]: dict(r) for r in conn.execute("select * from post_metrics where handoff_id=?", (self.hid,))}
        finally:
            conn.close()


def me_reply(followers=1234):
    return 200, {"data": {"id": "1614776054866120705", "username": "fsm_shimizu", "public_metrics": {"followers_count": followers}}}


class FollowersTest(Base):
    """フォロワー数は日本時間の 9 時以降に 1 日 1 回（SPEC_analytics 7 節）。"""

    def setUp(self):
        super().setUp()
        conn = store.open_db(self.data / "state.sqlite")
        conn.execute("update handoffs set state='failed'")  # 投稿の数字の取り直しが無い日にする
        conn.close()

    def counts(self):
        conn = store.open_db(self.data / "state.sqlite")
        try:
            return store.follower_counts(conn, "2000-01-01")
        finally:
            conn.close()

    def test_reads_once_a_day_after_9_jst(self):
        now = datetime(2026, 12, 4, 0, 30, tzinfo=timezone.utc)  # 日本時間 9:30
        self.write_tok(now=now)
        f = FakeX(me_reply(1234))
        r = self.run_tick(now, f, followers_done=False)
        self.assertEqual(r["followers"], 1234)
        self.assertIn("/2/users/me?user.fields=public_metrics", f.calls[0][1])
        f2 = FakeX(me_reply(1300))
        r2 = self.run_tick(now + timedelta(hours=3), f2, followers_done=False)
        self.assertNotIn("followers", r2)
        self.assertEqual(f2.calls, [])  # 同じ日は読み直さない
        self.assertEqual(self.counts(), [{"day": "2026-12-04", "count": 1234}])

    def test_not_before_9_jst(self):
        now = datetime(2026, 12, 3, 23, 0, tzinfo=timezone.utc)  # 日本時間 8:00
        self.write_tok(now=now)
        f = FakeX(me_reply())
        r = self.run_tick(now, f, followers_done=False)
        self.assertEqual(f.calls, [])
        self.assertNotIn("followers", r)

    def test_temporary_failure_writes_nothing_and_does_not_notify(self):
        now = datetime(2026, 12, 4, 1, 0, tzinfo=timezone.utc)
        self.write_tok(now=now)
        r = self.run_tick(now, FakeX((429, {})), followers_done=False)
        self.assertNotIn("followers", r)
        self.assertEqual(self.counts(), [])
        self.assertEqual(self.notes, [])

    def test_auth_failure_on_followers_does_not_stop_post_metrics(self):
        conn = store.open_db(self.data / "state.sqlite")
        conn.execute("update handoffs set state='sent'")  # 投稿の数字の取り直しがある日
        conn.close()
        now = POSTED + timedelta(hours=1, minutes=5)
        self.write_tok(now=now)
        for status in (401, 403):
            with self.subTest(status=status):
                conn = store.open_db(self.data / "state.sqlite")
                conn.execute("delete from post_metrics")
                conn.close()
                f = FakeX((status, {}), page(tweet(REPLY, 8, ref=MAIN, url_clicks=2), tweet(MAIN, 31)))
                r = self.run_tick(now, f, followers_done=False)
                self.assertEqual(r["written"], 1)  # フォロワー数が読めなくても投稿の数字は取る
                self.assertNotIn("followers", r)
                self.assertIn("/2/users/me", f.calls[0][1])

    def test_count_since_includes_the_last_day_before(self):
        conn = store.open_db(self.data / "state.sqlite")
        for day, n in (("2026-11-01", 100), ("2026-11-30", 110), ("2026-12-01", 112)):
            conn.execute("insert into follower_counts(day, count, fetched_at) values (?,?,'x')", (day, n))
        self.assertEqual(store.follower_counts(conn, "2026-12-01"), [{"day": "2026-11-30", "count": 110}, {"day": "2026-12-01", "count": 112}])
        conn.close()


class TickTest(Base):
    def test_a9_no_token_file_calls_nothing(self):
        f = FakeX()
        self.assertEqual(self.run_tick(POSTED + timedelta(hours=2), f), {"skipped": "no-token"})
        self.assertEqual(f.calls, [])
        self.assertEqual(self.notes, [])

    def test_a1_writes_1h_once_with_window_from_snowflake(self):
        now = POSTED + timedelta(hours=1, minutes=5)
        self.write_tok(now=now)
        f = FakeX(page(tweet(REPLY, 8, ref=MAIN, url_clicks=2), tweet(MAIN, 31)))
        r = self.run_tick(now, f)
        self.assertEqual(r["written"], 1)
        row = self.rows()["1h"]
        self.assertEqual((row["ok"], row["impressions"], row["reposts"], row["profile_clicks"], row["reply_url_clicks"]),
                         (1, 31, 2, 4, 2))
        self.assertIsNone(row["url_clicks"])  # URL の無い本体に url_link_clicks は無い（K1）
        url = f.calls[0][1]
        start = (POSTED - timedelta(minutes=1)).strftime("%Y-%m-%dT%H%%3A%M%%3A%S")
        self.assertIn(f"start_time={start}", url)
        self.assertIn("max_results=100", url)
        self.run_tick(now + timedelta(minutes=30), FakeX(default=page(tweet(MAIN, 99))))
        self.assertEqual(self.rows()["1h"]["impressions"], 31)  # 増えない・上書きしない

    def test_a2_catch_up_writes_latest_only_and_closes_missed(self):
        now = POSTED + timedelta(days=7, hours=2)   # 1h・1d は締め切りを過ぎ、7d は締め切り前
        self.write_tok(now=now)
        self.run_tick(now, FakeX(page(tweet(MAIN, 50))))
        r = self.rows()
        self.assertEqual((r["7d"]["ok"], r["7d"]["impressions"]), (1, 50))
        self.assertEqual((r["1h"]["ok"], r["1d"]["ok"]), (0, 0))
        self.assertIsNone(r["1h"]["impressions"])

    def test_a2_two_open_kinds_latest_gets_numbers(self):
        now = POSTED + timedelta(days=1, hours=1)  # 1h は締め切り（1h+24h）を過ぎた直後、1d は締め切り前
        self.write_tok(now=now)
        self.run_tick(now - timedelta(minutes=10), FakeX(page(tweet(MAIN, 40))))  # 1h+24h の 5 分前：1h と 1d が開いている
        r = self.rows()
        self.assertEqual((r["1d"]["ok"], r["1h"]["ok"]), (1, 0))

    def test_a2_after_hard_end_29d_is_not_read(self):
        now = POSTED + timedelta(days=29, hours=13)
        self.write_tok(now=now)
        f = FakeX()
        self.run_tick(now, f)
        self.assertEqual(f.calls, [])
        self.assertEqual({k: v["ok"] for k, v in self.rows().items()}, {"1h": 0, "1d": 0, "7d": 0, "29d": 0})

    def test_a3_missing_main_writes_nothing_and_keeps_others(self):
        now = POSTED + timedelta(hours=1, minutes=5)
        self.write_tok(now=now)
        self.run_tick(now, FakeX(page(tweet(MAIN, 31))))
        self.run_tick(POSTED + timedelta(days=1, minutes=5), FakeX(page()))
        r = self.rows()
        self.assertEqual(set(r), {"1h"})
        self.assertEqual(r["1h"]["impressions"], 31)

    def test_a4_refresh_before_use_and_auth_notice_once(self):
        now = POSTED + timedelta(hours=1, minutes=5)
        self.write_tok(exp_delta=timedelta(minutes=1), now=now)
        f = FakeX((200, {"access_token": "AT2", "refresh_token": "RT2", "expires_in": 7200}), page(tweet(MAIN, 31)))
        self.run_tick(now, f)
        self.assertEqual(xapi.read_token(self.tok)["refresh_token"], "RT2")
        self.assertEqual(f.calls[1][3]["Authorization"], "Bearer AT2")
        # 更新が 401 → 通知は 1 回、次の回も出さない
        self.write_tok(exp_delta=timedelta(minutes=1), now=now)
        later = POSTED + timedelta(days=1, minutes=5)
        self.write_tok(exp_delta=-timedelta(minutes=1), now=later)
        self.run_tick(later, FakeX((401, {"error": "invalid_request"})))
        self.run_tick(later + timedelta(minutes=30), FakeX((401, {"error": "invalid_request"})))
        self.assertEqual(self.notes, [metrics.N_AUTH])
        # 読み取りが 1 回通ると印が消える
        self.write_tok(now=later + timedelta(hours=1))
        self.run_tick(later + timedelta(hours=1), FakeX(page(tweet(MAIN, 60))))
        conn = store.open_db(self.data / "state.sqlite")
        self.assertIsNone(store.get_metrics_settings(conn)["metrics_notice"])
        self.assertIsNotNone(store.get_metrics_settings(conn)["metrics_last_ok_at"])
        conn.close()

    def test_a5_403_after_refresh_is_refused_not_auth(self):
        now = POSTED + timedelta(hours=1, minutes=5)
        self.write_tok(now=now)
        f = FakeX((403, {"title": "Client Forbidden"}), (200, {"access_token": "AT2", "refresh_token": "RT2", "expires_in": 7200}),
                  (403, {"title": "Client Forbidden"}))
        r = self.run_tick(now, f)
        self.assertEqual(r["stopped"], "refused")
        self.assertEqual(self.notes, [metrics.N_REFUSED.format("403・Client Forbidden")])

    def test_a5_other_failures(self):
        now = POSTED + timedelta(hours=1, minutes=5)
        for status, obj, stopped in ((400, {"title": "Invalid Request"}, "refused"), (500, None, "refused"),
                                     (200, {"data": "x"}, "refused"), (429, None, "ratelimit")):
            with self.subTest(status=status):
                self.notes.clear()
                conn = store.open_db(self.data / "state.sqlite")
                store.set_metrics_setting(conn, "metrics_notice", None, now)
                conn.close()
                self.write_tok(now=now)
                r = self.run_tick(now, FakeX((status, obj)))
                self.assertEqual(r["stopped"], stopped)
                self.assertEqual(len(self.notes), 0 if stopped == "ratelimit" else 1)
                self.assertEqual(self.rows(), {})

    def test_a6_two_replies_leave_reply_column_null(self):
        now = POSTED + timedelta(hours=1, minutes=5)
        self.write_tok(now=now)
        self.run_tick(now, FakeX(page(tweet(MAIN, 31), tweet("1", ref=MAIN, url_clicks=1), tweet("2", ref=MAIN, url_clicks=1))))
        row = self.rows()["1h"]
        self.assertEqual((row["impressions"], row["reply_url_clicks"]), (31, None))

    def test_a8_bad_mode_is_auth_and_no_secret_anywhere(self):
        now = POSTED + timedelta(hours=1, minutes=5)
        self.write_tok(now=now)
        os.chmod(self.tok, 0o644)
        f = FakeX()
        r = self.run_tick(now, f)
        self.assertEqual((r["stopped"], f.calls), ("auth", []))
        self.assertEqual(self.notes, [metrics.N_AUTH])
        os.chmod(self.tok, 0o600)
        self.write_tok(exp_delta=-timedelta(minutes=1), now=now)
        self.run_tick(now, FakeX((400, {"error": "invalid_grant"})))
        blob = json.dumps([self.notes, self.rows()], ensure_ascii=False)
        conn = sqlite3.connect(self.data / "state.sqlite")
        blob += json.dumps(conn.execute("select * from settings").fetchall())
        conn.close()
        self.assertNotIn(SECRET, blob)
        self.assertNotIn("RT", [x for x in blob.split('"') if x == "RT"])

    def test_client_unreadable_is_auth(self):
        now = POSTED + timedelta(hours=1, minutes=5)
        self.write_tok(exp_delta=-timedelta(minutes=1), now=now)

        def bad():
            raise xapi.ClientError("x")
        r = self.run_tick(now, FakeX(), client=bad)
        self.assertEqual(r["stopped"], "client")
        self.assertEqual(self.notes, [metrics.N_CLIENT])  # 許可のやり直しでは直らないので、許可が使えないとは分ける

    def test_transport_failure_is_quiet_like_429(self):
        now = POSTED + timedelta(hours=1, minutes=5)
        self.write_tok(now=now)

        def down(*a):
            raise OSError("down")
        r = self.run_tick(now, down)
        self.assertEqual((r["stopped"], self.notes, self.rows()), ("transport", [], {}))

    def test_notice_again_when_kind_changes(self):
        now = POSTED + timedelta(hours=1, minutes=5)
        self.write_tok(now=now)
        self.run_tick(now, FakeX((400, {"title": "Invalid Request"})))
        os.chmod(self.tok, 0o644)
        self.run_tick(now, FakeX())
        self.assertEqual(self.notes, [metrics.N_REFUSED.format("400・Invalid Request"), metrics.N_AUTH])

    def test_lock_held_skips(self):
        now = POSTED + timedelta(hours=2)
        self.write_tok(now=now)
        from x_curator.send import flock
        with flock(self.data / "metrics.lock", 0):
            self.assertEqual(self.run_tick(now, FakeX()), {"skipped": "locked"})

    def test_a12_no_write_transaction_while_calling_x(self):
        now = POSTED + timedelta(hours=1, minutes=5)
        self.write_tok(now=now)
        wrote = {}

        def fake(method, url, body, headers, timeout):
            def other():  # 取り込みが X を待つ間に、別の接続（send --tick の役）が書ける
                c = store.open_db(self.data / "state.sqlite")
                c.execute("pragma busy_timeout=100")
                c.execute("update handoffs set updated_at='w' where id=?", (self.hid,))
                wrote["ok"] = True
                c.close()
            t = threading.Thread(target=other)
            t.start()
            t.join()
            return 200, json.dumps({"data": [tweet(MAIN, 31)]}).encode()
        self.run_tick(now, fake)
        self.assertTrue(wrote.get("ok"))

    def test_only_sent_with_link(self):
        conn = store.open_db(self.data / "state.sqlite")
        self.add_handoff(conn, "2128293158706360369", state="handed")
        conn.close()
        todo, missed = metrics.plan(store.open_db(self.data / "state.sqlite"), POSTED + timedelta(days=40))
        self.assertEqual(todo, [])
        self.assertEqual({h for h, _ in missed}, {self.hid})


class NoRowMeansRetryTest(Base):
    """読めなかった回は行を書かないので、締め切りまでは毎回読み直せる（2026-12-07 に実測で確かめた）。
    本番で `1h` が 1 本欠けたのは、1Password の読み取りが 24 時間詰まって読む回そのものが無かったため。"""

    def test_unread_kind_is_due_on_every_tick_until_the_deadline(self):
        conn = store.open_db(self.data / "state.sqlite")
        try:
            for after in (timedelta(hours=1, minutes=5), timedelta(hours=12), timedelta(hours=24, minutes=30)):
                with self.subTest(after=after):
                    todo, missed = metrics.plan(conn, POSTED + after)
                    self.assertIn((self.hid, "1h"), [(t["hid"], t["kind"]) for t in todo] + [(t["hid"], k) for t in todo for k in t["older"]])
                    self.assertEqual(missed, [])
            todo, missed = metrics.plan(conn, POSTED + timedelta(hours=25, minutes=5))
            self.assertEqual(missed, [(self.hid, "1h")])  # 締め切りを過ぎたら読まずに ok=0
        finally:
            conn.close()

    def test_deadline_row_is_not_read_again(self):
        conn = store.open_db(self.data / "state.sqlite")
        try:
            store.add_post_metric(conn, self.hid, "1h", False, POSTED + timedelta(hours=25, minutes=5), detail=metrics.D_MISSED)
            todo, missed = metrics.plan(conn, POSTED + timedelta(hours=25, minutes=35))
            kinds = [t["kind"] for t in todo] + [k for t in todo for k in t["older"]]
            self.assertNotIn("1h", kinds)  # 行があるので読み直さない（この回は 1d が読まれる）
            self.assertEqual(missed, [])
        finally:
            conn.close()


class SnowflakeTest(unittest.TestCase):
    def test_matches_created_at(self):  # K1 の実物：created_at 2026-12-02T09:00:08Z
        self.assertLess(abs((metrics.posted_at(MAIN) - datetime(2026, 12, 2, 9, 0, 8, tzinfo=timezone.utc)).total_seconds()), 1.5)


class StoreV4Test(unittest.TestCase):
    def test_a10_v3_to_v4_keeps_rows_and_backs_up(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "state.sqlite"
            conn = sqlite3.connect(p)
            for v in (1, 2, 3):
                for sql in store.MIGRATIONS[v]:
                    conn.execute(sql)
            conn.execute("insert into settings(key, value, updated_at) values ('k', '1', 'x')")
            conn.execute("pragma user_version=3")
            conn.commit()
            conn.close()
            conn = store.open_db(p)
            self.assertEqual(conn.execute("pragma user_version").fetchone()[0], store.SCHEMA_VERSION)
            self.assertEqual(conn.execute("select count(*) from settings").fetchone()[0], 1)
            self.assertEqual(conn.execute("select count(*) from post_metrics").fetchone()[0], 0)
            conn.close()
            self.assertTrue(any(f"before-v{store.SCHEMA_VERSION}" in x.name for x in (Path(d) / "backups").iterdir()))

    def test_v4_to_v5_keeps_metrics_and_adds_follower_and_push_tables(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "state.sqlite"
            conn = sqlite3.connect(p)
            for v in (1, 2, 3, 4):
                for sql in store.MIGRATIONS[v]:
                    conn.execute(sql)
            conn.execute("insert into post_metrics(handoff_id, kind, ok, fetched_at) values (1, '1h', 1, 'x')")
            conn.execute("pragma user_version=4")
            conn.commit()
            conn.close()
            conn = store.open_db(p)
            self.assertEqual(conn.execute("pragma user_version").fetchone()[0], store.SCHEMA_VERSION)
            self.assertEqual(conn.execute("select count(*) from post_metrics").fetchone()[0], 1)
            for t in ("follower_counts", "push_subs", "push_sent"):
                self.assertEqual(conn.execute(f"select count(*) from {t}").fetchone()[0], 0)
            conn.close()
            self.assertTrue(any(f"before-v{store.SCHEMA_VERSION}" in x.name for x in (Path(d) / "backups").iterdir()))

    def test_latest_is_newest_ok_kind(self):
        with tempfile.TemporaryDirectory() as d:
            conn = store.open_db(Path(d) / "s.sqlite")
            now = datetime(2026, 12, 3, tzinfo=timezone.utc)
            store.add_post_metric(conn, 1, "1h", True, now, {"impressions": 5})
            store.add_post_metric(conn, 1, "1d", True, now, {"impressions": 9})
            store.add_post_metric(conn, 1, "7d", False, now, {"impressions": 99}, detail="x")
            self.assertEqual(store.latest_post_metric(conn, 1)["impressions"], 9)
            self.assertIsNone(store.post_metrics_of(conn, 1)[2]["impressions"])
            self.assertFalse(store.add_post_metric(conn, 1, "1h", True, now, {"impressions": 1}))
            conn.close()


if __name__ == "__main__":
    unittest.main()
