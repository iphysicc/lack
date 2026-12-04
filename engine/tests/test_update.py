import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from lacklib import core, update


def git(root, *args):
    return subprocess.run(["git", "-C", str(root)] + list(args), check=True, capture_output=True, text=True).stdout


def write(root, rel, text):
    p = Path(root) / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")


class UpdateTests(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        td = Path(self._td.name).resolve()
        self.up = td / "upstream"
        self.up.mkdir()
        git(self.up, "init", "-q", "-b", "main")
        git(self.up, "config", "user.name", "u")
        git(self.up, "config", "user.email", "u@u")
        write(self.up, "engine/a.py", "v1\n")
        write(self.up, "engine/old.py", "old\n")
        write(self.up, "skills/lack/SKILL.md", "skill v1\n")
        write(self.up, "rules/core.md", "template rules\n")
        write(self.up, ".gitignore", "/.local/\n")
        git(self.up, "add", "-A")
        git(self.up, "commit", "-q", "-m", "v1")
        self.root = td / "brain"
        git(td, "clone", "-q", str(self.up), str(self.root))
        git(self.root, "config", "user.name", "b")
        git(self.root, "config", "user.email", "b@b")
        git(self.root, "remote", "set-url", "origin", "https://github.com/ann/brain")
        write(self.root, "rules/core.md", "my rules\n")
        git(self.root, "commit", "-q", "-am", "mine")
        self.brain = core.Brain(self.root, host="t")
        p = mock.patch.object(update, "upstream_url", lambda b: str(self.up))
        p.start()
        self.addCleanup(p.stop)

    def release_v2(self):
        write(self.up, "engine/a.py", "v2\n")
        write(self.up, "engine/new.py", "new\n")
        os.remove(self.up / "engine" / "old.py")
        write(self.up, "rules/core.md", "template rules v2\n")
        git(self.up, "add", "-A")
        git(self.up, "commit", "-q", "-m", "v2")
        return git(self.up, "rev-parse", "HEAD").strip()

    def test_current_engine_reports_nothing(self):
        code, msg = update.show(self.brain)
        self.assertEqual(code, 0)
        self.assertIn("current", msg)

    def test_show_then_apply_exact_commit(self):
        sha = self.release_v2()
        code, msg = update.show(self.brain)
        self.assertIn("M engine/a.py", msg)
        self.assertIn("A engine/new.py", msg)
        self.assertIn("D engine/old.py", msg)
        self.assertNotIn("rules", msg.split("Show the owner")[0])
        self.assertEqual(update.apply(self.brain, "deadbeef")[0], 1)
        code, msg = update.apply(self.brain, sha[:12])
        self.assertEqual(code, 0, msg)
        self.assertEqual((self.root / "engine" / "a.py").read_text(), "v2\n")
        self.assertTrue((self.root / "engine" / "new.py").exists())
        self.assertFalse((self.root / "engine" / "old.py").exists())
        self.assertEqual((self.root / "rules" / "core.md").read_text(), "my rules\n")
        self.assertEqual(git(self.root, "status", "--porcelain").strip(), "")
        self.assertIn("update from upstream", git(self.root, "log", "-1", "--format=%s"))

    def test_local_only_changes_are_kept_and_not_offered_as_updates(self):
        write(self.root, "engine/a.py", "mine\n")                  # local edit the template never had
        write(self.root, "engine/mine.py", "only here\n")          # local-only new file
        git(self.root, "add", "-A")
        git(self.root, "commit", "-q", "-m", "local engine work")
        code, msg = update.show(self.brain)
        self.assertIn("current", msg)                              # nothing newer upstream
        self.assertIn("Kept as they are", msg)
        self.assertIn("engine/a.py", msg)
        self.assertIn("engine/mine.py", msg)
        self.assertNotIn("D engine/mine.py", msg)                  # never listed as a removal
        self.assertEqual(update.summary_lines(self.brain), [])
        sha = self.release_v2()
        code, msg = update.show(self.brain)
        self.assertIn("A engine/new.py", msg)
        self.assertIn("D engine/old.py", msg)
        self.assertNotIn("D engine/mine.py", msg.split("Kept as they are")[0])
        self.assertNotIn("M engine/a.py", msg.split("Kept as they are")[0])
        code, msg = update.apply(self.brain, sha[:12])
        self.assertEqual(code, 0, msg)
        self.assertEqual((self.root / "engine" / "a.py").read_text(), "mine\n")
        self.assertEqual((self.root / "engine" / "mine.py").read_text(), "only here\n")
        self.assertTrue((self.root / "engine" / "new.py").exists())
        self.assertFalse((self.root / "engine" / "old.py").exists())

    def test_apply_refuses_dirty_engine(self):
        sha = self.release_v2()
        update.show(self.brain)
        write(self.root, "engine/a.py", "local edit\n")
        code, msg = update.apply(self.brain, sha)
        self.assertEqual(code, 1)
        self.assertIn("uncommitted", msg)

    def test_summary_line_daily_and_skip(self):
        self.assertEqual(update.summary_lines(self.brain), [])
        sha = self.release_v2()
        self.assertEqual(update.summary_lines(self.brain), [])          # checked less than a day ago: no fetch
        (self.brain.local / update.STAMP_FILE).write_text("0 -\n")
        lines = update.summary_lines(self.brain)
        self.assertEqual(len(lines), 1)
        self.assertIn(sha[:12], lines[0])
        update.skip(self.brain, sha[:12])
        self.assertEqual(update.summary_lines(self.brain), [])

    def test_summary_off_by_config_and_in_the_template(self):
        self.release_v2()
        self.brain.ensure_local()
        (self.brain.local / "config.json").write_text('{"upstream_check": false}')
        self.assertEqual(update.summary_lines(self.brain), [])
        (self.brain.local / "config.json").write_text("{}")
        git(self.root, "remote", "set-url", "origin", "https://github.com/%s" % core.UPSTREAM_REPO)
        self.assertEqual(update.summary_lines(self.brain), [])

    def test_upstream_url_from_config_is_validated(self):
        mock.patch.stopall()
        self.brain.ensure_local()
        (self.brain.local / "config.json").write_text('{"upstream": "https://github.com/ann/fork"}')
        self.assertEqual(update.upstream_url(self.brain), "https://github.com/ann/fork")
        (self.brain.local / "config.json").write_text('{"upstream": "ext::sh -c x"}')
        self.assertEqual(update.upstream_url(self.brain), "https://github.com/" + core.UPSTREAM_REPO)


if __name__ == "__main__":
    unittest.main()
