import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

from lacklib import core, init, sync


def git(root, *args):
    subprocess.run(["git", "-C", str(root)] + list(args), check=True, capture_output=True)


class InitTests(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        self.root = Path(self._td.name).resolve() / "lack"
        self.root.mkdir()
        git(self.root, "init", "-q", "-b", "main")
        git(self.root, "config", "user.name", "t")
        git(self.root, "config", "user.email", "t@t")
        (self.root / ".gitignore").write_text("/.local/\n/MEMORY.md\n", encoding="utf-8")
        git(self.root, "add", ".gitignore")
        git(self.root, "commit", "-q", "-m", "base")
        self.brain = core.Brain(self.root, host="t")

    def run_init(self, **kw):
        args = dict(owner="Ann", assistant="Max", language="English", english_brain=None,
                    check_public=lambda o, r: False)
        args.update(kw)
        return init.run(self.brain, **args)

    def test_writes_starter_files_with_names(self):
        code, msgs = self.run_init()
        self.assertEqual(code, 0, msgs)
        core_md = (self.root / "rules" / "core.md").read_text(encoding="utf-8")
        self.assertIn("You are Max, Ann's AI.", core_md)
        self.assertIn("Everything is English", core_md)
        self.assertNotIn("{", core_md)
        for rel in ("rules/working.md", "me/profile.md", "open.md"):
            self.assertNotIn("{owner}", (self.root / rel).read_text(encoding="utf-8"), rel)
        self.assertEqual(json.loads((self.root / ".local" / "config.json").read_text())["english_only"], True)
        st = subprocess.run(["git", "-C", str(self.root), "status", "--porcelain"], capture_output=True, text=True)
        self.assertEqual(st.stdout.strip(), "")                       # init committed its own files
        self.assertEqual(sync.rules_review_diff(self.brain), "")      # and the starter rules count as reviewed
        from lacklib import check
        self.assertEqual(check.check(self.brain), [])

    def test_non_ascii_language_and_names_pass_the_english_lint(self):
        self.run_init(language="Türkçe", owner="Ömer Çelik", assistant="Işık")
        from lacklib import check
        self.assertEqual(check.check(self.brain), [])

    def test_other_language_and_brain_language(self):
        self.run_init(language="Türkçe", english_brain=False)
        text = (self.root / "rules" / "core.md").read_text(encoding="utf-8")
        self.assertIn('are in "Türkçe"', text)
        self.assertEqual(json.loads((self.root / ".local" / "config.json").read_text())["english_only"], False)

    def test_existing_files_kept_unless_force(self):
        (self.root / "rules").mkdir()
        (self.root / "rules" / "core.md").write_text("mine\n", encoding="utf-8")
        self.run_init()
        self.assertEqual((self.root / "rules" / "core.md").read_text(encoding="utf-8"), "mine\n")
        self.run_init(force=True)
        self.assertIn("Ann", (self.root / "rules" / "core.md").read_text(encoding="utf-8"))

    def test_keeps_other_config_keys(self):
        self.brain.ensure_local()
        (self.root / ".local" / "config.json").write_text('{"repos": ["~/x"]}', encoding="utf-8")
        self.run_init()
        cfg = json.loads((self.root / ".local" / "config.json").read_text())
        self.assertEqual(cfg["repos"], ["~/x"])

    def test_refuses_upstream_and_public_origin(self):
        git(self.root, "remote", "add", "origin", "https://github.com/%s.git" % core.UPSTREAM_REPO)
        code, msgs = self.run_init()
        self.assertEqual(code, 1)
        self.assertFalse((self.root / "rules").exists())
        git(self.root, "remote", "set-url", "origin", "git@github.com:ann/brain.git")
        code, msgs = self.run_init(check_public=lambda o, r: True)
        self.assertEqual(code, 1)
        self.assertIn("ann/brain is public", msgs[0])
        code, _ = self.run_init(check_public=lambda o, r: True, allow_public=True)
        self.assertEqual(code, 0)

    def test_unknown_visibility_warns_but_continues(self):
        git(self.root, "remote", "add", "origin", "https://github.com/ann/brain")
        code, msgs = self.run_init(check_public=lambda o, r: None)
        self.assertEqual(code, 0)
        self.assertTrue(any("Could not check" in m for m in msgs))

    def test_bad_names_refused(self):
        for bad in ("", 'a"b', "{owner}", "x" * 41, "a\nb"):
            code, _ = self.run_init(owner=bad)
            self.assertEqual(code, 2, bad)
        self.assertFalse((self.root / "rules").exists())

    def test_sync_never_talks_to_the_upstream_template(self):
        git(self.root, "remote", "add", "origin", "https://github.com/%s" % core.UPSTREAM_REPO.upper())
        res = sync.sync(self.brain)
        self.assertTrue(any("public Lack template" in m for m in res.messages), res.messages)


if __name__ == "__main__":
    unittest.main()
