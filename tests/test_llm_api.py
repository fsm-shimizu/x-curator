import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from x_curator import llm, store


class LlmApiProvidersTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.conn = store.open_db(self.root / "state.sqlite")
        self.schema = {"type": "object", "properties": {"ok": {"type": "boolean"}}, "required": ["ok"]}

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def test_anthropic_api_structured_output(self):
        seen = {}

        def fake_http(url, body, headers, timeout):
            seen["url"] = url
            seen["headers"] = headers
            seen["payload"] = json.loads(body)
            return 200, json.dumps({
                "model": "claude-sonnet-4-5",
                "content": [{"type": "tool_use", "name": "emit_result", "input": {"ok": True}}],
            })

        cfg = {"provider": "anthropic", "models": {"select": "claude-sonnet-4-5", "draft": "claude-sonnet-4-5"}}
        with mock.patch.dict(os.environ, {"ANTHROPIC_API_KEY": "sk-ant-test-secret"}):
            res = llm.call("select", "sonnet", "sys", self.schema, "hello",
                           runner=None, conn=self.conn, run_id=1, day="2026-12-08",
                           logs_dir=self.root / "logs", cwd=self.root, config=cfg, http_transport=fake_http)
        self.assertEqual(res, {"result": "ok", "output": {"ok": True}})
        self.assertEqual(seen["url"], "https://api.anthropic.com/v1/messages")
        self.assertEqual(seen["headers"]["x-api-key"], "sk-ant-test-secret")
        self.assertEqual(seen["payload"]["tool_choice"]["name"], "emit_result")

    def test_xai_and_openai_api_structured_output(self):
        for prov, env_key, expected_url in (
            ("xai", "XAI_API_KEY", "https://api.x.ai/v1/chat/completions"),
            ("openai", "OPENAI_API_KEY", "https://api.openai.com/v1/chat/completions"),
        ):
            with self.subTest(provider=prov):
                seen = {}

                def fake_http(url, body, headers, timeout):
                    seen["url"] = url
                    seen["headers"] = headers
                    return 200, json.dumps({
                        "model": "test-model",
                        "choices": [{"message": {"content": json.dumps({"ok": True})}}],
                    })

                cfg = {"provider": prov, "models": {"select": "m1", "draft": "m2"}}
                with mock.patch.dict(os.environ, {env_key: "sk-secret-xyz"}):
                    res = llm.call("draft", "opus", "sys", self.schema, "hello",
                                   runner=None, conn=self.conn, run_id=1, day="2026-12-08",
                                   logs_dir=self.root / "logs", cwd=self.root, config=cfg, http_transport=fake_http)
                self.assertEqual(res, {"result": "ok", "output": {"ok": True}})
                self.assertEqual(seen["url"], expected_url)
                self.assertEqual(seen["headers"]["Authorization"], "Bearer sk-secret-xyz")

    def test_api_429_classified_as_limit_and_secret_not_logged(self):
        def fake_http(url, body, headers, timeout):
            return 429, json.dumps({"error": {"type": "rate_limit_error", "message": "too many requests"}})

        cfg = {"provider": "anthropic", "models": {"select": "claude-sonnet-4-5", "draft": "claude-sonnet-4-5"}}
        with mock.patch.dict(os.environ, {"ANTHROPIC_API_KEY": "sk-ant-never-leak-999"}):
            res = llm.call("select", "sonnet", "sys", self.schema, "hello",
                           runner=None, conn=self.conn, run_id=1, day="2026-12-08",
                           logs_dir=self.root / "logs", cwd=self.root, config=cfg, http_transport=fake_http)
        self.assertEqual(res, {"result": "limit", "output": None})
        log_files = list((self.root / "logs").glob("llm-*.txt"))
        self.assertEqual(len(log_files), 1)
        self.assertNotIn("sk-ant-never-leak-999", log_files[0].read_text(encoding="utf-8"))

    def test_cli_aliases_and_env_override(self):
        cfg_path = self.root / "llm.json"
        cfg_path.write_text(json.dumps({"provider": "claude-cli", "models": {"select": "sonnet", "draft": "opus"}}))
        cfg = llm.load_config(cfg_path)
        self.assertEqual(cfg["provider"], "claude-cli")
        with mock.patch.dict(os.environ, {"X_CURATOR_LLM_PROVIDER": "xai"}):
            cfg2 = llm.load_config(cfg_path)
            self.assertEqual(cfg2["provider"], "xai")


if __name__ == "__main__":
    unittest.main()
