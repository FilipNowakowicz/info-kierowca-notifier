"""Settings docs/DOCKER.md tells users to put in .env reach the container only
if compose.yaml passes them on."""
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


class ComposeEnvironmentTests(unittest.TestCase):
    def test_every_documented_setting_is_passed_to_the_container(self):
        docs = (ROOT / "docs" / "DOCKER.md").read_text(encoding="utf-8")
        documented = set(re.findall(r"\bINFO_KIEROWCA_[A-Z_]+\b", docs))
        compose = "".join(
            (ROOT / name).read_text(encoding="utf-8") for name in ("compose.yaml", "compose.pz.yaml")
        )
        passed = set(re.findall(r"^\s+(INFO_KIEROWCA_[A-Z_]+):", compose, re.MULTILINE))
        self.assertIn("INFO_KIEROWCA_ALLOWED_HOSTS", documented)
        self.assertEqual(documented - passed, set())


if __name__ == "__main__":
    unittest.main()
