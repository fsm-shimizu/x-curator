import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from x_curator import draft, profile, select, store


class ProfileTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.conn = store.open_db(Path(self.tmp.name) / "state.sqlite")

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def test_default_profile_has_no_personal_info(self):
        sys_sel = profile.build_select_system(profile.DEFAULT_PROFILE)
        sys_drf = profile.build_draft_rules(profile.DEFAULT_PROFILE)
        for text in (sys_sel, sys_drf, select.SYSTEM, draft.RULES):
            self.assertNotIn("清水", text)
            self.assertNotIn("fsm_shimizu", text)

    def test_load_merges_config_file_and_db_override(self):
        cfg = Path(self.tmp.name)
        (cfg / "profile.json").write_text(json.dumps({
            "author_name": "Alice",
            "handle": "@alice_dev",
            "topics": ["Rust", "分散システム"],
            "draft_style": {"max_length": 500},
        }), encoding="utf-8")
        p1 = profile.load_profile(config_dir=cfg, conn=self.conn)
        self.assertEqual(p1["author_name"], "Alice")
        self.assertEqual(p1["handle"], "@alice_dev")
        self.assertEqual(p1["topics"], ["Rust", "分散システム"])
        self.assertEqual(p1["draft_style"]["max_length"], 500)

        now = datetime(2026, 12, 8, 12, 0, tzinfo=timezone.utc)
        profile.save_profile(self.conn, {"author_name": "Bob", "daily_pick": 15}, now)
        p2 = profile.load_profile(config_dir=cfg, conn=self.conn)
        self.assertEqual(p2["author_name"], "Bob")
        self.assertEqual(p2["daily_pick"], 15)
        self.assertEqual(p2["topics"], ["Rust", "分散システム"])

    def test_custom_profile_reflected_in_prompts(self):
        custom = profile.validate_profile({
            "author_name": "Tester",
            "topics": ["気候テック", "エネルギー"],
            "select_preferences": {"prefer": ["蓄電池の実測"], "avoid": ["プレスリリース"]},
            "draft_style": {"max_length": 450, "tone": "落ち着いた丁寧語"},
            "daily_pick": 12,
        })
        sel = profile.build_select_system(custom)
        drf = profile.build_draft_rules(custom)
        self.assertIn("気候テック・エネルギー", sel)
        self.assertIn("蓄電池の実測", sel)
        self.assertIn("上位 12 本", sel)
        self.assertIn("450 字以下", drf)
        self.assertIn("落ち着いた丁寧語", drf)

    def test_validation_rejects_invalid_values(self):
        with self.assertRaises(ValueError):
            profile.validate_profile({"author_name": "   "})
        with self.assertRaises(ValueError):
            profile.validate_profile({"draft_style": {"max_length": 50}})
        with self.assertRaises(ValueError):
            profile.validate_profile({"daily_pick": 0})


if __name__ == "__main__":
    unittest.main()
