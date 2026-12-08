"""URL を渡して下書きを作る機能の試験（2026-12-03 清水さん。WORKS/add-url/SPEC-draft.md・確認リスト 20261203-1120-add-url）。"""
import json
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import test_server as T
from test_run import DRAFT, envelope
from test_server import NOW
from x_curator import run, store

JST = ZoneInfo("Asia/Tokyo")
URL = "https://medium.com/google-colab/antigravity-cli-now-works-in-google-colab-f72fc4d45d52"
HTML = ('<html><head><meta property="og:title" content="Antigravity CLI now works in Google Colab">'
        "<title>x</title></head><body><article>" + ("本文の段落。" * 400) + "</article></body></html>")


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name) / "data"
        self.conn = store.open_db(self.dir / "state.sqlite")
        self.notes, self.fetched, self.calls = [], [], 0

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def fetch(self, html=HTML, ok=True):
        def f(url):
            self.fetched.append(url)
            return {"ok": ok, "text": html if ok else "", "final_url": url, "status": 200 if ok else None, "error": None if ok else "network"}
        return f

    def runner(self, argv, stdin, timeout, cwd):
        self.calls += 1
        return 0, envelope(DRAFT), ""


class TestStore(Base):
    def test_add_manual_creates_a_pending_candidate_at_the_end(self):
        store.add_article(self.conn, {"source_url": "https://e.com/a", "title": "t", "source_id": "hn", "score": 1,
                                      "published_at": "2026-12-01T00:00:00+00:00", "excerpt": "", "content_len": None}, run_id=1, url_key="https://e.com/a")
        store.add_candidates(self.conn, "2026-12-08", [{"url_key": "https://e.com/a", "area": "開発", "rank": 3}], run_id=1)
        cid = store.add_manual(self.conn, URL, URL, "2026-12-08", NOW)
        c = self.conn.execute("select * from candidates where id=?", (cid,)).fetchone()
        self.assertEqual((c["day"], c["area"], c["rank"], c["body_status"]), ("2026-12-08", store.MANUAL_AREA, 4, "pending"))
        self.assertEqual(store.state_of(self.conn, cid), "作成中")
        a = self.conn.execute("select * from articles where url_key=?", (URL,)).fetchone()
        self.assertEqual((a["title"], json.loads(a["sources"])), (URL, ["manual"]))
        view = store.day_view(self.conn, self.dir, "2026-12-08", NOW)
        self.assertIn(cid, [i["id"] for i in view["candidates"]])  # 作成中でも候補の一覧に出す（追加した記事だけ）

    def test_same_article_is_409_with_its_id(self):
        cid = store.add_manual(self.conn, URL, URL, "2026-12-08", NOW)
        with self.assertRaises(store.Conflict) as cm:
            store.add_manual(self.conn, URL + "?utm_source=x", URL, "2026-12-09", NOW)
        self.assertEqual((cm.exception.reason, cm.exception.candidate_id), (store.R_ADDED_ALREADY, cid))

    def test_not_a_url_is_400(self):
        for bad in ("", "ftp://e.com/a", "https://", "記事"):
            with self.subTest(bad=bad):
                with self.assertRaises(store.BadInput):
                    store.add_manual(self.conn, bad, bad, "2026-12-08", NOW)


class TestRun(Base):
    def add(self):
        return store.add_manual(self.conn, URL, URL, "2026-12-08", NOW)

    def test_add_url_fetches_titles_and_drafts(self):
        cid = self.add()
        code = run.add_url(data_dir=self.dir, now=NOW, candidate_id=cid, fetch_article=self.fetch(), runner=self.runner,
                           notifier=self.notes.append, code_version="t")
        self.assertEqual(code, 0)
        self.assertEqual(store.state_of(self.conn, cid), "未確認")
        self.assertEqual(self.conn.execute("select title from articles where url_key=?", (URL,)).fetchone()[0],
                         "Antigravity CLI now works in Google Colab")
        d = store.latest_draft(self.conn, cid)
        self.assertEqual(d["reply"], URL)
        self.assertEqual(self.calls, 1)  # AI の関連の判定は飛ばし、下書きの 1 回だけ
        self.assertTrue(any("Antigravity" in n for n in self.notes))
        r = self.conn.execute("select kind, status from runs order by id desc limit 1").fetchone()
        self.assertEqual((r["kind"], r["status"]), ("manual", "ok"))

    def test_body_not_available_goes_to_no_draft_and_notifies(self):
        for html, ok, reason in (("<html><body><article>短い</article></body></html>", True, "短い"), ("", False, "取得の失敗")):
            with self.subTest(reason=reason):
                self.conn.execute("delete from candidates")
                self.conn.execute("delete from articles")
                cid = self.add()
                self.notes.clear()
                run.add_url(data_dir=self.dir, now=NOW, candidate_id=cid, fetch_article=self.fetch(html, ok), runner=self.runner,
                            notifier=self.notes.append, code_version="t")
                self.assertEqual(store.state_of(self.conn, cid), "本文なし")
                self.assertTrue(any(reason in n for n in self.notes), self.notes)

    def test_draft_declaring_a_short_body_is_not_kept_and_notifies(self):
        cid = self.add()
        short = {"head": "", "opinion": "", "points": "", "derived_numbers": [], "body_insufficient": True}
        run.add_url(data_dir=self.dir, now=NOW, candidate_id=cid, fetch_article=self.fetch(),
                    runner=lambda *a: (0, envelope(short), ""), notifier=self.notes.append, code_version="t")
        self.assertEqual(store.state_of(self.conn, cid), "本文なし")
        self.assertIsNone(store.latest_draft(self.conn, cid))
        self.assertTrue(any(n.startswith("本文が足りないので、下書きを作りませんでした") for n in self.notes), self.notes)

    def test_other_pending_candidates_are_not_touched(self):
        store.add_article(self.conn, {"source_url": "https://e.com/m", "title": "朝の", "source_id": "hn", "score": 1,
                                      "published_at": "2026-12-01T00:00:00+00:00", "excerpt": "", "content_len": None}, run_id=1, url_key="https://e.com/m")
        morning = store.add_candidates(self.conn, "2026-12-08", [{"url_key": "https://e.com/m", "area": "開発", "rank": 1}], run_id=1)[0]
        cid = self.add()
        run.add_url(data_dir=self.dir, now=NOW, candidate_id=cid, fetch_article=self.fetch(), runner=self.runner,
                    notifier=self.notes.append, code_version="t")
        self.assertEqual(self.fetched, [URL])
        self.assertEqual(store.state_of(self.conn, morning), "作成中")


class TestServer(T.Base):
    def test_default_server_never_spawns_a_real_process(self):
        self.assertEqual(self.srv.spawn, self.srv.spawned.append)  # 本物は __main__ の serve が spawn_add_url=True を渡すときだけ

    def test_add_url_route(self):
        st, _, js = self.req("POST", "/api/add_url", {"url": URL})
        self.assertEqual(st, 200, js)
        cid = js["candidate_id"]
        self.assertEqual(self.srv.spawned, [cid])  # 下書きは別のプロセスで作る（試験の口では起こさず記録だけ）
        day = self.req("GET", "/api/day?d=2026-12-08", origin=None)[2]
        self.assertEqual(next(i for i in day["candidates"] if i["id"] == cid)["state"], "作成中")
        st, _, js = self.req("POST", "/api/add_url", {"url": URL})
        self.assertEqual((st, js["candidate_id"]), (409, cid))
        self.assertEqual(self.req("POST", "/api/add_url", {"url": "記事"})[0], 400)
        self.assertEqual(self.req("POST", "/api/add_url", {"url": URL}, origin="http://evil.example")[0], 403)


if __name__ == "__main__":
    unittest.main()
