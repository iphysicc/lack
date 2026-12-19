"""adapters/antigravity/install.py against a temp gemini home and a temp brain (copy of the engine)."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ENGINE = Path(__file__).resolve().parent.parent
# Brain and git overrides the host may carry; the child must not see them.
CLEARED = ("LACK_HOME", "GEMINI_HOME", "GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_CONFIG", "GIT_CONFIG_GLOBAL",
           "GIT_CONFIG_SYSTEM", "GIT_CEILING_DIRECTORIES")


def can_symlink():
    with tempfile.TemporaryDirectory() as d:
        try:
            os.symlink(d, os.path.join(d, "l"))
            return True
        except (OSError, NotImplementedError):
            return False


@unittest.skipUnless(can_symlink(), "symlinks are not available")
class InstallTest(unittest.TestCase):
    def setUp(self):
        if shutil.which("sh") is None:
            self.skipTest("no sh")
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        tmp = Path(self._tmp.name).resolve()
        self.tmp = tmp
        self.brain = tmp / "brain"
        shutil.copytree(ENGINE, self.brain / "engine", ignore=shutil.ignore_patterns("__pycache__", "tests"))
        skill = self.brain / "skills" / "lack"
        skill.mkdir(parents=True)
        (skill / "SKILL.md").write_text("---\nname: lack\ndescription: test skill\n---\nbody\n")
        self.home = tmp / "gemini"
        self.config = self.home / "config"
        self.config.mkdir(parents=True)
        self.cfg_file = self.config / "config.json"
        self.cfg_file.write_text('{"plugins": {"other": {"enabled": true}}, "keep": 1}')
        self.local = self.brain / ".local" / "config.json"
        self.plugin = self.config / "plugins" / "lack"
        self.script = self.brain / "engine" / "adapters" / "antigravity" / "install.py"

    def env(self):
        env = {k: v for k, v in os.environ.items() if k not in CLEARED}
        env.update(HOME=str(self.tmp), USERPROFILE=str(self.tmp))
        return env

    def run_install(self, *extra):
        return subprocess.run([sys.executable, str(self.script), "--gemini-home", str(self.home), *extra],
                              capture_output=True, text=True, env=self.env())

    def set_remote(self, url):
        subprocess.run(["git", "-C", str(self.brain), "init", "-q"], check=True, capture_output=True, env=self.env())
        subprocess.run(["git", "-C", str(self.brain), "remote", "add", "origin", url], check=True, capture_output=True, env=self.env())

    def enabled(self):
        return json.loads(self.cfg_file.read_text()).get("plugins", {}).get("lack", {}).get("enabled")

    def test_check_fails_then_install_then_check_passes(self):
        self.assertEqual(self.run_install("--check").returncode, 1)
        res = self.run_install()
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertEqual(self.run_install("--check").returncode, 0)
        for name in ("plugin.json", "hooks.json", "hooks", "rules/AGENTS.md"):
            self.assertTrue((self.plugin / name).is_symlink(), name)
        cfg = json.loads(self.cfg_file.read_text())
        self.assertTrue(cfg["plugins"]["lack"]["enabled"])
        self.assertTrue(cfg["plugins"]["other"]["enabled"])     # other plugins and keys stay
        self.assertEqual(cfg["keep"], 1)
        self.assertEqual(len(json.loads(self.local.read_text())["skills_links"]), 1)

    def test_second_install_is_a_no_op(self):
        self.run_install()
        before = self.local.read_text(), self.cfg_file.read_text()
        self.assertEqual(self.run_install().returncode, 0)
        self.assertEqual((self.local.read_text(), self.cfg_file.read_text()), before)

    def test_invalid_json_leaves_both_configs_unchanged(self):
        self.local.parent.mkdir(parents=True)
        self.local.write_text('{"english_only": true,}')
        self.cfg_file.write_text('{"plugins": {},}')
        res = self.run_install()
        self.assertEqual(res.returncode, 1)
        self.assertIn(str(self.cfg_file), res.stdout)
        self.assertEqual(self.cfg_file.read_text(), '{"plugins": {},}')
        self.assertEqual(self.local.read_text(), '{"english_only": true,}')
        self.assertFalse(self.plugin.exists())
        self.cfg_file.write_text('{"plugins": {}}')                       # now only the brain config is invalid
        res = self.run_install()
        self.assertEqual(res.returncode, 1)
        self.assertIn(str(self.local), res.stdout)
        self.assertEqual(self.local.read_text(), '{"english_only": true,}')

    def test_wrong_types_are_refused(self):
        self.cfg_file.write_text('{"plugins": []}')
        self.assertEqual(self.run_install().returncode, 1)
        self.assertEqual(self.cfg_file.read_text(), '{"plugins": []}')
        self.cfg_file.write_text('{"plugins": {}}')
        self.local.parent.mkdir(parents=True)
        self.local.write_text('{"skills_links": {}}')
        self.assertEqual(self.run_install().returncode, 1)
        self.assertEqual(self.local.read_text(), '{"skills_links": {}}')

    def test_real_file_is_left_alone_and_plugin_stays_disabled(self):
        self.cfg_file.write_text('{"plugins": {"lack": {"enabled": false}}}')
        self.plugin.mkdir(parents=True)
        (self.plugin / "hooks.json").write_text("{}")
        res = self.run_install()
        self.assertEqual(res.returncode, 1)
        self.assertIn("left alone", res.stdout)
        self.assertEqual((self.plugin / "hooks.json").read_text(), "{}")
        self.assertIs(self.enabled(), False)
        self.assertFalse((self.plugin / "hooks").exists())                 # nothing was changed
        self.assertEqual(self.run_install("--check").returncode, 1)

    def test_foreign_link_is_kept(self):
        other = self.tmp / "elsewhere"
        other.mkdir()
        self.plugin.mkdir(parents=True)
        os.symlink(other, self.plugin / "hooks")
        res = self.run_install()
        self.assertEqual(res.returncode, 1)
        self.assertEqual(os.path.realpath(self.plugin / "hooks"), str(other))
        self.assertIsNone(self.enabled())

    def test_dangling_source_fails(self):
        (self.brain / "engine" / "adapters" / "antigravity" / "plugin.json").unlink()
        res = self.run_install()
        self.assertEqual(res.returncode, 1)
        self.assertIn("does not exist", res.stdout)
        self.assertIsNone(self.enabled())

    def test_credentials_are_never_persisted(self):
        self.set_remote("https://user:secret@github.com/owner/repo.git")
        res = self.run_install()
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertFalse((self.plugin / "recovery-url").exists())
        self.assertNotIn("secret", res.stdout + res.stderr)

    def test_ssh_remote_is_reported_not_written(self):
        self.set_remote("git@github.com:owner/repo.git")
        res = self.run_install()
        self.assertEqual(res.returncode, 0)
        self.assertIn("not a plain https", res.stdout)
        self.assertFalse((self.plugin / "recovery-url").exists())

    def test_https_remote_is_written_and_stale_is_caught(self):
        self.set_remote("https://github.com/owner/repo.git")
        self.assertEqual(self.run_install().returncode, 0)
        self.assertEqual((self.plugin / "recovery-url").read_text().strip(), "https://github.com/owner/repo")
        (self.plugin / "recovery-url").write_text("https://github.com/owner/old\n")
        self.assertEqual(self.run_install("--check").returncode, 1)
        self.assertEqual(self.run_install().returncode, 0)
        self.assertEqual(self.run_install("--check").returncode, 0)

    def test_credentialed_recovery_file_is_reported(self):
        self.run_install()
        (self.plugin / "recovery-url").write_text("https://user:secret@github.com/owner/repo\n")
        res = self.run_install("--check")
        self.assertEqual(res.returncode, 1)
        self.assertNotIn("secret", res.stdout)

    def test_skill_link_replaced_by_empty_directory_fails(self):
        self.assertEqual(self.run_install().returncode, 0)
        link = self.config / "skills" / "lack"
        link.unlink()
        link.mkdir()
        self.assertEqual(self.run_install("--check").returncode, 1)
        self.assertEqual(self.run_install().returncode, 1)

    def test_skill_link_to_another_checkout_fails(self):
        self.assertEqual(self.run_install().returncode, 0)
        other = self.tmp / "other" / "skills" / "lack"
        other.mkdir(parents=True)
        (other / "SKILL.md").write_text("---\nname: lack\ndescription: other\n---\n")
        link = self.config / "skills" / "lack"
        link.unlink()
        os.symlink(other, link)
        res = self.run_install("--check")
        self.assertEqual(res.returncode, 1)
        self.assertIn("not to", res.stdout)

    def test_check_never_succeeds_on_incomplete_install(self):
        self.run_install()
        (self.plugin / "hooks.json").unlink()
        self.assertEqual(self.run_install("--check").returncode, 1)

    def test_missing_home(self):
        shutil.rmtree(self.home)
        self.assertEqual(self.run_install().returncode, 1)


if __name__ == "__main__":
    unittest.main()
