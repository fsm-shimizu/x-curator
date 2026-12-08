"""SPEC 3.9 の毎朝の実行の試験（A2・A13・A14・A24 と m15 の 60 分の打ち切り・running の後始末）。取得・LLM・通知は偽物。"""
import fcntl
import json
import tempfile
import time
import unittest
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from x_curator import run, select, store

JST = ZoneInfo("Asia/Tokyo")
R = Path(__file__).resolve().parents[1]
FIX = R / "tests/fixtures/sources"
NOW = datetime(2026, 12, 2, 9, 0, tzinfo=JST)  # lobsters の fixtures の 23 本が 24〜72 時間の範囲に入る時刻
SOURCES = [
    {"id": "lobsters", "kind": "lobsters", "url": "https://lobste.rs/hottest.json", "window": "24-72h", "min_score": 0},
    {"id": "broken", "kind": "feed", "url": "https://broken.example/feed", "window": "prev_day", "min_score": None},
]
DRAFT = {"head": "要旨", "opinion": "意見。", "points": "・a\n・b", "derived_numbers": [], "body_insufficient": False}


def envelope(out=None, is_error=False, result=""):
    return json.dumps({"is_error": is_error, "result": result, "structured_output": out,
                       "modelUsage": {"m": {}}, "usage": {"input_tokens": 1}})


class Fakes:
    """偽の取得・LLM・通知。fail_draft_at（何回目の下書きで失敗するか）などで振る舞いを変える。"""

    def __init__(self, limit_at=None, crash_draft_at=None, crash_body_at=None, select_bad=False, slow=0, bad_drafts=None):
        self.limit_at, self.crash_draft_at, self.crash_body_at = limit_at, crash_draft_at, crash_body_at
        self.bad_drafts = bad_drafts or {}  # 何回目の下書きで、どの出力を返すか
        self.select_bad, self.slow = select_bad, slow
        self.calls, self.notes, self.bodies, self.drafts = [], [], 0, 0

    def fetch_source(self, entry, url):
        if entry["id"] == "broken":
            raise OSError("落ちている")
        return (FIX / "lobsters.json").read_bytes()

    def fetch_article(self, url):
        self.bodies += 1
        if self.crash_body_at and self.bodies == self.crash_body_at:
            raise KeyboardInterrupt
        return {"ok": True, "text": "<article>" + ("本文 " * 900) + "</article>", "final_url": url, "status": 200, "error": None}

    def runner(self, argv, stdin, timeout, cwd):
        self.calls.append(argv[argv.index("--model") + 1])
        if self.slow:
            time.sleep(self.slow)
        if argv[argv.index("--model") + 1] == "sonnet":
            keys = [x["url_key"] for x in json.loads(stdin)]
            items = [{"url_key": k, "area": "開発", "excluded_reason": None, "rank": i + 1} for i, k in enumerate(keys)]
            if self.select_bad == "drift":  # 1 本欠けて、入力に無い 1 本が混ざる（2026-12-05 run 18 の形）
                items = items[:-1] + [{**items[0], "url_key": "https://elsewhere.example/history"}]
            elif self.select_bad:  # 入力に無い url_key ばかり（出力が壊れた）
                items = [{**it, "url_key": it["url_key"] + "#x"} for it in items]
            return 0, envelope({"items": items}), ""
        self.drafts += 1
        if self.crash_draft_at and self.drafts == self.crash_draft_at:
            raise KeyboardInterrupt
        if self.limit_at and self.drafts >= self.limit_at:
            return 1, envelope(is_error=True, result="Claude usage limit reached"), ""
        return 0, envelope(self.bad_drafts.get(self.drafts, DRAFT)), ""

    def notifier(self, text):
        self.notes.append(text)


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.data = Path(self.tmp.name) / "data"

    def tearDown(self):
        self.tmp.cleanup()

    def daily(self, f, now=NOW, timeout_s=0):
        return run.daily(data_dir=self.data, now=now, sources=SOURCES, fetch_source=f.fetch_source,
                         fetch_article=f.fetch_article, runner=f.runner, notifier=f.notifier, code_version="abc",
                         timeout_s=timeout_s, sleep=lambda s: None)

    def db(self):
        return store.open_db(self.data / "state.sqlite")

    def runs(self):
        c = self.db()
        try:
            return [dict(r) for r in c.execute("select * from runs order by id")]
        finally:
            c.close()

    def one(self, sql, *a):
        c = self.db()
        try:
            return c.execute(sql, a).fetchone()[0]
        finally:
            c.close()


class TestDaily(Base):
    def test_full_flow_and_a2(self):
        f = Fakes()
        self.assertEqual(self.daily(f), 0)
        r = self.runs()[-1]
        self.assertEqual((r["status"], r["kind"], r["code_version"], r["day"]), ("ok", "daily", "abc", "2026-12-02"))
        counts = json.loads(r["counts"])
        self.assertEqual(counts["sources"]["broken"]["items"], 0)
        self.assertIn("落ちている", counts["sources"]["broken"]["error"])
        self.assertGreater(counts["sources"]["lobsters"]["items"], 0)
        n = self.one("select count(*) from candidates")
        self.assertEqual(n, min(select.PICK, counts["sources"]["lobsters"]["items"]))
        self.assertEqual(self.one("select count(*) from drafts"), n)
        self.assertEqual(f.notes, [f"候補 {n} 本・下書き {n} 本"])
        text = self.one("select text from drafts limit 1")
        self.assertEqual(text, "要旨\n\n意見。\n\n▼ 要点\n・a。\n・b。")
        self.assertTrue(list((self.data / "backups").glob("state-*.sqlite")))

    def test_manual_candidate_before_daily_does_not_skip_sources(self):
        """6 時より前に URL を渡して足した候補があっても、毎朝の実行は情報源を読む（2026-12-04 の朝の取りこぼし）。
        同じ記事は重ねず、毎朝の候補は手の候補の後ろに並ぶ。"""
        self.data.mkdir(parents=True)
        arts = run.read_source(SOURCES[0], (FIX / "lobsters.json").read_bytes(), NOW, fetch_page=None)
        dup = select.url_key(arts[0]["source_url"])
        c = self.db()
        store.add_manual(c, "https://manual.example/a", "https://manual.example/a", "2026-12-02", NOW)
        store.add_manual(c, arts[0]["source_url"], dup, "2026-12-02", NOW)
        c.close()
        f = Fakes()
        self.assertEqual(self.daily(f), 0)
        counts = json.loads(self.runs()[-1]["counts"])
        self.assertGreater(counts["sources"]["lobsters"]["items"], 0)
        self.assertIn("sonnet", f.calls)
        self.assertEqual(self.one("select count(*) from candidates where url_key=?", dup), 1)
        self.assertEqual(self.one("select min(rank) from candidates where area != ?", store.MANUAL_AREA), 3)
        self.assertGreater(self.one("select count(*) from candidates"), 2)

    def test_a13_success_then_skipped(self):
        self.daily(Fakes())
        f = Fakes()
        self.daily(f)
        self.assertEqual((self.runs()[-1]["status"], self.runs()[-1]["reason"]), ("skipped", "成功済み"))
        self.assertEqual(f.calls, [])

    def test_a13_lock_held_is_skipped(self):
        self.data.mkdir(parents=True)
        c = self.db()
        c.execute("insert into runs(day, kind, started_at, status) values ('2026-12-02','daily','2026-11-30T00:00:00+00:00','running')")
        c.close()
        with open(self.data / "run.lock", "w") as fh:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.daily(Fakes())
        rows = self.runs()
        self.assertEqual((rows[0]["status"], rows[-1]["status"], rows[-1]["reason"]), ("running", "skipped", "二重起動"))

    def test_a13_continue_after_crash_and_running_cleanup(self):
        f = Fakes(crash_draft_at=2)
        with self.assertRaises(KeyboardInterrupt):
            self.daily(f)
        self.assertEqual(self.runs()[-1]["status"], "running")
        c = self.db()
        c.execute("insert into runs(day, kind, started_at, status) values ('2026-12-02','check','2026-11-30T00:00:00+00:00','running')")
        c.close()
        g = Fakes()
        self.assertEqual(self.daily(g), 0)
        rows = self.runs()
        self.assertEqual((rows[0]["status"], rows[0]["reason"]), ("failed", "途中で終了"))
        self.assertEqual([r["status"] for r in rows if r["kind"] == "check"], ["running"])
        self.assertNotIn("sonnet", g.calls)
        self.assertLessEqual(self.one("select count(*) from llm_calls"), select.CALLS_PER_DAY)
        self.assertEqual(self.one("select count(*) from candidates where draft_status='pending'"), 0)

    def test_a24_crash_during_bodies_continues_from_bodies(self):
        f = Fakes(crash_body_at=3)
        with self.assertRaises(KeyboardInterrupt):
            self.daily(f)
        n = self.one("select count(*) from candidates")
        self.assertEqual(self.one("select count(*) from candidates where body_status='pending'"), n - 2)
        g = Fakes()
        self.daily(g)
        self.assertNotIn("sonnet", g.calls)
        self.assertEqual(g.bodies, n - 2)
        self.assertEqual(self.one("select count(*) from candidates where body_status='pending'"), 0)

    def test_limit_marks_rest_and_notifies(self):
        f = Fakes(limit_at=2)
        self.assertEqual(self.daily(f), 0)
        n = self.one("select count(*) from candidates")
        self.assertEqual(self.one("select count(*) from candidates where draft_status='limit'"), n - 1)
        self.assertEqual(f.notes, [f"候補 {n} 本・下書き 1 本（上限で {n - 1} 本を作れませんでした）"])
        self.assertEqual(json.loads(self.runs()[-1]["counts"])["limit"], n - 1)

    def test_zero_drafts_notifies(self):
        f = Fakes(limit_at=1)
        self.daily(f)
        n = self.one("select count(*) from candidates")
        self.assertEqual(f.notes, [f"下書きを作れませんでした（候補 {n} 本）（上限で {n} 本を作れませんでした）"])

    def test_run_timeout_is_120_minutes(self):
        import inspect
        self.assertEqual(inspect.signature(run.daily).parameters["timeout_s"].default, 7200)
        main = (Path(run.__file__).parent / "__main__.py").read_text(encoding="utf-8")
        self.assertNotIn("timeout_s=", main)  # 本番の起動が既定の 120 分を上書きしない

    def test_check_does_not_alert_while_daily_is_running(self):
        self.data.mkdir(parents=True, exist_ok=True)
        c = self.db()
        c.execute("insert into runs(day, kind, started_at, status) values ('2026-12-02','daily','2026-12-01T21:00:00+00:00','running')")
        c.close()
        notes = []
        run.check(data_dir=self.data, now=NOW, notifier=notes.append)
        self.assertEqual(notes, [])

    def test_call_cap(self):
        c = self.db() if (self.data / "state.sqlite").exists() else None
        self.data.mkdir(parents=True, exist_ok=True)
        c = self.db()
        for _ in range(select.CALLS_PER_DAY - 4):
            c.execute("insert into llm_calls(day, purpose, model, result) values ('2026-12-02','draft','opus','failed')")
        c.close()
        f = Fakes()
        self.daily(f)
        self.assertEqual(self.one("select count(*) from llm_calls"), select.CALLS_PER_DAY)
        self.assertGreater(self.one("select count(*) from candidates where draft_status='limit'"), 0)

    def test_select_drift_still_makes_candidates(self):
        f = Fakes(select_bad="drift")
        self.assertEqual(self.daily(f), 0)
        run = self.runs()[-1]
        self.assertEqual(run["status"], "ok")
        self.assertEqual(json.loads(run["counts"])["select_issues"], {"extra": 1, "missing": 1})
        self.assertGreater(self.one("select count(*) from candidates"), 0)
        self.assertEqual(self.one("select count(*) from drops where reason='判定漏れ'"), 1)

    def test_select_failure(self):
        f = Fakes(select_bad=True)
        self.assertEqual(self.daily(f), 1)
        self.assertEqual(self.runs()[-1]["status"], "failed")
        self.assertEqual(self.one("select count(*) from candidates"), 0)
        self.assertEqual(f.notes, ["x-curator の朝の実行が失敗しました"])

    def test_timeout_during_source_fetch_is_not_swallowed(self):
        f = Fakes()
        orig = f.fetch_source

        def slow_source(entry, url):
            time.sleep(2)
            return orig(entry, url)
        f.fetch_source = slow_source
        self.assertEqual(self.daily(f, timeout_s=1), 1)
        self.assertEqual((self.runs()[-1]["status"], self.runs()[-1]["reason"]), ("failed", "時間切れ"))
        self.assertEqual(f.calls, [])

    def test_all_sources_failing_is_a_failed_run(self):
        f = Fakes()
        f.fetch_source = lambda entry, url: (_ for _ in ()).throw(OSError("全部落ちている"))
        self.assertEqual(self.daily(f), 1)
        self.assertEqual((self.runs()[-1]["status"], self.runs()[-1]["reason"]), ("failed", "すべての情報源の取得に失敗"))
        self.assertEqual(f.calls, [])
        self.assertEqual(f.notes, ["x-curator の朝の実行が失敗しました"])

    def test_timeout(self):
        f = Fakes(slow=2)
        self.assertEqual(self.daily(f, timeout_s=1), 1)
        self.assertEqual((self.runs()[-1]["status"], self.runs()[-1]["reason"]), ("failed", "時間切れ"))


class TestUnusableDrafts(Base):
    """本文が足りない下書きを候補に出さない（2026-12-04 23:05 清水さん「この状態で候補にあがらないようにしてほしい」）。"""

    def test_declared_and_needs_check_drafts_become_no_body_and_leave_the_candidate_tab(self):
        short = {"head": "", "opinion": "", "points": "", "derived_numbers": [], "body_insufficient": True}
        marked = {**DRAFT, "head": "【要確認】元記事の本文が取得できておらず、中身が不明。"}
        f = Fakes(bad_drafts={1: short, 2: marked})
        self.assertEqual(self.daily(f), 0)
        c = self.db()
        try:
            rows = c.execute("select id, body_status, body_reason from candidates order by rank").fetchall()
            self.assertEqual([tuple(r)[1:] for r in rows[:2]], [("none", "本文が足りない"), ("none", "下書きに要確認")])
            self.assertEqual(rows[2]["body_status"], "ok")  # 3 本目からは普段どおり
            bad = {rows[0]["id"], rows[1]["id"]}
            self.assertEqual(c.execute(f"select count(*) from drafts where candidate_id in ({rows[0]['id']},{rows[1]['id']})").fetchone()[0], 0)
            self.assertEqual({store.state_of(c, i) for i in bad}, {"本文なし"})
            view = store.day_view(c, self.data, "2026-12-02", NOW)
            shown = {i["id"] for k in ("candidates", "adopted", "scheduled", "posted") for i in view[k]}
            self.assertFalse(bad & shown)
            self.assertIn(rows[2]["id"], shown)  # 前提: 普段の候補は出ている
            n = len(rows)
        finally:
            c.close()
        self.assertEqual(f.notes, [f"候補 {n} 本・下書き {n - 2} 本"])


class TestCheck(Base):
    def test_a14(self):
        f = Fakes()
        run.check(data_dir=self.data, now=NOW, notifier=f.notifier)
        self.assertEqual(len(f.notes), 1)
        self.daily(Fakes())
        g = Fakes()
        run.check(data_dir=self.data, now=NOW, notifier=g.notifier)
        self.assertEqual(g.notes, [])
        self.assertEqual(self.one("select count(*) from runs where kind='check'"), 2)

    def test_check_rows_do_not_count_as_success(self):
        f = Fakes()
        run.check(data_dir=self.data, now=NOW, notifier=f.notifier)
        run.check(data_dir=self.data, now=NOW, notifier=f.notifier)
        self.assertEqual(len(f.notes), 2)


if __name__ == "__main__":
    unittest.main()


class TestGrokThroughDaily(TestDaily):
    """config/llm.json の grok が、毎朝の実行の選ぶ段と下書きの両方まで届くこと（届かないと黙って claude で動く）。"""

    def test_grok_config_reaches_every_call(self):
        bins = []

        class G(Fakes):
            def runner(inner, argv, stdin, timeout, cwd):
                bins.append(argv[0])
                body = Path(argv[argv.index("--prompt-file") + 1]).read_text(encoding="utf-8")
                model = argv[argv.index("--model") + 1]
                if model == "grok-sel":
                    keys = [x["url_key"] for x in json.loads(body)]
                    out = {"items": [{"url_key": k, "area": "開発", "excluded_reason": None, "rank": i + 1} for i, k in enumerate(keys)]}
                else:
                    out = {"head": "要旨", "opinion": "意見。", "points": "・a", "derived_numbers": [], "body_insufficient": False}
                return 0, json.dumps({"structuredOutput": out, "modelUsage": {model: {}}}), ""
        cfg = {"provider": "grok", "bin": "/x/grok", "models": {"select": "grok-sel", "draft": "grok-draft"}}
        f = G()
        rc = run.daily(data_dir=self.data, now=NOW, sources=SOURCES, fetch_source=f.fetch_source, fetch_article=f.fetch_article,
                       runner=f.runner, notifier=f.notifier, code_version="abc", timeout_s=0, sleep=lambda s: None, llm_config=cfg)
        self.assertEqual(rc, 0)
        self.assertGreater(len(bins), 1)
        self.assertEqual(set(bins), {"/x/grok"})
        self.assertEqual({r[0] for r in self.db().execute("select model from llm_calls")}, {"grok-sel", "grok-draft"})


# 既存の試験を 2 回流さないよう、上の 1 本だけを TestDaily に移す
TestDaily.test_grok_config_reaches_every_call = TestGrokThroughDaily.test_grok_config_reaches_every_call
del TestGrokThroughDaily


class TestMore(Base):
    """run --more：今日の候補が PICK 本に足りないとき、判定に回らなかった記事（drops の「上限」）を判定して足す。"""

    def more(self, f):
        return run.more(data_dir=self.data, now=NOW, fetch_article=f.fetch_article, runner=f.runner, notifier=f.notifier,
                        code_version="abc", timeout_s=0)

    def test_tops_up_from_cut_articles(self):
        old = (select.CUT, select.PICK)
        select.CUT, select.PICK = 5, 8
        try:
            f = Fakes()
            self.assertEqual(self.daily(f), 0)
            cut = self.one("select count(*) from drops where reason='上限'")
            self.assertGreater(cut, 3)  # 前提：判定に回らなかった記事が足す数より多い
            self.assertEqual(self.one("select count(*) from candidates"), 5)
            f2 = Fakes()
            self.assertEqual(self.more(f2), 0)
            self.assertEqual(f2.calls.count("sonnet"), 1)
            self.assertEqual(self.one("select count(*) from candidates"), 8)
            c = self.db()
            try:
                ranks = [r[0] for r in c.execute("select rank from candidates order by id")]
                judged = c.execute("select count(*) from judgments j join runs r on r.id=j.run_id where r.kind='more'").fetchone()[0]
            finally:
                c.close()
            self.assertEqual(ranks, [1, 2, 3, 4, 5, 6, 7, 8])  # 足した分は今ある順位の後ろに続く
            self.assertEqual(judged, cut)
            self.assertEqual(self.one("select count(*) from drafts"), 8)
            self.assertEqual(f2.notes, ["候補を 3 本足しました（候補 8 本・下書き 8 本）"])
            self.assertEqual(self.runs()[-1]["kind"], "more")
            f3 = Fakes()  # 2 回目は足りているので判定を呼ばない
            self.assertEqual(self.more(f3), 0)
            self.assertEqual(f3.calls, [])
        finally:
            select.CUT, select.PICK = old

    def test_refuses_without_morning_success(self):
        f = Fakes()
        self.assertEqual(self.more(f), 1)
        self.assertEqual(f.notes, ["今日の朝の実行が成功していないので、追加しませんでした"])
        self.assertEqual(f.calls, [])


class FeedbackFakes(Fakes):
    """選ぶ段の入力の先頭に塊が付いていても、[記事] の後ろの JSON だけを読む偽の LLM。入力を残す。"""

    def __init__(self, **kw):
        super().__init__(**kw)
        self.stdins = []

    def runner(self, argv, stdin, timeout, cwd):
        self.stdins.append((argv[argv.index("--model") + 1], stdin))
        if "[記事]（" in stdin:
            stdin = stdin.split("ちょうど 1 回ずつ返す）\n", 1)[1]
        return super().runner(argv, stdin, timeout, cwd)


class TestFeedbackInRun(Base):
    """SPEC_feedback F6・F7・F9・F12：3 つの入口で実績の塊を 1 回組んで渡し、runs.counts.feedback に残す。"""

    def setUp(self):
        super().setUp()
        from test_feedback import Seed
        self.data.mkdir(parents=True)
        c = self.db()
        s = Seed(c, day="2026-11-30")  # 今日（12/2）の候補に混ざらない日
        for i in range(7):
            s.post(100 + i, text=f"出た版の本文 {i}")
        c.close()

    def stdin_of(self, f, model):
        return [s for m, s in f.stdins if m == model]

    def test_on_adds_blocks_and_records_sha(self):
        f = FeedbackFakes()
        self.assertEqual(self.daily(f), 0)
        sel, drf = self.stdin_of(f, "sonnet"), self.stdin_of(f, "opus")
        self.assertEqual(len(sel), 1)
        self.assertGreater(len(drf), 0)
        self.assertTrue(sel[0].startswith("[出た投稿の読み手の反応]（1 日後。7 本"))
        self.assertTrue(all("[出た投稿と読み手の反応]" in s and "出た版の本文 6" in s for s in drf))
        fb = json.loads(self.runs()[-1]["counts"])["feedback"]
        self.assertEqual((fb["on"], fb["posts"]), (True, 7))
        block = sel[0].split("\n\n[記事]（")[0]
        import hashlib
        self.assertEqual(fb["select_sha256"], hashlib.sha256(block.encode()).hexdigest())
        d = drf[0]
        dblock = d[d.index("[出た投稿と読み手の反応]"):d.index("\n\n[元記事]")]
        self.assertEqual(fb["draft_sha256"], hashlib.sha256(dblock.encode()).hexdigest())

    def test_f6_off_keeps_inputs_and_f9_same_call_count(self):
        from x_curator import feedback
        on = FeedbackFakes()
        self.assertEqual(self.daily(on), 0)
        n_on = self.one("select count(*) from llm_calls")
        self.tearDown()
        self.setUp()
        c = self.db()
        feedback.set_enabled(c, False, NOW)
        c.close()
        off = FeedbackFakes()
        self.assertEqual(self.daily(off), 0)
        n_off = self.one("select count(*) from llm_calls")
        self.assertGreater(n_on, 1)
        self.assertEqual(n_on, n_off)
        sel = self.stdin_of(off, "sonnet")[0]
        self.assertEqual(json.loads(sel)[0].keys() >= {"url_key", "title"}, True)  # 塊の無い、今までどおりの JSON だけ
        self.assertTrue(all("[出た投稿と読み手の反応]" not in s for s in self.stdin_of(off, "opus")))
        self.assertEqual(json.loads(self.runs()[-1]["counts"])["feedback"], {"on": False})

    def test_f7_build_failure_does_not_stop_the_run(self):
        from x_curator import feedback
        old = feedback.window

        def boom(conn):
            raise ValueError("壊れた記録")
        feedback.window = boom
        try:
            f = FeedbackFakes()
            self.assertEqual(self.daily(f), 0)
        finally:
            feedback.window = old
        r = self.runs()[-1]
        self.assertEqual(r["status"], "ok")
        fb = json.loads(r["counts"])["feedback"]
        self.assertEqual(fb["on"], True)
        self.assertIn("ValueError: 壊れた記録", fb["error"])
        self.assertGreater(len(self.stdin_of(f, "opus")), 0)
        self.assertTrue(all("[出た投稿と読み手の反応]" not in s for s in self.stdin_of(f, "opus")))
        self.assertFalse(self.stdin_of(f, "sonnet")[0].startswith("[出た投稿の読み手の反応]"))
        self.assertTrue(f.notes[-1].endswith("（実績の要約を添えられませんでした）"), f.notes)

    def test_rerun_without_select_stage_records_no_select_sha(self):
        """同じ日に判定が済んだ後の実行（選ぶ段を呼ばない）では、select_sha256 を書かない（添えていないので）。"""
        f = FeedbackFakes(limit_at=1)  # 下書きが上限で止まり、その日の毎朝の実行は ok だが判定は残る
        self.assertEqual(self.daily(f), 0)
        c = self.db()
        c.execute("update runs set status='failed' where kind='daily'")  # 成功済みの飛ばしを避け、判定済みの日の再実行にする
        c.close()
        f2 = FeedbackFakes()
        self.assertEqual(self.daily(f2), 0)
        self.assertEqual(self.stdin_of(f2, "sonnet"), [])
        fb = json.loads(self.runs()[-1]["counts"])["feedback"]
        self.assertIsNone(fb["select_sha256"])
        self.assertIsNotNone(fb["draft_sha256"])

    def test_no_articles_left_records_no_select_sha(self):
        """規則の段で記事が 1 本も残らない朝は選ぶ段を呼ばないので、select_sha256 を書かない。"""
        f = FeedbackFakes()
        f.fetch_source = lambda entry, url: (_ for _ in ()).throw(OSError("落ちている")) if entry["id"] == "broken" else b'[]'
        self.assertEqual(self.daily(f), 0)
        self.assertEqual(self.stdin_of(f, "sonnet"), [])
        fb = json.loads(self.runs()[-1]["counts"])["feedback"]
        self.assertEqual(fb["posts"], 7)
        self.assertIsNone(fb["select_sha256"])

    def test_more_and_add_url_also_tell_when_feedback_fails(self):
        """cross の J3：追加と URL の追加でも、塊が抜けたら通知の末尾で知らせる。"""
        from x_curator import feedback
        old, cutpick = feedback.window, (select.CUT, select.PICK)

        def boom(conn):
            raise ValueError("壊れた記録")
        select.CUT, select.PICK = 5, 8
        try:
            self.assertEqual(self.daily(FeedbackFakes()), 0)
            feedback.window = boom
            f = FeedbackFakes()
            self.assertEqual(run.more(data_dir=self.data, now=NOW, fetch_article=f.fetch_article, runner=f.runner,
                                      notifier=f.notifier, code_version="abc", timeout_s=0), 0)
            c = self.db()
            cid = store.add_manual(c, "https://manual.example/b", "https://manual.example/b", "2026-12-02", NOW)
            c.close()
            self.assertEqual(run.add_url(data_dir=self.data, now=NOW, candidate_id=cid, fetch_article=f.fetch_article,
                                         runner=f.runner, notifier=f.notifier, code_version="abc"), 0)
        finally:
            feedback.window = old
            select.CUT, select.PICK = cutpick
        self.assertEqual(len(f.notes), 2)
        self.assertTrue(all(n.endswith("（実績の要約を添えられませんでした）") for n in f.notes), f.notes)

    def test_notice_is_unchanged_when_feedback_works(self):
        f = FeedbackFakes()
        self.assertEqual(self.daily(f), 0)
        self.assertNotIn("実績", f.notes[-1])

    def test_f12_more_records_feedback(self):
        old = (select.CUT, select.PICK)
        select.CUT, select.PICK = 5, 8
        try:
            self.assertEqual(self.daily(FeedbackFakes()), 0)
            f2 = FeedbackFakes()
            self.assertEqual(run.more(data_dir=self.data, now=NOW, fetch_article=f2.fetch_article, runner=f2.runner,
                                      notifier=f2.notifier, code_version="abc", timeout_s=0), 0)
        finally:
            select.CUT, select.PICK = old
        r = self.runs()[-1]
        self.assertEqual(r["kind"], "more")
        self.assertEqual(json.loads(r["counts"])["feedback"]["posts"], 7)
        self.assertTrue(self.stdin_of(f2, "sonnet")[0].startswith("[出た投稿の読み手の反応]"))
        self.assertTrue(all("[出た投稿と読み手の反応]" in s for s in self.stdin_of(f2, "opus")))

    def test_f12_add_url_records_feedback(self):
        c = self.db()
        cid = store.add_manual(c, "https://manual.example/a", "https://manual.example/a", "2026-12-02", NOW)
        c.close()
        f = FeedbackFakes()
        self.assertEqual(run.add_url(data_dir=self.data, now=NOW, candidate_id=cid, fetch_article=f.fetch_article,
                                     runner=f.runner, notifier=f.notifier, code_version="abc"), 0)
        r = self.runs()[-1]
        self.assertEqual(r["kind"], "manual")
        self.assertEqual(json.loads(r["counts"])["feedback"]["posts"], 7)
        self.assertIsNone(json.loads(r["counts"])["feedback"]["select_sha256"])
        self.assertIn("[出た投稿と読み手の反応]", self.stdin_of(f, "opus")[0])
