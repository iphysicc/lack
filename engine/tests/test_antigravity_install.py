"""adapters/antigravity/install.py against a temp gemini home and a temp brain (copy of the engine)."""
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ENGINE = Path(__file__).resolve().parent.parent


class InstallTest(unittest.TestCase):
    def setUp(self):
        if shutil.which("sh") is None:
            self.skipTest("no sh")
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        tmp = Path(self._tmp.name).resolve()
        self.brain = tmp / "brain"
        shutil.copytree(ENGINE, self.brain / "engine", ignore=shutil.ignore_patterns("__pycache__", "tests"))
        skill = self.brain / "skills" / "lack"
        skill.mkdir(parents=True)
        (skill / "SKILL.md").write_text("---\nname: lack\ndescription: test skill\n---\nbody\n")
        self.home = tmp / "gemini"
        (self.home / "config").mkdir(parents=True)
        (self.home / "config" / "config.json").write_text('{"plugins": {"other": {"enabled": true}}}')
        self.script = self.brain / "engine" / "adapters" / "antigravity" / "install.py"

    def run_install(self, *extra):
        return subprocess.run([sys.executable, str(self.script), "--gemini-home", str(self.home), *extra],
                              capture_output=True, text=True, env={"PATH": "/usr/bin:/bin", "HOME": str(self.home)})

    def test_check_fails_then_install_then_check_passes(self):
        self.assertEqual(self.run_install("--check").returncode, 1)
        res = self.run_install()
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertEqual(self.run_install("--check").returncode, 0)
        plugin = self.home / "config" / "plugins" / "lack"
        for name in ("plugin.json", "hooks.json", "hooks", "rules/AGENTS.md"):
            self.assertTrue((plugin / name).is_symlink(), name)
        cfg = json.loads((self.home / "config" / "config.json").read_text())
        self.assertTrue(cfg["plugins"]["lack"]["enabled"])
        self.assertTrue(cfg["plugins"]["other"]["enabled"])     # other plugins stay
        local = json.loads((self.brain / ".local" / "config.json").read_text())
        self.assertEqual(len(local["skills_links"]), 1)

    def test_second_install_is_a_no_op(self):
        self.run_install()
        before = (self.brain / ".local" / "config.json").read_text()
        self.assertEqual(self.run_install().returncode, 0)
        self.assertEqual((self.brain / ".local" / "config.json").read_text(), before)

    def test_real_file_is_left_alone(self):
        plugin = self.home / "config" / "plugins" / "lack"
        plugin.mkdir(parents=True)
        (plugin / "hooks.json").write_text("{}")
        res = self.run_install()
        self.assertEqual(res.returncode, 1)
        self.assertIn("left alone", res.stdout)
        self.assertEqual((plugin / "hooks.json").read_text(), "{}")

    def test_missing_home(self):
        shutil.rmtree(self.home)
        self.assertEqual(self.run_install().returncode, 1)


if __name__ == "__main__":
    unittest.main()
