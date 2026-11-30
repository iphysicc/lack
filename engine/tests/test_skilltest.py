import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from lacklib import core, skilltest

FAKE = r'''#!%(py)s
import json, os, subprocess, sys
here = os.path.dirname(os.path.abspath(__file__))
args = sys.argv[1:]
prompt = args[args.index("-p") + 1]
if prompt.startswith("--"):          # the engine passes the prompt on stdin when it launches a .cmd shim
    prompt = sys.stdin.read()
settings = args[args.index("--settings") + 1]
import re
fake_projects = os.environ.get("FAKE_PROJECTS")
if fake_projects:           # the harness records every session under projects/<mangled cwd>
    d = os.path.join(fake_projects, re.sub(r"[^A-Za-z0-9]", "-", os.getcwd()))
    os.makedirs(d, exist_ok=True)
    with open(os.path.join(d, "session.jsonl"), "w") as f:
        f.write("{}")
with open(os.path.join(here, "calls.jsonl"), "a") as f:
    f.write(json.dumps({"args": args, "cwd": os.getcwd(),
                        "settings": json.load(open(settings)),
                        "auto_memory_env": os.environ.get("CLAUDE_CODE_DISABLE_AUTO_MEMORY"),
                        "env": sorted(k for k in os.environ if k.startswith("CLAUDE")),
                        "skills": sorted(os.listdir(os.path.join(os.getcwd(), ".claude", "skills")))}) + "\n")
if "SLEEP" in prompt:
    import time; time.sleep(30)
if "FAIL" in prompt:
    sys.stderr.write("boom"); sys.exit(3)
hit = None
if "HIT:" in prompt:
    hit = prompt.split("HIT:")[1].split()[0]
if "ALTERNATE" in prompt:
    p = os.path.join(here, "counter")
    n = int(open(p).read()) if os.path.exists(p) else 0
    open(p, "w").write(str(n + 1))
    hit = "lack" if n %% 2 == 0 else None
if hit:
    cmd = json.load(open(settings))["hooks"]["PreToolUse"][0]["hooks"][0]["command"]
    payload = json.dumps({"tool_name": "Skill", "tool_input": {"skill": hit}})
    sh = None
    if os.name == "nt":              # the hook command is a POSIX shell line: run it the way Claude Code does
        import shutil
        sh = shutil.which("bash")
    if sh:
        subprocess.run([sh, "-c", cmd], input=payload.encode())
    else:
        subprocess.run(cmd, shell=True, input=payload.encode())
print("done")
'''


class SkillTestCase(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        td = Path(self._td.name)
        self.brain = core.Brain(td / "brain", host="vps")
        for name in ("lack", "deploy"):
            d = self.brain.root / "skills" / name
            d.mkdir(parents=True)
            (d / "SKILL.md").write_text("---\nname: %s\ndescription: d\n---\nbody\n" % name, encoding="utf-8")
        self.set_triggers(["HIT:lack one", "HIT:lack two"], ["plain question"])
        self.projects = td / "projects"
        self.projects.mkdir()
        self.bin = td / "fakebin"
        self.bin.mkdir()
        self.fake = self.bin / "claude"
        if os.name == "nt":
            # No shebangs on Windows: a Python script behind a claude.cmd shim, found the way the engine finds the
            # real CLI (shutil.which with PATHEXT, then launched as a batch file).
            (self.bin / "claude.py").write_text(FAKE % {"py": sys.executable}, encoding="utf-8")
            (self.bin / "claude.cmd").write_bytes(
                ('@echo off\r\n"%s" "%%~dp0claude.py" %%*\r\n' % sys.executable).encode("utf-8"))
        else:
            self.fake.write_text(FAKE % {"py": sys.executable}, encoding="utf-8")
            self.fake.chmod(0o755)

    def set_triggers(self, should, should_not):
        (self.brain.root / "skills" / "lack" / "triggers.json").write_text(
            json.dumps({"should": should, "should_not": should_not}), encoding="utf-8")

    def calls(self):
        p = self.bin / "calls.jsonl"
        return [json.loads(x) for x in p.read_text().splitlines()] if p.exists() else []

    def run_skill(self, **kw):
        kw.setdefault("claude_bin", str(self.fake))
        kw.setdefault("projects_dir", self.projects)       # never the real ~/.claude/projects
        return skilltest.run(self.brain, "lack", **kw)


class TestRun(SkillTestCase):
    def test_should_and_should_not_outcomes(self):
        res = self.run_skill()
        self.assertEqual([(r.expected, r.hits, r.ok) for r in res],
                         [(True, 1, True), (True, 1, True), (False, 0, True)])

    def test_missed_trigger_and_false_trigger_fail(self):
        self.set_triggers(["no marker here"], ["HIT:lack sneaky"])
        res = self.run_skill()
        self.assertEqual([r.ok for r in res], [False, False])

    def test_other_skill_and_plugin_prefix(self):
        self.set_triggers(["HIT:deploy x", "HIT:plugin:lack"], [])
        res = self.run_skill()
        self.assertEqual([r.hits for r in res], [0, 1])

    def test_mixed_hits_over_runs(self):
        self.set_triggers(["ALTERNATE"], ["ALTERNATE"])
        res = self.run_skill(runs=4)
        self.assertEqual([(r.hits, r.runs) for r in res], [(2, 4), (2, 4)])
        self.assertFalse(res[0].ok)   # expected needs every run
        self.assertFalse(res[1].ok)   # not expected needs zero hits

    def test_timeout_counts_as_not_invoked_and_is_flagged(self):
        self.set_triggers(["SLEEP HIT:lack"], [])
        res = self.run_skill(timeout=1)
        self.assertEqual(res[0].hits, 0)
        self.assertFalse(res[0].ok)
        self.assertIn("timeout", res[0].problems[0])
        self.assertIn("Run problems", skilltest.report(res, "lack"))

    def test_nonzero_exit_is_flagged(self):
        self.set_triggers(["FAIL HIT:lack"], [])
        res = self.run_skill()
        self.assertEqual(res[0].hits, 0)
        self.assertIn("exit code 3", res[0].problems[0])

    def test_missing_binary_is_flagged_not_raised(self):
        res = self.run_skill(claude_bin=str(self.bin / "nope"))
        self.assertTrue(all(r.problems and r.hits == 0 for r in res))

    def test_environment_cleaned_and_flags(self):
        os.environ["CLAUDE_CODE_SSE_PORT"] = "1"
        os.environ["CLAUDECODE"] = "1"
        self.addCleanup(os.environ.pop, "CLAUDE_CODE_SSE_PORT", None)
        self.addCleanup(os.environ.pop, "CLAUDECODE", None)
        self.run_skill(model="haiku", limit=1)
        c = self.calls()[0]
        inherited = [k for k in c["env"] if (k.startswith("CLAUDE_CODE_") or k.startswith("CLAUDECODE"))
                     and k != "CLAUDE_CODE_DISABLE_AUTO_MEMORY"]
        self.assertEqual(inherited, [])
        a = c["args"]
        self.assertEqual(a[a.index("--model") + 1], "haiku")
        self.assertEqual(a[a.index("--setting-sources") + 1], "project,local")
        self.assertEqual(a[a.index("--allowedTools") + 1], "Skill")
        self.assertEqual(a[a.index("--permission-mode") + 1], "dontAsk")
        self.assertEqual(a[a.index("--output-format") + 1], "text")

    def test_all_skills_copied_and_cleanup(self):
        self.run_skill(limit=1)
        c = self.calls()[0]
        self.assertEqual(c["skills"], ["deploy", "lack"])
        self.assertFalse(os.path.exists(c["cwd"]))   # temp project removed afterwards

    def test_limit_takes_first_of_each_list(self):
        res = self.run_skill(limit=1)
        self.assertEqual([r.prompt for r in res], ["HIT:lack one", "plain question"])
        self.assertEqual(len(self.calls()), 2)

    def test_sequential_and_runs_count(self):
        self.run_skill(runs=2)
        self.assertEqual(len(self.calls()), 6)

    def test_bad_triggers_raise_valueerror(self):
        (self.brain.root / "skills" / "lack" / "triggers.json").write_text("{", encoding="utf-8")
        with self.assertRaises(ValueError):
            self.run_skill()
        with self.assertRaises(ValueError):
            skilltest.run(self.brain, "../x", claude_bin=str(self.fake))
        with self.assertRaises(ValueError):
            skilltest.run(self.brain, "deploy", claude_bin=str(self.fake))


class TestStaysInsideItsTempDirectory(SkillTestCase):
    """S2.6: the child session must not write memory or anything else outside the temp project."""

    def test_auto_memory_is_off_in_settings_and_environment(self):
        os.environ["CLAUDE_CODE_DISABLE_AUTO_MEMORY"] = "0"          # an inherited value must not win
        self.addCleanup(os.environ.pop, "CLAUDE_CODE_DISABLE_AUTO_MEMORY", None)
        self.run_skill(limit=1)
        c = self.calls()[0]
        self.assertIs(c["settings"]["autoMemoryEnabled"], False)
        self.assertEqual(c["auto_memory_env"], "1")
        self.assertIn("PreToolUse", c["settings"]["hooks"])          # the detection hook is still there

    def test_only_the_skill_tool_exists(self):
        self.run_skill(limit=1)
        a = self.calls()[0]["args"]
        self.assertEqual(a[a.index("--tools") + 1], "Skill")
        self.assertEqual(a[a.index("--allowedTools") + 1], "Skill")

    def test_harness_project_directory_of_the_temp_project_is_deleted(self):
        keep = [self.projects / "-home-x-web", self.projects / "-home-x-lack-skilltest-other-project"]
        for d in keep:
            d.mkdir()
        with mock.patch.dict(os.environ, {"FAKE_PROJECTS": str(self.projects)}):
            self.run_skill(limit=1)
        made = [d for d in self.projects.iterdir() if d not in keep]
        self.assertEqual(made, [], "the directory the session created for the temp project is removed")
        self.assertTrue(all(d.is_dir() for d in keep))

    def test_only_directories_with_the_mangled_prefix_and_the_marker_are_removed(self):
        tmp = Path(tempfile.mkdtemp(prefix="lack-skilltest-"))
        self.addCleanup(shutil.rmtree, str(tmp), True)
        mangled = skilltest._mangle(str(tmp))
        self.assertIn("lack-skilltest", mangled)
        mine = [self.projects / (mangled + "-project"), self.projects / mangled]
        other = [self.projects / "-home-x-web", self.projects / ("-" + mangled), self.projects / "plain-lack-skilltest"]
        for d in mine + other:
            d.mkdir()
            (d / "f.jsonl").write_text("{}", encoding="utf-8")
        skilltest._remove_harness_project_dirs(tmp, self.projects)
        self.assertEqual([d.exists() for d in mine], [False, False])
        self.assertEqual([d.exists() for d in other], [True, True, True])

    def test_cleanup_ignores_a_missing_projects_directory_and_symlinks(self):
        skilltest._remove_harness_project_dirs(Path(tempfile.gettempdir()) / "lack-skilltest-x", self.projects / "nope")
        tmp = Path(tempfile.gettempdir()) / "lack-skilltest-link"
        target = self.projects.parent / "precious"
        target.mkdir()
        link = self.projects / (skilltest._mangle(str(tmp)) + "-project")
        try:
            os.symlink(str(target), str(link), target_is_directory=True)
        except (OSError, NotImplementedError, AttributeError):
            self.skipTest("cannot symlink")
        skilltest._remove_harness_project_dirs(tmp, self.projects)
        self.assertTrue(target.is_dir())

    def test_skill_declaring_allowed_tools_is_refused_by_name_before_any_session(self):
        d = self.brain.root / "skills" / "deploy"
        (d / "SKILL.md").write_text("---\nname: deploy\ndescription: d\nallowed-tools: Bash, Write\n---\nbody\n",
                                    encoding="utf-8")
        with self.assertRaises(ValueError) as cm:
            self.run_skill()
        self.assertIn("deploy", str(cm.exception))
        self.assertIn("allowed-tools", str(cm.exception))
        self.assertEqual(self.calls(), [])

    def test_allowed_tools_list_form_and_underscore_are_refused_too(self):
        d = self.brain.root / "skills" / "deploy"
        for fm in ("allowed-tools:\n  - Bash\n", "allowed_tools: [Read]\n", "metadata:\n  allowed-tools: Bash\n"):
            (d / "SKILL.md").write_text("---\nname: deploy\ndescription: d\n%s---\nbody\n" % fm, encoding="utf-8")
            with self.assertRaises(ValueError, msg=fm):
                self.run_skill()

    def test_the_words_in_the_body_are_not_a_declaration(self):
        d = self.brain.root / "skills" / "deploy"
        (d / "SKILL.md").write_text("---\nname: deploy\ndescription: d\n---\nallowed-tools: Bash is explained here\n",
                                    encoding="utf-8")
        self.assertEqual(len(self.run_skill(limit=1)), 2)


class TestLaunchHelpers(unittest.TestCase):
    def test_cmd_unsafe_flags_metacharacters(self):
        for bad in ("a&b", "a|b", "a<b", "a>b", "a^b", "%PATH%", 'a"b', "a!b", "a\nb"):
            self.assertTrue(skilltest._cmd_unsafe(bad), bad)
        for good in ("sonnet", "project,local", "C:\\Users\\RUNNER~1\\settings.json", "/tmp/x y/settings.json"):
            self.assertFalse(skilltest._cmd_unsafe(good), good)

    def test_batch_shim_only_on_windows(self):
        self.assertEqual(skilltest._is_batch_shim("C:\\x\\claude.CMD"), os.name == "nt")
        self.assertFalse(skilltest._is_batch_shim("/usr/bin/claude"))
        self.assertFalse(skilltest._is_batch_shim("C:\\x\\claude.exe"))


class TestReport(unittest.TestCase):
    def test_format(self):
        res = [skilltest.TriggerResult("a", True, 1, 1), skilltest.TriggerResult("b\x1b[31m", False, 1, 1)]
        out = skilltest.report(res, "lack")
        self.assertIn("Skill trigger test: lack", out)
        self.assertIn("1/2 as expected", out.splitlines()[-1])
        self.assertIn("FAIL", out)
        self.assertNotIn("\x1b", out)

    def test_ok_property(self):
        self.assertTrue(skilltest.TriggerResult("p", True, 2, 2).ok)
        self.assertFalse(skilltest.TriggerResult("p", True, 1, 2).ok)
        self.assertTrue(skilltest.TriggerResult("p", False, 0, 3).ok)
        self.assertFalse(skilltest.TriggerResult("p", False, 1, 3).ok)

    def test_real_triggers_file_shape(self):
        p = Path(__file__).resolve().parents[2] / "skills" / "lack" / "triggers.json"
        data = json.loads(p.read_text(encoding="utf-8"))
        self.assertEqual(sorted(data), ["should", "should_not"])
        self.assertEqual((len(data["should"]), len(data["should_not"])), (6, 6))


if __name__ == "__main__":
    unittest.main()
