import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FORBIDDEN = re.compile(r"fsm_shimizu|1614776054866120705|taila2a276|op-sa")


class OssCleanAuditTest(unittest.TestCase):
    def test_no_personal_hardcodes_in_oss_distribution_files(self):
        targets = (
            list((ROOT / "src").rglob("*.py"))
            + list((ROOT / "src").rglob("*.js"))
            + list((ROOT / "src").rglob("*.html"))
            + list((ROOT / "config").rglob("*.json"))
            + [ROOT / "Dockerfile", ROOT / "docker-compose.yml", ROOT / ".env.example", ROOT / "README.md"]
        )
        hits = []
        for p in targets:
            if not p.exists():
                continue
            text = p.read_text(encoding="utf-8", errors="ignore")
            for m in FORBIDDEN.finditer(text):
                hits.append(f"{p.relative_to(ROOT)}: {m.group(0)}")
        self.assertEqual(hits, [], f"Personal hardcodes found: {hits}")


if __name__ == "__main__":
    unittest.main()
