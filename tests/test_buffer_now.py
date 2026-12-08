import os
import stat
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from x_curator import buffer, push, xapi


class BufferImmediateAndSecretsTest(unittest.TestCase):
    def test_buffer_publish_now_sends_share_now_without_due_at(self):
        seen = {}

        def fake_bc(query, variables):
            seen["input"] = variables["i"]
            return buffer.Reply(
                200,
                {
                    "createPost": {
                        "__typename": "PostActionSuccess",
                        "post": {
                            "id": "p-now-1",
                            "status": "sending",
                            "dueAt": None,
                            "sentAt": None,
                            "externalLink": None,
                            "text": variables["i"]["text"],
                            "error": None,
                            "metadata": {
                                "threadCount": 2,
                                "thread": [
                                    {"text": variables["i"]["text"]},
                                    {"text": "https://example.com/a"},
                                ],
                            },
                        },
                    }
                },
                [],
                {},
                "ok",
            )

        res = buffer.publish_now(fake_bc, channel_id="ch1", text="本文テスト", reply="https://example.com/a")
        self.assertEqual(res["result"], "ok")
        self.assertEqual(seen["input"]["mode"], "shareNow")
        self.assertNotIn("dueAt", seen["input"])
        self.assertEqual(res["post"]["id"], "p-now-1")

    def test_buffer_read_env_key(self):
        with mock.patch.dict(os.environ, {"BUFFER_API_KEY": "buf-key-123"}):
            self.assertEqual(buffer.read_env_key(), "buf-key-123")
        with mock.patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(buffer.KeyFileError):
                buffer.read_env_key()

    def test_xapi_env_client_without_onepassword(self):
        with mock.patch.dict(os.environ, {"X_CLIENT_ID": "cid123", "X_CLIENT_SECRET": "csec456"}):
            self.assertEqual(xapi.env_client(), ("cid123", "csec456"))
            self.assertEqual(xapi.op_client(), ("cid123", "csec456"))
        with mock.patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(xapi.ClientError):
                xapi.env_client()

    def test_push_auto_generates_vapid_key_with_mode_600(self):
        with tempfile.TemporaryDirectory() as td:
            kp = Path(td) / "vapid.key"
            with mock.patch.dict(os.environ, {"X_CURATOR_APP_URL": "https://curator.example.com"}, clear=False):
                os.environ.pop("VAPID_PRIVATE_KEY", None)
                priv1, pub1 = push.load_or_create_keys(kp)
                self.assertTrue(kp.exists())
                self.assertEqual(stat.S_IMODE(kp.stat().st_mode), 0o600)
                priv2, pub2 = push.load_or_create_keys(kp)
                self.assertEqual((priv1, pub1), (priv2, pub2))
                hdr = push.vapid_header("https://web.push.apple.com/abc", priv1, pub1, datetime(2026, 12, 8, tzinfo=timezone.utc))
                self.assertTrue(hdr.startswith("vapid t="))


if __name__ == "__main__":
    unittest.main()
