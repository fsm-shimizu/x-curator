"""SPEC_stage3 3.9・T2 の命令・秘匿値の書き出し・チャンネルの確かめ・登録の試験。B12（send --pause）・B15（命令と書き出し）・B19・B20。"""
import contextlib
import io
import json
import os
import plistlib
import re
import subprocess
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

from fakebuffer import FakeBuffer
from x_curator import __main__ as cli
from x_curator import buffer, store

KEY = "TEST-KEY-MARK-7f3a"
REPO = Path(__file__).resolve().parents[1]
TEXT = "要旨の 1 行。\n\n意見。"


class CliBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name) / "data"
        self.dir.mkdir()
        self.key = Path(self.tmp.name) / "buffer.env"
        self.key.write_text(f"BUFFER_API_KEY={KEY}\n")
        os.chmod(self.key, 0o600)
        self.fb = FakeBuffer().__enter__()
        self.notes = []
        self.patches = [mock.patch.object(cli, "KEY_PATH", self.key), mock.patch.object(cli, "BUFFER_ENDPOINT", self.fb.url),
                        mock.patch.object(cli, "notify", self.notes.append), mock.patch.object(cli, "BUFFER_TIMEOUT", 3)]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self.fb.__exit__(None, None, None)
        self.tmp.cleanup()

    def run_cli(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(list(args) + ["--data", str(self.dir)])
        return code, out.getvalue(), err.getvalue()

    def conn(self):
        return store.open_db(self.dir / "state.sqlite")

    def write_buffer_json(self):
        (self.dir / "buffer.json").write_text(json.dumps({"organization_id": self.fb.organization_id, "channel_id": self.fb.channel_id}))


class TestSendCommand(CliBase):
    def test_tick_wires_real_parts(self):
        """send --tick が本物と同じ詰め方（送り先・キーの読み口・通知・data_dir）で tick を呼ぶ。"""
        self.write_buffer_json()
        c = self.conn()
        now = datetime.now(store.JST)
        store.set_setting(c, "send_enabled_at", store._utc(now - timedelta(days=1)), now)
        url = "https://example.com/x"
        store.add_article(c, {"source_url": url, "title": "t", "source_id": "hn", "score": 1, "published_at": "2026-12-01T00:00:00+00:00",
                              "excerpt": "", "content_len": None}, run_id=1, url_key=url)
        cid = store.add_candidates(c, now.date().isoformat(), [{"url_key": url, "area": "開発", "rank": 1}], run_id=1)[0]
        store.set_body(c, self.dir, cid, "ok", None, "b")
        store.add_llm_draft(c, self.dir, cid, TEXT, url, [])
        store.schedule(c, cid, 1, TEXT, url, (now + timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M"), 0, now)
        c.close()
        code, out, err = self.run_cli("send", "--tick")
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["result"], "done")
        self.assertEqual(self.fb.calls("createPost")[0]["auth"], "Bearer " + KEY)
        self.assertNotIn(KEY, out + err)

    def test_tick_without_key_pauses_and_notifies(self):
        self.write_buffer_json()
        self.key.unlink()
        c = self.conn()
        store.set_setting(c, "send_enabled_at", store._utc(datetime.now(store.JST)), datetime.now(store.JST))
        c.close()
        code, out, err = self.run_cli("send", "--tick")
        self.assertEqual(json.loads(out)["result"], "no_settings")
        self.assertTrue(self.notes)

    def test_strict_on_off(self):
        self.run_cli("send", "--strict", "on")
        c = self.conn()
        self.assertTrue(store.get_send_settings(c)["readback_strict"])
        c.close()
        self.run_cli("send", "--strict", "off")
        c = self.conn()
        self.assertFalse(store.get_send_settings(c)["readback_strict"])
        c.close()

    def test_b12_pause_command_withdraws(self):
        self.write_buffer_json()
        c = self.conn()
        now = datetime.now(store.JST)
        store.set_setting(c, "send_enabled_at", store._utc(now - timedelta(days=1)), now)
        pid = self.fb.add_post(text="x", dueAt=store._utc(now + timedelta(hours=5)))
        hid = store.add_handoff(c, now=now, candidate_id=0, decision_id=1, url_key="u", draft_version=1, digest="d",
                                scheduled_at=store._utc(now + timedelta(hours=5)), state="handed", buffer_post_id=pid)
        c.close()
        code, out, err = self.run_cli("send", "--pause")
        self.assertEqual(json.loads(out), {"paused": True, "withdraw": "done"})
        c = self.conn()
        self.assertEqual(store.get_handoff(c, hid)["state"], "withdrawn")
        self.assertTrue(store.get_send_settings(c)["send_paused"]["paused"])
        c.close()

    def test_b20_enable_and_setup_stop_with_two_channels(self):
        self.write_buffer_json()
        self.fb.channels = [{"id": "ch1", "service": "twitter"}, {"id": "ch2", "service": "threads"}]
        code, out, err = self.run_cli("send", "--enable")
        self.assertEqual(code, 1)
        c = self.conn()
        self.assertIsNone(store.get_send_settings(c)["send_enabled_at"])
        c.close()
        (self.dir / "buffer.json").unlink()
        code, out, err = self.run_cli("buffer-setup")
        self.assertEqual(code, 1)
        self.assertFalse((self.dir / "buffer.json").exists())
        self.fb.channels = [{"id": "ch1", "service": "twitter"}]
        code, out, err = self.run_cli("buffer-setup")
        self.assertEqual(code, 0)
        self.assertEqual(json.loads((self.dir / "buffer.json").read_text()), {"organization_id": "org1", "channel_id": "ch1"})
        code, out, err = self.run_cli("send", "--enable")
        self.assertEqual(code, 0, err)

    def test_no_endpoint_option_anywhere(self):
        for args in (["send", "--tick", "--endpoint", "https://evil.example"], ["send", "--tick", "--buffer-url", "x"]):
            with self.assertRaises(SystemExit):
                with contextlib.redirect_stderr(io.StringIO()):
                    cli.main(args)
        src = (REPO / "src/x_curator/__main__.py").read_text() + (REPO / "src/x_curator/send.py").read_text() + \
            (REPO / "src/x_curator/buffer.py").read_text()
        self.assertTrue(src)
        self.assertEqual(re.findall(r"environ[^\n]*(ENDPOINT|BUFFER|BEARER)", src, re.I), [])


class TestBin(unittest.TestCase):
    def test_b15_buffer_key_writes_600_and_hides_value(self):
        with tempfile.TemporaryDirectory() as t:
            home, fake = Path(t) / "home", Path(t) / "fakebin"
            (home / ".config/x-curator").mkdir(parents=True)
            fake.mkdir()
            dest = home / ".config/x-curator/buffer.env"
            dest.write_text("old\n")
            os.chmod(dest, 0o644)
            argv_log = Path(t) / "argv.txt"
            (fake / "op").write_text(f"#!/bin/sh\necho \"$@\" >> {argv_log}\nprintf '%s\\n' '{KEY}'\n")
            os.chmod(fake / "op", 0o755)
            r = subprocess.run([str(REPO / "bin/x-curator-buffer-key")], capture_output=True, text=True,
                               env={"HOME": str(home), "PATH": f"{fake}:/usr/bin:/bin"}, timeout=30)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertEqual(oct(dest.stat().st_mode & 0o777), "0o600")
            self.assertEqual(dest.read_text(), f"BUFFER_API_KEY={KEY}\n")
            self.assertNotIn(KEY, r.stdout + r.stderr)
            self.assertNotIn(KEY, argv_log.read_text())          # op に渡した引数に値が無い
            self.assertIn("bxmgqpqdmjvrp6dbecnuaosvqa", argv_log.read_text())
            self.assertEqual([p.name for p in dest.parent.iterdir()], ["buffer.env"])  # 一時ファイルが残らない
            self.assertEqual(buffer.read_key(dest), KEY)

    def test_b15_buffer_key_refuses_empty_value(self):
        with tempfile.TemporaryDirectory() as t:
            home, fake = Path(t) / "home", Path(t) / "fakebin"
            home.mkdir()
            fake.mkdir()
            (fake / "op").write_text("#!/bin/sh\nprintf ''\n")
            os.chmod(fake / "op", 0o755)
            r = subprocess.run([str(REPO / "bin/x-curator-buffer-key")], capture_output=True, text=True,
                               env={"HOME": str(home), "PATH": f"{fake}:/usr/bin:/bin"}, timeout=30)
            self.assertNotEqual(r.returncode, 0)
            self.assertFalse((home / ".config/x-curator/buffer.env").exists())

    def test_send_plist(self):
        raw = (REPO / "launchd/com.fsm.x-curator.send.plist").read_bytes()
        self.assertNotIn(b"RunAtLoad", raw)
        pl = plistlib.loads(raw)
        self.assertEqual(pl["StartInterval"], 600)
        self.assertEqual(pl["ProgramArguments"][-2:], ["send", "--tick"])

    def test_install_registers_send_only_with_flag(self):
        s = (REPO / "bin/x-curator-install").read_text()
        i = s.index('if [[ "$WITH_SEND" == 1 ]]; then')
        j = s.index("fi", i)
        self.assertIn("com.fsm.x-curator.send", s[i:j])
        code = "\n".join(l for l in s.splitlines() if not l.lstrip().startswith("#"))  # 説明の行は数えない
        self.assertEqual(code.count("com.fsm.x-curator.send"), s[i:j].count("com.fsm.x-curator.send"))
        r = subprocess.run(["/bin/zsh", str(REPO / "bin/x-curator-install"), "--bogus"], capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 2)

    def test_b19_no_x_api(self):
        """X API を呼ぶのは xapi.py だけで、窓口は読み取りの 3 つだけ（SPEC_analytics A11。段階 3 の B19 を改めた）。"""
        py = list((REPO / "src/x_curator").glob("*.py"))
        self.assertGreaterEqual(len(py), 10)
        xapi = REPO / "src/x_curator/xapi.py"
        self.assertTrue(xapi.is_file())
        hits = [p.name for p in REPO.joinpath("src").rglob("*") if p.is_file() and p.suffix in (".py", ".js", ".html")
                and p != xapi and re.search(r"api\.x\.com|api\.twitter\.com|xurl", p.read_text(errors="ignore"))]
        self.assertEqual(hits, [])
        text = xapi.read_text()
        self.assertNotIn("xurl", text)
        paths = set(re.findall(r'"(/2/[^"?{]*)', text)) | set(re.findall(r'f"\{base\}(/2/[^"?]*)', text))
        self.assertEqual({p.split("{")[0] for p in paths}, {"/2/oauth2/token", "/2/users/me", "/2/users/"})
        calls = re.findall(r'_call\(transport, "([A-Z]+)", ([^,]+),', text)
        self.assertEqual(len(calls), 3)
        self.assertEqual({(m, u.strip()) for m, u in calls if m != "GET"}, {("POST", 'base + "/2/oauth2/token"')})


if __name__ == "__main__":
    unittest.main()
