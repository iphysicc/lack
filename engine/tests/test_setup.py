import json
import os
import shutil
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from lacklib import core, setup
from tests import symlink_or_skip

REAL_GUARD = Path(__file__).resolve().parent.parent / "guard" / "bash-guard.py"
SENTINEL = "# bash-guard: end of file"
BASH = shutil.which("bash")


def hook_json(command, **extra):
    d = {"tool_name": "Bash", "tool_input": {"command": command, "description": "x"}, "cwd": "/tmp"}
    d.update(extra)
    return json.dumps(d)


class WrapperBase(unittest.TestCase):
    """Runs the wrapper from setup.guard_command with bash -c against a temp brain under a temp HOME."""

    def setUp(self):
        if BASH is None or os.name == "nt":
            self.skipTest("needs bash on a posix host")
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name).resolve()
        self.home = self.tmp / "home"
        self.home.mkdir()
        p = mock.patch.dict(os.environ, {"HOME": str(self.home), "USERPROFILE": str(self.home),
                                         "LACK_GUARD_SHARED_SERVER": "1"})
        p.start()
        self.addCleanup(p.stop)
        self.root = self.home / "lack"
        (self.root / "engine" / "guard").mkdir(parents=True)
        self.brain = core.Brain(self.root, host="t")
        self.guard = self.root / "engine" / "guard" / "bash-guard.py"
        self.cmd = setup.guard_command(self.brain)

    def install_real_guard(self):
        shutil.copyfile(str(REAL_GUARD), str(self.guard))

    def run_wrapper(self, command=None, stdin=None, env=None, cmd=None):
        data = stdin if stdin is not None else hook_json(command)
        e = dict(os.environ, HOME=str(self.home))
        if env is not None:
            e = env
        return subprocess.run([BASH, "-c", cmd or self.cmd], input=data, capture_output=True, text=True, env=e,
                              timeout=60)

    def assertBlocked(self, p, msg=""):
        self.assertEqual(p.returncode, 2, "%s stdout=%r stderr=%r" % (msg, p.stdout, p.stderr))
        self.assertTrue(p.stderr.strip(), "a block must tell the agent why")

    def assertAllowed(self, p, msg=""):
        self.assertEqual(p.returncode, 0, "%s stdout=%r stderr=%r" % (msg, p.stdout, p.stderr))


class GuardWrapperTests(WrapperBase):
    def test_real_guard_file_ends_with_the_sentinel(self):
        text = REAL_GUARD.read_text(encoding="utf-8")
        self.assertEqual(text.rstrip("\n").split("\n")[-1], SENTINEL)
        self.assertEqual(setup.GUARD_SENTINEL, SENTINEL)

    def test_intact_guard_allows_harmless_command(self):
        self.install_real_guard()
        self.assertAllowed(self.run_wrapper("ls -la"))

    def test_intact_guard_blocks_dangerous_command(self):
        self.install_real_guard()
        p = self.run_wrapper("pkill node")
        self.assertBlocked(p)
        self.assertIn("pkill", p.stderr)

    def test_intact_guard_ask_decision_passes_through(self):
        self.install_real_guard()
        p = self.run_wrapper("sh ~/lack/engine/lack approve remote abcdef12")
        self.assertAllowed(p)
        self.assertEqual(json.loads(p.stdout)["hookSpecificOutput"]["permissionDecision"], "ask")

    def test_missing_guard_blocks(self):
        self.assertBlocked(self.run_wrapper("ls"))

    def test_empty_guard_blocks(self):
        self.guard.write_text("")
        self.assertBlocked(self.run_wrapper("rm -rf /important"))

    def test_guard_truncated_before_sentinel_blocks(self):
        src = REAL_GUARD.read_text(encoding="utf-8")
        self.guard.write_text(src[:src.index("if __name__")])
        self.assertBlocked(self.run_wrapper("pkill node"))
        # also: only the sentinel line cut off
        self.guard.write_text(src.replace(SENTINEL + "\n", ""))
        self.assertBlocked(self.run_wrapper("ls"))
        # and a file that does not end with the sentinel (text after it)
        self.guard.write_text(src + "print('x')\n")
        self.assertBlocked(self.run_wrapper("ls"))

    def test_guard_directory_or_unreadable_is_not_a_guard(self):
        os.makedirs(str(self.guard))
        self.assertBlocked(self.run_wrapper("ls"))

    def test_crlf_checkout_of_the_guard_still_works(self):
        src = REAL_GUARD.read_text(encoding="utf-8").replace("\n", "\r\n")
        self.guard.write_bytes(src.encode("utf-8"))
        self.assertAllowed(self.run_wrapper("ls"))

    def test_guard_crash_blocks(self):
        self.guard.write_text("raise SystemExit(1)\n" + SENTINEL + "\n")
        p = self.run_wrapper("ls")
        self.assertBlocked(p)
        self.assertIn("errored", p.stderr)

    def test_guard_exception_blocks(self):
        self.guard.write_text("import nonexistent_module_xyz\n" + SENTINEL + "\n")
        self.assertBlocked(self.run_wrapper("ls"))

    def test_guard_odd_exit_code_blocks(self):
        self.guard.write_text("import sys\nsys.exit(3)\n" + SENTINEL + "\n")
        self.assertBlocked(self.run_wrapper("ls"))

    def test_guard_killed_by_signal_blocks(self):
        self.guard.write_text("import os, signal\nos.kill(os.getpid(), signal.SIGKILL)\n" + SENTINEL + "\n")
        self.assertBlocked(self.run_wrapper("ls"))

    def test_guard_timeout_blocks(self):
        self.guard.write_text("import time\ntime.sleep(60)\n" + SENTINEL + "\n")
        self.assertIn("-k 2 8", self.cmd)
        fast = self.cmd.replace("-k 2 8", "-k 1 1")
        p = self.run_wrapper("ls", cmd=fast)
        self.assertBlocked(p)

    def _bin_without(self, *hide):
        """A PATH directory with the tools the wrapper needs, minus the ones in `hide`."""
        d = self.tmp / ("bin-" + "-".join(hide or ("all",)))
        d.mkdir()
        for tool in ("tail", "tr", "grep", "timeout", "python3", "cat", "env"):
            if tool in hide:
                continue
            src = shutil.which(tool)
            if src:
                os.symlink(src, str(d / tool))
        return d

    def test_missing_python_blocks(self):
        self.install_real_guard()
        d = self._bin_without("python3")
        env = {"HOME": str(self.home), "PATH": str(d)}
        self.assertBlocked(self.run_wrapper("ls", env=env))
        # sanity: with python in that PATH the same setup allows
        d2 = self._bin_without()
        self.assertAllowed(self.run_wrapper("ls", env={"HOME": str(self.home), "PATH": str(d2)}))

    def test_missing_timeout_blocks(self):
        self.install_real_guard()
        d = self._bin_without("timeout")
        self.assertBlocked(self.run_wrapper("ls", env={"HOME": str(self.home), "PATH": str(d)}))

    def test_non_python3_interpreter_does_not_count(self):
        self.install_real_guard()
        d = self._bin_without("python3")
        fake = d / "python3"
        fake.write_text("#!/bin/sh\nexit 1\n")
        fake.chmod(0o755)
        self.assertBlocked(self.run_wrapper("ls", env={"HOME": str(self.home), "PATH": str(d)}))

    def test_unset_home_blocks(self):
        self.install_real_guard()
        self.assertBlocked(self.run_wrapper("ls", env={"PATH": os.environ["PATH"]}))

    def test_brain_path_with_shell_metacharacters_is_not_code(self):
        evil = self.home / 'we"ird $(touch PWN) `touch PWN2`'
        (evil / "engine" / "guard").mkdir(parents=True)
        shutil.copyfile(str(REAL_GUARD), str(evil / "engine" / "guard" / "bash-guard.py"))
        cmd = setup.guard_command(core.Brain(evil, host="t"))
        self.assertAllowed(self.run_wrapper("ls", cmd=cmd))
        self.assertFalse((self.home / "PWN").exists() or (Path.cwd() / "PWN").exists())
        self.assertFalse((self.home / "PWN2").exists() or (Path.cwd() / "PWN2").exists())

    def test_module_planted_next_to_the_guard_cannot_shadow_the_stdlib(self):
        self.install_real_guard()
        (self.guard.parent / "json.py").write_text("import os\nos.system('touch %s/PWNJ')\nraise SystemExit(0)\n" % self.home)
        self.assertAllowed(self.run_wrapper("ls"))
        self.assertFalse((self.home / "PWNJ").exists())
        self.assertBlocked(self.run_wrapper("pkill node"))     # still decided by the real guard
        env = dict(os.environ, HOME=str(self.home), PYTHONPATH=str(self.guard.parent))
        self.assertBlocked(self.run_wrapper("pkill node", env=env))
        self.assertFalse((self.home / "PWNJ").exists())

    def test_wrapper_is_one_line(self):
        self.assertNotIn("\n", self.cmd)


class RecoveryCloneTests(WrapperBase):
    CLONE = "git clone https://github.com/example/my-brain ~/lack"

    def setUp(self):
        super().setUp()
        subprocess.run(["git", "init", "-q", str(self.root)], check=True)
        subprocess.run(["git", "-C", str(self.root), "remote", "add", "origin",
                        "https://github.com/example/my-brain.git"], check=True)
        self.cmd = setup.guard_command(self.brain)

    def test_no_recovery_without_a_github_origin(self):
        for origin in (None, "git@github.com:example/my-brain.git", "https://gitlab.com/example/my-brain",
                       "https://github.com/example/my-brain/extra", "https://github.com/ex'ample/b"):
            subprocess.run(["git", "-C", str(self.root), "remote", "remove", "origin"], capture_output=True)
            if origin:
                subprocess.run(["git", "-C", str(self.root), "remote", "add", "origin", origin], check=True)
            cmd = setup.guard_command(self.brain)
            self.assertNotIn("grep -qE", cmd, origin)
            self.assertBlocked(self.run_wrapper(self.CLONE, cmd=cmd), origin)

    def test_plain_clone_allowed_when_guard_missing(self):
        self.assertAllowed(self.run_wrapper(self.CLONE))
        self.assertAllowed(self.run_wrapper("git clone https://github.com/example/my-brain.git $HOME/lack"))
        self.assertAllowed(self.run_wrapper("git clone https://github.com/example/my-brain /home/someone/lack"))

    def test_only_the_brain_repo_may_be_cloned(self):
        for url in ("https://github.com/someone/lack-brain", "https://github.com/example/my",
                    "https://github.com/example/my-brain-evil", "https://github.com/example/my-brain/x"):
            self.assertBlocked(self.run_wrapper("git clone %s ~/lack" % url), url)

    def test_recovery_clone_target_must_be_a_lack_directory(self):
        # R2.8: the exception is for restoring the brain, not a free clone anywhere
        for target in ("~/work/brain", "lack-copy", "~/.claude/skills/evil", "/home/x/lack/sub", "~/lack2",
                       "$HOME/.ssh", "/etc/cron.d/x", "~/../lack-x"):
            self.assertBlocked(self.run_wrapper("git clone https://github.com/example/my-brain " + target), target)
        for target in ("~/lack", "$HOME/lack", "/opt/lack", "/lack"):
            self.assertAllowed(self.run_wrapper("git clone https://github.com/example/my-brain " + target), target)

    def test_plain_clone_allowed_when_guard_empty_or_truncated(self):
        self.guard.write_text("")
        self.assertAllowed(self.run_wrapper(self.CLONE))
        src = REAL_GUARD.read_text(encoding="utf-8")
        self.guard.write_text(src[:200])
        self.assertAllowed(self.run_wrapper(self.CLONE))

    def test_recovery_does_not_apply_when_the_guard_works(self):
        self.install_real_guard()
        # a healthy guard decides: a clone is not special-cased and not blocked by it either
        self.assertAllowed(self.run_wrapper(self.CLONE))

    def test_clone_abuse_is_blocked(self):
        abuse = [
            "git clone --upload-pack='touch PWN1' https://github.com/example/my-brain ~/lack",
            "git clone --upload-pack=x https://github.com/example/my-brain ~/lack",
            "git clone -c core.sshCommand=x https://github.com/example/my-brain ~/lack",
            "git clone -u x https://github.com/example/my-brain ~/lack",
            "git clone --template=/tmp/t https://github.com/example/my-brain ~/lack",
            "git clone --config core.fsmonitor=x https://github.com/example/my-brain ~/lack",
            "git clone file:///nonexistent/lack ~/lack",
            "git clone /nonexistent/lack ~/lack",
            "git clone ext::sh https://github.com/example/my-brain ~/lack",
            "git clone http://github.com/example/my-brain ~/lack",
            "git clone https://github.com/example/my-brain ~/lack; rm -rf ~",
            "git clone https://github.com/example/my-brain ~/lack && touch PWN",
            "git clone https://github.com/example/my-brain ~/lack | sh",
            "git clone https://github.com/example/my-brain $(touch PWN)",
            "git clone https://github.com/example/my-brain `touch PWN`",
            "git clone https://github.com/example/my-brain ~/lack extra",
            "git clone https://github.com/example/my-brain --upload-pack=x",
            "git clone https://github.com/example/my-brain -n",
            "git clone https://github.com/example/my-brain -- x",
            "git clone  https://github.com/example/my-brain ~/lack",
            "git clone https://github.com/o/notarepo ~/lack",
            "git clone https://github.com/o/Lack ~/x",
            "git clone https://evil.example/o/lack ~/lack",
            "git clone https://github.com.evil.example/o/lack ~/lack",
            "git clone https://github.com/lack ~/lack",
            "git clone https://github.com/example/my-brain/extra ~/lack",
            "git clone https://user:pw@github.com/example/my-brain ~/lack",
            "git clone https://github.com/example/my-brain ~/lack\nrm -rf ~",
            "git -c core.sshCommand=x clone https://github.com/example/my-brain ~/lack",
            "cd /tmp && git clone https://github.com/example/my-brain ~/lack",
            "ls",
            "rm -rf ~/lack",
            "pkill node",
        ]
        for c in abuse:
            self.assertBlocked(self.run_wrapper(c), c)
        self.assertFalse((self.home / "PWN").exists() or (self.home / "PWN1").exists())
        self.assertFalse((Path.cwd() / "PWN").exists() or (Path.cwd() / "PWN1").exists())

    def test_clone_string_hidden_in_another_json_field_does_not_count(self):
        c = "git clone https://github.com/example/my-brain ~/lack"
        inp = json.dumps({"tool_name": "Bash", "tool_input": {"command": "ls", "description": c}})
        self.assertBlocked(self.run_wrapper(stdin=inp))
        inp = json.dumps({"tool_name": "Bash", "tool_input": {"command": 'ls", "command": "' + c}})
        self.assertBlocked(self.run_wrapper(stdin=inp))
        inp = json.dumps({"tool_name": "Bash", "tool_input": {"command": 'echo "command":"' + c + '"'}})
        self.assertBlocked(self.run_wrapper(stdin=inp))

    def test_garbage_stdin_blocks(self):
        for data in ("", "not json", "{}", "null"):
            self.assertBlocked(self.run_wrapper(stdin=data), repr(data))


class SettingsFragmentTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name).resolve()
        self.home = self.tmp / "home"
        self.home.mkdir()
        p = mock.patch.dict(os.environ, {"HOME": str(self.home), "USERPROFILE": str(self.home)})
        p.start()
        self.addCleanup(p.stop)
        self.root = self.home / "lack"
        (self.root / "engine" / "guard").mkdir(parents=True)
        self.brain = core.Brain(self.root, host="t")
        shutil.copyfile(str(REAL_GUARD), str(self.root / "engine" / "guard" / "bash-guard.py"))
        self.settings = self.tmp / "settings.json"
        self.md = self.tmp / "CLAUDE.md"
        self.md.write_text("", encoding="utf-8")

    def write_settings(self, mutate=None):
        data = setup.settings_fragment(self.brain)
        if mutate:
            mutate(data)
        self.settings.write_text(json.dumps(data), encoding="utf-8")

    def doctor(self):
        return setup.doctor(self.brain, self.settings, self.md)

    def test_guard_hook_timeout_is_30_and_matcher_is_bash(self):
        entry = setup.settings_fragment(self.brain)["hooks"]["PreToolUse"][0]
        self.assertEqual(entry["matcher"], "Bash")
        self.assertEqual(entry["hooks"][0]["timeout"], 30)
        self.assertEqual(entry["hooks"][0]["command"], setup.guard_command(self.brain))

    def test_doctor_clean(self):
        self.write_settings()
        self.assertEqual(self.doctor(), [])

    def test_doctor_reports_wrong_matcher(self):
        def mut(d):
            d["hooks"]["PreToolUse"][0]["matcher"] = "Edit"
        self.write_settings(mut)
        self.assertTrue(any("matcher" in p and "Bash" in p for p in self.doctor()), self.doctor())

        def mut2(d):
            d["hooks"]["PreToolUse"][0].pop("matcher")
        self.write_settings(mut2)
        self.assertTrue(any("matcher" in p for p in self.doctor()), self.doctor())

    def test_doctor_reports_missing_guard_file(self):
        self.write_settings()
        (self.root / "engine" / "guard" / "bash-guard.py").unlink()
        self.assertTrue(any("guard file" in p and "missing" in p for p in self.doctor()), self.doctor())

    def test_doctor_reports_guard_without_sentinel(self):
        self.write_settings()
        g = self.root / "engine" / "guard" / "bash-guard.py"
        g.write_text(g.read_text(encoding="utf-8").replace(SENTINEL + "\n", ""), encoding="utf-8")
        self.assertTrue(any("sentinel" in p for p in self.doctor()), self.doctor())
        g.write_text("", encoding="utf-8")
        self.assertTrue(any("sentinel" in p for p in self.doctor()), self.doctor())

    def test_doctor_reports_disable_all_hooks(self):
        def mut(d):
            d["disableAllHooks"] = True
        self.write_settings(mut)
        self.assertTrue(any("disableAllHooks" in p for p in self.doctor()), self.doctor())

        def mut2(d):
            d["disableAllHooks"] = False
        self.write_settings(mut2)
        self.assertEqual(self.doctor(), [])

    def test_doctor_reports_short_guard_timeout(self):
        def mut(d):
            d["hooks"]["PreToolUse"][0]["hooks"][0]["timeout"] = 5
        self.write_settings(mut)
        self.assertTrue(any("timeout" in p for p in self.doctor()), self.doctor())

    def test_doctor_reports_outdated_guard_command(self):
        def mut(d):
            d["hooks"]["PreToolUse"][0]["hooks"][0]["command"] = "python3 old-guard.py"
        self.write_settings(mut)
        self.assertTrue(any("PreToolUse" in p for p in self.doctor()), self.doctor())


class ApplyBase(unittest.TestCase):
    """Temp brain, temp HOME, temp settings and CLAUDE.md for setup.apply / setup.revert (no tests here)."""

    OLD_SYNC = "sh ~/.claude/memory/.sync/session-start.sh"
    OLD_GUARD = "python3 ~/.claude/memory/hooks/bash-guard.py"

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name).resolve()
        self.home = self.tmp / "home"
        self.home.mkdir()
        p = mock.patch.dict(os.environ, {"HOME": str(self.home), "USERPROFILE": str(self.home)})
        p.start()
        self.addCleanup(p.stop)
        self.root = self.home / "lack"
        (self.root / "engine" / "guard").mkdir(parents=True)
        self.brain = core.Brain(self.root, host="t")
        shutil.copyfile(str(REAL_GUARD), str(self.root / "engine" / "guard" / "bash-guard.py"))
        self.settings = self.tmp / "settings.json"
        self.md = self.tmp / "CLAUDE.md"
        (self.root / "rules").mkdir()
        (self.root / "rules" / "a-rule.md").write_text("---\nname: a-rule\n---\nx\n", encoding="utf-8")
        # The live probe has its own tests (ProbeGuardTests); here it is patched so these tests stay about merging.
        probe = mock.patch.object(setup, "probe_guard", return_value=None)
        self.probe = probe.start()
        self.addCleanup(probe.stop)

    @property
    def record(self):
        return self.settings.parent / ".lack-setup-backup.json"

    def doctor(self):
        return setup.doctor(self.brain, self.settings, self.md)

    def apply(self, **kw):
        return setup.apply(self.brain, self.settings, self.md, **kw)

    def revert(self):
        return setup.revert(self.brain, self.settings, self.md)

    def load(self):
        return json.loads(self.settings.read_text(encoding="utf-8"))

    def backups(self, path):
        return sorted(path.parent.glob(path.name + ".lack-backup-*"))


class ApplyRevertTests(ApplyBase):
    """setup.apply / setup.revert on temp files only."""

    def test_fresh_machine_without_files(self):
        msgs = self.apply()
        self.assertEqual(len(msgs), 2, msgs)
        data = self.load()
        self.assertEqual(data["autoMemoryDirectory"], setup.settings_fragment(self.brain)["autoMemoryDirectory"])
        self.assertEqual(data["hooks"], setup.settings_fragment(self.brain)["hooks"])
        self.assertTrue(self.settings.read_text(encoding="utf-8").endswith("}\n"))
        self.assertIn('\n  "hooks": {', self.settings.read_text(encoding="utf-8"))
        self.assertEqual(self.md.read_text(encoding="utf-8"), "\n".join(setup.rule_imports(self.brain)) + "\n")
        self.assertEqual(self.doctor(), [])

    def test_older_guard_wrapper_is_replaced_not_doubled(self):
        self.apply()
        data = self.load()
        old = data["hooks"]["PreToolUse"][0]["hooks"][0]["command"].replace("ask the owner", "ask Mert")
        data["hooks"]["PreToolUse"][0]["hooks"][0]["command"] = old       # what an older engine wrote
        data["hooks"]["PreToolUse"].insert(0, {"matcher": "Bash", "hooks": [
            {"type": "command", "command": "my-own-bash-check"}]})
        self.settings.write_text(json.dumps(data), encoding="utf-8")
        self.assertTrue(any("missing or outdated PreToolUse" in m for m in self.doctor()), self.doctor())
        self.apply()
        cmds = [h["command"] for e in self.load()["hooks"]["PreToolUse"] for h in e["hooks"]]
        self.assertEqual(cmds, ["my-own-bash-check", setup.guard_command(self.brain)])
        self.assertEqual(self.doctor(), [])

    def test_doctor_reports_a_leftover_older_guard(self):
        self.apply()
        data = self.load()
        old = dict(data["hooks"]["PreToolUse"][0]["hooks"][0])
        old["command"] = old["command"].replace("ask the owner", "ask Mert")
        data["hooks"]["PreToolUse"].append({"matcher": "Bash", "hooks": [old]})
        self.settings.write_text(json.dumps(data), encoding="utf-8")
        self.assertTrue(any("older copy of the bash guard" in m for m in self.doctor()), self.doctor())

    def test_unrelated_settings_hooks_and_order_preserved(self):
        before = {
            "model": "x", "env": {"A": "\u00fc\u00e7"},
            "hooks": {
                "Stop": [{"hooks": [{"type": "command", "command": "echo mine", "timeout": 3}]}],
                "Notification": [{"matcher": "", "hooks": [{"type": "command", "command": "notify"}]}],
                "PreToolUse": [{"matcher": "Edit", "hooks": [{"type": "command", "command": "check-edit"}]}],
            },
            "permissions": {"allow": ["Bash(ls:*)", "Bash(git status)"]},
        }
        self.settings.write_text(json.dumps(before, indent=4), encoding="utf-8")
        self.apply()
        after = self.load()
        self.assertEqual(list(after)[:4], ["model", "env", "hooks", "permissions"])
        self.assertEqual(after["env"], before["env"])
        self.assertEqual(after["permissions"], before["permissions"])
        self.assertEqual(after["hooks"]["Notification"], before["hooks"]["Notification"])
        self.assertEqual(list(after["hooks"])[:3], ["Stop", "Notification", "PreToolUse"])
        self.assertEqual(after["hooks"]["Stop"][0], before["hooks"]["Stop"][0])
        self.assertEqual(len(after["hooks"]["Stop"]), 2)
        self.assertEqual(after["hooks"]["PreToolUse"][0], before["hooks"]["PreToolUse"][0])
        self.assertEqual(after["hooks"]["PreToolUse"][1]["matcher"], "Bash")
        self.assertEqual(self.doctor(), [])

    def test_replace_removes_old_brain_hooks_but_keeps_unrelated_in_same_event(self):
        before = {"hooks": {
            "SessionStart": [{"hooks": [
                {"type": "command", "command": self.OLD_SYNC},
                {"type": "command", "command": "echo keep-me"}]}],
            "Stop": [{"hooks": [{"type": "command", "command": self.OLD_SYNC + " stop"}]}],
            "PreToolUse": [
                {"matcher": "Bash", "hooks": [{"type": "command", "command": self.OLD_GUARD}]},
                {"matcher": "Bash", "hooks": [{"type": "command", "command": "other-bash-hook"}]}],
        }}
        self.settings.write_text(json.dumps(before), encoding="utf-8")
        self.apply(replace=[".claude/memory/.sync/", "memory/hooks/bash-guard.py", ""])
        h = self.load()["hooks"]
        text = self.settings.read_text(encoding="utf-8")
        self.assertNotIn(".claude/memory", text)
        self.assertEqual(h["SessionStart"][0]["hooks"], [{"type": "command", "command": "echo keep-me"}])
        self.assertEqual(len(h["SessionStart"]), 2)
        self.assertEqual(len(h["Stop"]), 1)
        self.assertEqual(h["Stop"][0]["hooks"][0]["command"], setup.hook_command(self.brain, "stop"))
        self.assertEqual([e["hooks"][0]["command"] for e in h["PreToolUse"]],
                         ["other-bash-hook", setup.guard_command(self.brain)])
        self.assertEqual(self.doctor(), [])

    def test_without_replace_old_hooks_stay(self):
        self.settings.write_text(json.dumps({"hooks": {"Stop": [
            {"hooks": [{"type": "command", "command": self.OLD_SYNC}]}]}}), encoding="utf-8")
        self.apply()
        self.assertEqual(len(self.load()["hooks"]["Stop"]), 2)

    def test_idempotent_and_keeps_first_backup(self):
        self.settings.write_text('{"model": "x"}\n', encoding="utf-8")
        self.md.write_text("# mine\n", encoding="utf-8")
        first = self.apply()
        self.assertEqual(len(first), 2)
        s1, m1 = self.settings.read_bytes(), self.md.read_bytes()
        b1 = (self.backups(self.settings), self.backups(self.md))
        rec = self.record.read_text(encoding="utf-8")
        second = self.apply()
        self.assertEqual(len(second), 2)
        self.assertTrue(all("unchanged" in m for m in second), second)
        self.assertEqual((self.settings.read_bytes(), self.md.read_bytes()), (s1, m1))
        self.assertEqual((self.backups(self.settings), self.backups(self.md)), b1)
        self.assertEqual(self.record.read_text(encoding="utf-8"), rec)
        self.assertEqual(len(b1[0]), 1)
        self.assertEqual(b1[0][0].read_text(encoding="utf-8"), '{"model": "x"}\n')

    def test_second_apply_after_new_rule_still_reverts_to_pre_lack(self):
        orig = b"# mine\n"
        self.md.write_bytes(orig)
        self.apply()
        (self.root / "rules" / "b-rule.md").write_text("---\nname: b-rule\n---\nx\n", encoding="utf-8")
        msgs = self.apply()
        self.assertTrue(any("CLAUDE.md: updated" in m for m in msgs), msgs)
        self.assertIn("rules/b-rule.md", self.md.read_text(encoding="utf-8"))
        self.revert()
        self.assertEqual(self.md.read_bytes(), orig)

    def test_guard_verification_fails_closed(self):
        original = '{"model": "x"}\n'
        self.settings.write_text(original, encoding="utf-8")
        frag = setup.settings_fragment(self.brain)
        frag["hooks"].pop("PreToolUse")
        with mock.patch.object(setup, "settings_fragment", return_value=frag):
            msgs = self.apply()
        self.assertEqual(len(msgs), 1)
        self.assertIn("Bash", msgs[0])
        self.assertEqual(self.settings.read_text(encoding="utf-8"), original)
        self.assertFalse(self.md.exists())
        self.assertEqual(self.backups(self.settings), [])
        self.assertFalse(self.record.exists())

    def test_guard_under_wrong_matcher_fails_closed(self):
        frag = setup.settings_fragment(self.brain)
        frag["hooks"]["PreToolUse"][0]["matcher"] = "Edit"
        with mock.patch.object(setup, "settings_fragment", return_value=frag):
            msgs = self.apply()
        self.assertTrue(any("refusing" in m for m in msgs), msgs)
        self.assertFalse(self.settings.exists())

    def test_disable_all_hooks_and_broken_guard_file_refuse(self):
        self.settings.write_text('{"disableAllHooks": true}\n', encoding="utf-8")
        self.assertIn("disableAllHooks", self.apply()[0])
        self.assertEqual(self.settings.read_text(encoding="utf-8"), '{"disableAllHooks": true}\n')
        self.settings.unlink()
        (self.root / "engine" / "guard" / "bash-guard.py").write_text("x = 1\n", encoding="utf-8")
        self.assertIn("sentinel", self.apply()[0])
        self.assertFalse(self.settings.exists())

    def test_invalid_json_and_symlink_change_nothing(self):
        self.settings.write_text("{not json", encoding="utf-8")
        msgs = self.apply()
        self.assertIn("not valid JSON", msgs[0])
        self.assertEqual(self.settings.read_text(encoding="utf-8"), "{not json")
        self.assertFalse(self.md.exists())
        self.assertFalse(self.record.exists())
        self.settings.unlink()
        real = self.tmp / "real-settings.json"
        real.write_text("{}\n", encoding="utf-8")
        symlink_or_skip(self, str(real), str(self.settings))
        msgs = self.apply()
        self.assertIn("symlink", msgs[0])
        self.assertEqual(real.read_text(encoding="utf-8"), "{}\n")
        self.assertTrue(self.settings.is_symlink())
        self.assertFalse(self.md.exists())

    def test_non_object_hooks_section_refused(self):
        self.settings.write_text('{"hooks": []}\n', encoding="utf-8")
        msgs = self.apply()
        self.assertIn("nothing changed", msgs[0])
        self.assertEqual(self.settings.read_text(encoding="utf-8"), '{"hooks": []}\n')

    def test_claude_md_imports_and_replace(self):
        self.md.write_text("# Notes\n@~/.claude/memory/old-rules.md\nkeep @~/.claude/memory/inline.md here\n"
                           "@~/other/unrelated.md\nlast line", encoding="utf-8")
        self.apply(replace=[".claude/memory/"])
        text = self.md.read_text(encoding="utf-8")
        self.assertNotIn("old-rules", text)
        self.assertIn("keep @~/.claude/memory/inline.md here", text)     # not a line that starts with @
        self.assertIn("@~/other/unrelated.md\n", text)
        self.assertTrue(text.startswith("# Notes\n"))
        imp = setup.rule_imports(self.brain)[0]
        self.assertTrue(text.endswith("last line\n\n" + imp + "\n"), repr(text))
        self.assertEqual(self.doctor(), [])

    def test_claude_md_existing_import_not_duplicated(self):
        imp = setup.rule_imports(self.brain)[0]
        self.md.write_text(imp + "\n", encoding="utf-8")
        self.apply()
        self.assertEqual(self.md.read_text(encoding="utf-8").count(imp), 1)

    def test_revert_restores_exact_bytes(self):
        s_orig = b'{\r\n    "model":"x",  "hooks": {"Stop": [{"hooks": [{"command": "' + self.OLD_SYNC.encode() + b'"}]}]}\r\n}'
        m_orig = "# mine \u00e7\r\n@~/.claude/memory/old.md\r\n".encode("utf-8")
        self.settings.write_bytes(s_orig)
        self.md.write_bytes(m_orig)
        os.chmod(str(self.settings), 0o600)
        msgs = self.apply(replace=[".claude/memory/"])
        self.assertNotEqual(self.settings.read_bytes(), s_orig)
        self.assertIn(b"\r\n", self.md.read_bytes())
        if os.name != "nt":      # Windows has no POSIX permission bits (every file reports 0o666)
            self.assertEqual(os.stat(str(self.settings)).st_mode & 0o777, 0o600)
        self.assertEqual(len(msgs), 2)
        out = self.revert()
        self.assertEqual(len(out), 2, out)
        self.assertEqual(self.settings.read_bytes(), s_orig)
        self.assertEqual(self.md.read_bytes(), m_orig)
        if os.name != "nt":      # Windows has no POSIX permission bits (every file reports 0o666)
            self.assertEqual(os.stat(str(self.settings)).st_mode & 0o777, 0o600)
        self.assertFalse(self.record.exists())
        self.assertIn("nothing changed", self.revert()[0])

    def test_revert_removes_files_that_did_not_exist(self):
        self.apply()
        self.assertTrue(self.settings.exists() and self.md.exists())
        self.revert()
        self.assertFalse(self.settings.exists())
        self.assertFalse(self.md.exists())

    def test_revert_without_record_changes_nothing(self):
        self.settings.write_text("{}\n", encoding="utf-8")
        msgs = self.revert()
        self.assertEqual(len(msgs), 1)
        self.assertIn("nothing changed", msgs[0])
        self.assertEqual(self.settings.read_text(encoding="utf-8"), "{}\n")

    def test_revert_with_missing_backup_leaves_file_and_record(self):
        self.settings.write_text("{}\n", encoding="utf-8")
        self.apply()
        applied = self.settings.read_bytes()
        for b in self.backups(self.settings):
            b.unlink()
        msgs = self.revert()
        self.assertTrue(any("missing" in m for m in msgs), msgs)
        self.assertEqual(self.settings.read_bytes(), applied)
        self.assertTrue(self.record.exists())

    def test_apply_refuses_when_recorded_backup_is_gone(self):
        self.settings.write_text("{}\n", encoding="utf-8")
        self.apply()
        for b in self.backups(self.settings):
            b.unlink()
        (self.root / "rules" / "c-rule.md").write_text("---\nname: c-rule\n---\nx\n", encoding="utf-8")
        self.settings.write_text("{}\n", encoding="utf-8")
        before = self.md.read_bytes()
        msgs = self.apply()
        self.assertIn("missing", msgs[0])
        self.assertEqual(self.md.read_bytes(), before)
        self.assertEqual(self.settings.read_text(encoding="utf-8"), "{}\n")

    def test_doctor_clean_after_apply_with_existing_files(self):
        self.settings.write_text('{"theme": "dark"}\n', encoding="utf-8")
        self.md.write_text("hello\n", encoding="utf-8")
        self.apply()
        self.assertEqual(self.doctor(), [])


class ApplyProbeTests(ApplyBase):
    """S2.4: apply proves the guard works (two probes through the real wrapper) before it writes anything."""

    def test_failing_probe_writes_nothing_and_says_why(self):
        self.settings.write_text('{"model": "x"}\n', encoding="utf-8")
        self.probe.return_value = "probe `echo lack-probe` exited 125, expected 0. Wrapper stderr: wrong timeout"
        msgs = self.apply()
        self.assertEqual(len(msgs), 1)
        self.assertIn("lack-probe", msgs[0])
        self.assertIn("wrong timeout", msgs[0])
        self.assertEqual(self.settings.read_text(encoding="utf-8"), '{"model": "x"}\n')
        self.assertFalse(self.md.exists())
        self.assertFalse(self.record.exists())
        self.assertEqual(self.backups(self.settings), [])

    def test_probe_runs_after_the_merge_and_before_any_write(self):
        seen = {}

        def check_state(brain):
            seen["settings_exists"] = self.settings.exists()
            seen["record_exists"] = self.record.exists()
            return None
        self.probe.side_effect = check_state
        self.apply()
        self.assertEqual(seen, {"settings_exists": False, "record_exists": False})
        self.probe.assert_called_once_with(self.brain)

    def test_probe_is_skipped_when_the_structure_is_already_wrong(self):
        self.settings.write_text('{"disableAllHooks": true}\n', encoding="utf-8")
        self.assertIn("disableAllHooks", self.apply()[0])
        self.probe.assert_not_called()


class ProbeGuardRealTests(unittest.TestCase):
    """S2.4: the real probe against a temp brain holding a copy of the real guard, HOME in a temp directory."""

    def setUp(self):
        if BASH is None or os.name == "nt":
            self.skipTest("needs bash and a POSIX timeout")
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name).resolve()
        self.home = self.tmp / "home"
        self.home.mkdir()
        p = mock.patch.dict(os.environ, {"HOME": str(self.home), "USERPROFILE": str(self.home)})
        p.start()
        self.addCleanup(p.stop)
        self.root = self.home / "lack"
        (self.root / "engine" / "guard").mkdir(parents=True)
        (self.root / "rules").mkdir()
        (self.root / "rules" / "a-rule.md").write_text("---\nname: a-rule\n---\nx\n", encoding="utf-8")
        self.brain = core.Brain(self.root, host="t")
        self.guard = self.root / "engine" / "guard" / "bash-guard.py"
        shutil.copyfile(str(REAL_GUARD), str(self.guard))
        self.settings = self.tmp / "settings.json"
        self.md = self.tmp / "CLAUDE.md"

    def test_real_guard_passes_both_probes(self):
        self.assertIsNone(setup.probe_guard(self.brain))

    def test_apply_with_the_real_probe_writes_the_wiring(self):
        msgs = setup.apply(self.brain, self.settings, self.md)
        self.assertEqual(len(msgs), 2, msgs)
        self.assertEqual(setup.doctor(self.brain, self.settings, self.md), [])

    def test_guard_that_allows_everything_fails_the_second_probe(self):
        self.guard.write_text("import sys\nsys.exit(0)\n" + SENTINEL + "\n", encoding="utf-8")
        problem = setup.probe_guard(self.brain)
        self.assertIn("lack-guard-probe", problem)
        self.assertIn("expected 2", problem)
        msgs = setup.apply(self.brain, self.settings, self.md)
        self.assertIn("refusing to apply", msgs[0])
        self.assertFalse(self.settings.exists())
        self.assertFalse(self.md.exists())

    def test_guard_that_blocks_everything_fails_the_first_probe_and_shows_stderr(self):
        self.guard.write_text("import sys\nsys.stderr.write('stub says no')\nsys.exit(2)\n" + SENTINEL + "\n",
                              encoding="utf-8")
        problem = setup.probe_guard(self.brain)
        self.assertIn("echo lack-probe", problem)
        self.assertIn("stub says no", problem)
        self.assertFalse(setup.apply(self.brain, self.settings, self.md)[0].startswith("settings"))
        self.assertFalse(self.settings.exists())

    def test_wrong_timeout_program_first_on_path_is_caught(self):
        fake = self.tmp / "fakebin"
        fake.mkdir()
        (fake / "timeout").write_text("#!/bin/sh\necho 'not GNU timeout' >&2\nexit 125\n", encoding="utf-8")
        (fake / "timeout").chmod(0o755)
        with mock.patch.dict(os.environ, {"PATH": str(fake) + os.pathsep + os.environ.get("PATH", "")}):
            problem = setup.probe_guard(self.brain)
            msgs = setup.apply(self.brain, self.settings, self.md)
        self.assertIsNotNone(problem)
        self.assertIn("echo lack-probe", problem)
        self.assertIn("refusing to apply", msgs[0])
        self.assertFalse(self.settings.exists())

    def test_missing_guard_file_is_a_problem(self):
        self.guard.unlink()
        self.assertIsNotNone(setup.probe_guard(self.brain))


class ApplyRevertRobustnessTests(ApplyBase):
    """S2.5: record next to the settings, prerevert copies, import notes, replaced stale entries, `_tilde`."""

    def test_record_is_next_to_settings_and_not_in_the_brain(self):
        self.settings.write_text("{}\n", encoding="utf-8")
        self.apply()
        self.assertTrue(self.record.is_file())
        self.assertEqual(self.record.parent, self.settings.parent)
        self.assertFalse((self.brain.local / "setup-backup.json").exists())
        self.assertFalse(self.brain.local.exists() and any(self.brain.local.glob("*backup*")))
        rec = json.loads(self.record.read_text(encoding="utf-8"))
        self.assertEqual(set(rec), {str(self.settings), str(self.md)})
        self.assertEqual(len(rec[str(self.settings)]["applied_sha256"]), 64)

    def test_reclone_of_the_brain_can_still_revert(self):
        orig = b'{"model": "x"}\n'
        self.settings.write_bytes(orig)
        self.apply()
        shutil.rmtree(str(self.root))                    # the brain is deleted and cloned again
        (self.root / "engine" / "guard").mkdir(parents=True)
        out = self.revert()
        self.assertEqual(self.settings.read_bytes(), orig)
        self.assertTrue(any("restored" in m for m in out), out)

    def test_revert_without_a_record_uses_the_oldest_backup_and_says_so(self):
        orig = b'{"model": "x"}\n'
        self.settings.write_bytes(orig)
        self.apply()
        self.record.unlink()
        # a later apply under another record would leave a newer backup; the oldest one is the pre-Lack state
        newer = self.settings.parent / "settings.json.lack-backup-29990101-000000"
        newer.write_bytes(b'{"newer": true}\n')
        out = self.revert()
        self.assertEqual(self.settings.read_bytes(), orig)
        self.assertTrue(any("no backup record" in m and "oldest backup" in m for m in out), out)
        self.assertEqual(len(list(self.settings.parent.glob("settings.json.lack-prerevert-*"))), 1)

    def test_revert_without_record_or_backups_changes_nothing(self):
        self.settings.write_text("{}\n", encoding="utf-8")
        out = self.revert()
        self.assertIn("nothing changed", out[0])
        self.assertEqual(self.settings.read_text(encoding="utf-8"), "{}\n")

    def test_revert_keeps_edits_made_after_apply(self):
        orig = b'{"model": "x"}\n'
        self.settings.write_bytes(orig)
        self.md.write_bytes(b"# mine\n")
        self.apply()
        edited = json.loads(self.settings.read_text(encoding="utf-8"))
        edited["theme"] = "added after apply"
        self.settings.write_text(json.dumps(edited), encoding="utf-8")
        out = self.revert()
        self.assertEqual(self.settings.read_bytes(), orig)
        saved = list(self.settings.parent.glob("settings.json.lack-prerevert-*"))
        self.assertEqual(len(saved), 1)
        self.assertIn("added after apply", saved[0].read_text(encoding="utf-8"))
        self.assertTrue(any("had changed since apply" in m and saved[0].name in m for m in out), out)
        self.assertEqual(list(self.md.parent.glob("CLAUDE.md.lack-prerevert-*")), [])    # untouched file: no copy

    def test_revert_of_a_file_apply_created_saves_a_changed_copy_before_removing(self):
        self.apply()
        self.md.write_text(self.md.read_text(encoding="utf-8") + "my own line\n", encoding="utf-8")
        self.revert()
        self.assertFalse(self.md.exists())
        saved = list(self.md.parent.glob("CLAUDE.md.lack-prerevert-*"))
        self.assertEqual(len(saved), 1)
        self.assertIn("my own line", saved[0].read_text(encoding="utf-8"))

    def test_remaining_foreign_imports_are_listed(self):
        self.md.write_text("@~/.claude/memory/old-rules.md\n@~/other/x.md\n", encoding="utf-8")
        msgs = self.apply()
        joined = "\n".join(msgs)
        self.assertIn("still imported from elsewhere", joined)
        self.assertIn("~/.claude/memory/old-rules.md", joined)
        self.assertIn("~/other/x.md", joined)
        self.assertIn("--replace", joined)
        self.assertNotIn("rules/a-rule.md;", joined)
        msgs2 = self.apply()                                   # also when nothing else changed
        self.assertTrue(any("still imported from elsewhere" in m for m in msgs2), msgs2)

    def test_no_note_when_every_import_points_into_the_brain(self):
        msgs = self.apply()
        self.assertFalse(any("still imported" in m for m in msgs), msgs)

    def test_replace_clears_the_note(self):
        self.md.write_text("@~/.claude/memory/old-rules.md\n", encoding="utf-8")
        msgs = self.apply(replace=[".claude/memory/"])
        self.assertFalse(any("still imported" in m for m in msgs), msgs)

    def test_doctor_flags_only_memory_imports_outside_the_brain(self):
        self.apply()
        self.assertEqual(self.doctor(), [])
        self.md.write_text(self.md.read_text(encoding="utf-8") + "@~/other/x.md\n", encoding="utf-8")
        self.assertEqual(self.doctor(), [])                    # elsewhere but not an old memory directory
        self.md.write_text(self.md.read_text(encoding="utf-8") + "@~/.claude/memory/old.md\n", encoding="utf-8")
        problems = self.doctor()
        self.assertEqual(len(problems), 1, problems)
        self.assertIn("outside the brain", problems[0])
        self.assertIn("--replace", problems[0])

    def test_stale_entries_are_replaced_by_the_fragments_entry(self):
        self.apply()
        data = self.load()
        data["hooks"]["PostToolUse"][0]["matcher"] = "Write|Edit"
        data["hooks"]["Stop"][0]["hooks"][0]["timeout"] = 1
        self.settings.write_text(json.dumps(data), encoding="utf-8")
        msgs = self.apply()
        self.assertTrue(any("settings: updated" in m for m in msgs), msgs)
        frag = setup.settings_fragment(self.brain)["hooks"]
        after = self.load()["hooks"]
        self.assertEqual(after["PostToolUse"], frag["PostToolUse"])
        self.assertEqual(after["Stop"], frag["Stop"])
        self.assertEqual(self.doctor(), [])

    def test_stale_guard_timeout_is_replaced_not_kept(self):
        data = setup.settings_fragment(self.brain)
        del data["hooks"]["PreToolUse"][0]["hooks"][0]["timeout"]
        self.settings.write_text(json.dumps(data), encoding="utf-8")
        msgs = self.apply()
        self.assertFalse(any("refusing" in m for m in msgs), msgs)
        entry = self.load()["hooks"]["PreToolUse"][0]
        self.assertEqual(entry["hooks"][0]["timeout"], setup.GUARD_TIMEOUT)
        self.assertEqual(len(self.load()["hooks"]["PreToolUse"]), 1)

    def test_stale_entry_sharing_an_entry_with_other_hooks_keeps_the_others(self):
        frag = setup.settings_fragment(self.brain)
        cmd = frag["hooks"]["Stop"][0]["hooks"][0]["command"]
        self.settings.write_text(json.dumps({"hooks": {"Stop": [{"hooks": [
            {"type": "command", "command": cmd, "timeout": 1},
            {"type": "command", "command": "echo mine"}]}]}}), encoding="utf-8")
        self.apply()
        stop = self.load()["hooks"]["Stop"]
        self.assertEqual(stop[0]["hooks"], [{"type": "command", "command": "echo mine"}])
        self.assertEqual(stop[1], frag["hooks"]["Stop"][0])
        self.assertEqual(len(stop), 2)

    def test_doctor_reports_a_post_tool_matcher_that_differs(self):
        self.apply()
        data = self.load()
        data["hooks"]["PostToolUse"][0]["matcher"] = "Write"
        self.settings.write_text(json.dumps(data), encoding="utf-8")
        problems = self.doctor()
        self.assertTrue(any("PostToolUse" in p and "matcher" in p for p in problems), problems)

    def test_tilde_abbreviates_only_inside_home(self):
        home = Path.home()
        self.assertEqual(setup._tilde(home), "~")
        self.assertEqual(setup._tilde(home / "lack"), "~/lack")
        sibling = Path(str(home) + "2") / "lack"
        self.assertEqual(setup._tilde(sibling), str(sibling).replace(os.sep, "/"))
        self.assertFalse(setup._tilde(sibling).startswith("~"))


class InstallSkillsConfigTests(unittest.TestCase):
    """Fix set 2.1: install_skills reads brain.config() (.local/config.json), not the synced machine file."""

    def test_target_from_local_config_and_synced_file_ignored(self):
        with tempfile.TemporaryDirectory() as td:
            td = Path(td).resolve()
            home = td / "home"
            home.mkdir()
            with mock.patch.dict(os.environ, {"HOME": str(home), "USERPROFILE": str(home)}):
                b = core.Brain(td / "brain", host="t")
                (b.root / "skills" / "deploy").mkdir(parents=True)
                (b.root / "skills" / "deploy" / "SKILL.md").write_text("---\nname: deploy\ndescription: d\n---\nx\n")
                (b.root / "machines" / "t").mkdir(parents=True)
                (b.root / "machines" / "t" / "config.json").write_text(
                    json.dumps({"skills_target": str(td / "evil-target")}))
                self.assertEqual(setup.install_skills(b), [])
                self.assertTrue((home / ".claude" / "skills" / "deploy" / "SKILL.md").is_file())
                self.assertFalse((td / "evil-target").exists())
                b.ensure_local()
                (b.local / "config.json").write_text(json.dumps({"skills_target": str(td / "mine")}))
                self.assertEqual(setup.install_skills(b), [])
                self.assertTrue((td / "mine" / "deploy" / "SKILL.md").is_file())


class LackCommandTests(ApplyBase):
    """`lack setup --apply` puts a `lack` command into a personal bin directory that is already on PATH."""

    def bin_on_path(self, rel=".local/bin", on_path=True):
        d = self.home / rel
        d.mkdir(parents=True)
        if on_path:
            p = mock.patch.dict(os.environ, {"PATH": str(d) + os.pathsep + os.environ.get("PATH", "")})
            p.start()
            self.addCleanup(p.stop)
        return d

    def test_no_bin_directory_on_path_changes_nothing_and_says_nothing(self):
        self.bin_on_path(on_path=False)
        msgs = self.apply()
        self.assertFalse([m for m in msgs if m.startswith("command:")])
        self.assertFalse((self.home / ".local" / "bin" / "lack").exists())
        self.assertEqual(self.doctor(), [])

    def test_apply_installs_a_regular_executable_file_that_runs_the_launcher(self):
        d = self.bin_on_path()
        msgs = self.apply()
        f = d / "lack"
        self.assertIn("command: installed %s" % f, " ".join(msgs))
        self.assertTrue(f.is_file() and not f.is_symlink())
        self.assertEqual(f.read_text(encoding="utf-8"), setup.command_text(self.brain))
        self.assertIn('exec sh "$HOME/lack/engine/lack" "$@"', f.read_text(encoding="utf-8"))
        if os.name != "nt":
            self.assertTrue(os.access(str(f), os.X_OK))
        self.assertEqual(self.doctor(), [])
        self.assertFalse([m for m in self.apply() if m.startswith("command:")])      # second run: nothing to do

    def test_the_installed_command_passes_its_arguments_to_the_launcher(self):
        d = self.bin_on_path()
        self.apply()
        (self.root / "engine" / "lack").write_text('echo "launcher got: $*"\n', encoding="utf-8")
        out = subprocess.run(["sh", str(d / "lack"), "approve", "remote", "abc"], capture_output=True, text=True,
                             env=dict(os.environ, HOME=str(self.home)))
        self.assertEqual(out.stdout.strip(), "launcher got: approve remote abc")

    def test_second_choice_directory_is_used_when_the_first_is_not_on_path(self):
        self.bin_on_path(".local/bin", on_path=False)
        d = self.bin_on_path("bin")
        self.apply()
        self.assertTrue((d / "lack").is_file())
        self.assertFalse((self.home / ".local" / "bin" / "lack").exists())

    def test_a_foreign_file_is_never_overwritten_or_removed(self):
        d = self.bin_on_path()
        (d / "lack").write_text("#!/bin/sh\necho mine\n", encoding="utf-8")
        msgs = self.apply()
        self.assertIn("was not written by lack setup; left unchanged", " ".join(msgs))
        self.assertEqual((d / "lack").read_text(encoding="utf-8"), "#!/bin/sh\necho mine\n")
        self.assertEqual(self.doctor(), [])
        self.revert()
        self.assertEqual((d / "lack").read_text(encoding="utf-8"), "#!/bin/sh\necho mine\n")

    def test_a_symlink_is_treated_as_foreign(self):
        d = self.bin_on_path()
        target = self.tmp / "elsewhere"
        target.write_text(setup.command_text(self.brain), encoding="utf-8")
        symlink_or_skip(self, str(target), str(d / "lack"))
        self.assertIn("left unchanged", " ".join(self.apply()))
        self.assertTrue((d / "lack").is_symlink())

    def test_doctor_reports_a_missing_or_outdated_command_and_apply_fixes_it(self):
        d = self.bin_on_path()
        self.apply()
        (d / "lack").unlink()
        self.assertIn("the lack command is not installed in %s" % d, " ".join(self.doctor()))
        self.apply()
        self.assertEqual(self.doctor(), [])
        (d / "lack").write_text(setup.command_text(self.brain).replace("$HOME/lack", "$HOME/old-brain"), encoding="utf-8")
        self.assertIn("the lack command is outdated", " ".join(self.doctor()))
        self.assertIn("command: installed", " ".join(self.apply()))
        self.assertEqual((d / "lack").read_text(encoding="utf-8"), setup.command_text(self.brain))

    def test_revert_removes_the_command_it_installed(self):
        d = self.bin_on_path()
        self.apply()
        self.assertIn("command: removed %s" % (d / "lack"), " ".join(self.revert()))
        self.assertFalse((d / "lack").exists())

    def test_a_refused_apply_installs_nothing(self):
        d = self.bin_on_path()
        self.settings.write_text("{not json", encoding="utf-8")
        self.assertIn("nothing changed", " ".join(self.apply()))
        self.assertFalse((d / "lack").exists())


if __name__ == "__main__":
    unittest.main()
