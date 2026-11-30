"""The engine's own files must pass the scan that guards every commit.

Sync refuses to commit a file with invisible characters or secret-like lines, so a test fixture that
contains one literally would leave the engine uncommittable. Fixtures build such strings with escapes
or concatenation; this test fails fast when one slips in.
"""
import unittest
from pathlib import Path

from lacklib import check

ENGINE = Path(__file__).resolve().parent.parent


class EngineSourcesAreCommittable(unittest.TestCase):
    def test_no_blocked_content_in_engine_files(self):
        bad = []
        for p in sorted(ENGINE.rglob("*")):
            if not p.is_file() or "__pycache__" in p.parts or p.suffix not in (".py", ".md", ".json", ""):
                continue
            text = p.read_text(encoding="utf-8", errors="replace")
            for f in check.scan_blocking(p.relative_to(ENGINE).as_posix(), text):
                bad.append("%s: %s" % (f.rel, f.message))
        self.assertEqual(bad, [])


if __name__ == "__main__":
    unittest.main()
