"""The Antigravity plugin: every hook script is driven as a subprocess with payloads shaped like the ones
Antigravity sends (toolCall.name / toolCall.args.CommandLine|Path|Cwd, conversationId,
continuationActive). A temp brain (copy of the engine, git-initialised) and a temp HOME keep it isolated."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ENGINE = Path(__file__).resolve().parent.parent
ADAPTER = ENGINE / "adapters" / "antigravity"
HOOKS = ADAPTER / "hooks"


def git(path, *args):
    subprocess.run(["git", "-C", str(path), *args], check=True, capture_output=True)


def note_text(name, desc="a test note"):
    return "---\nname: %s\ndescription: %s\nmetadata:\n  type: project\nverified: 2026-11-30\n---\nbody\n" % (name, desc)


class Base(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name).resolve()
        self.home = self.tmp / "home"
        (self.home / ".claude").mkdir(parents=True)
        (self.home / "imported.md").write_text("IMPORTED-RULE-TEXT\n", encoding="utf-8")
        (self.home / ".claude" / "CLAUDE.md").write_text("# Machine rules\n@~/imported.md\n", encoding="utf-8")
        self.tmpdir = self.tmp / "tmpdir"
        self.tmpdir.mkdir()
        self.root = self.tmp / "brain"
        self.root.mkdir()
        shutil.copytree(str(ENGINE), str(self.root / "engine"),
                        ignore=shutil.ignore_patterns("__pycache__", "tests", "adapters"))
        git(self.root, "init", "-q", "-b", "main")
        git(self.root, "config", "user.name", "t")
        git(self.root, "config", "user.email", "t@t")
        (self.root / ".gitignore").write_text(".local/\nMEMORY.md\n", encoding="utf-8")
        self.guard = self.root / "engine" / "guard" / "bash-guard.py"

    def env(self, **extra):
        e = {k: v for k, v in os.environ.items() if k not in ("LACK_HOME", "HOME", "USERPROFILE", "TMPDIR")}
        e.update({"HOME": str(self.home), "USERPROFILE": str(self.home), "LACK_HOME": str(self.root),
                  "TMPDIR": str(self.tmpdir), "TEMP": str(self.tmpdir), "TMP": str(self.tmpdir),
                  "LACK_HOST": "testhost"})
        e.update(extra)
        return e

    def run_hook(self, script, payload, raw=None, env=None, script_path=None):
        stdin = raw if raw is not None else json.dumps(payload)
        res = subprocess.run([sys.executable, str(script_path or (HOOKS / script))], input=stdin.encode("utf-8"),
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env or self.env(), timeout=60)
        self.assertEqual(res.returncode, 0, res.stderr.decode("utf-8", "replace"))
        return json.loads(res.stdout.decode("utf-8"))

    def write(self, rel, text):
        p = self.root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
        return p

    def injected(self, out):
        return out["injectSteps"][0]["systemMessage"]["systemMessage"]

    def alerts(self, conv):
        p = self.tmpdir / ("agy-lack-alerts-agy_%s.txt" % conv)
        return p.read_text(encoding="utf-8") if p.exists() else ""


class SessionStart(Base):
    def test_injects_claude_md_engine_context_and_index(self):
        self.write("notes/alpha.md", note_text("alpha", "alpha description line"))
        out = self.run_hook("session-start.py", {"conversationId": "c1"})
        text = self.injected(out)
        self.assertIn("IMPORTED-RULE-TEXT", text)
        self.assertIn("<!-- @~/imported.md -->", text)
        self.assertIn("Index was generated during startup", text)      # engine context
        self.assertIn("alpha description line", text)                  # MEMORY.md as on disk after the hook
        self.assertLess(text.index("IMPORTED-RULE-TEXT"), text.index("Index was generated"))
        self.assertLess(text.index("Index was generated"), text.index("alpha description line"))
        self.assertTrue((self.root / ".local" / "sessions").exists() or (self.root / "MEMORY.md").exists())

    def test_missing_import_warns(self):
        (self.home / ".claude" / "CLAUDE.md").write_text("@~/nope.md\n", encoding="utf-8")
        text = self.injected(self.run_hook("session-start.py", {"conversationId": "c1"}))
        self.assertIn("imported file not found: ~/nope.md", text)

    def test_engine_missing_never_breaks(self):
        out = self.run_hook("session-start.py", {"conversationId": "c1"}, env=self.env(LACK_HOME=str(self.tmp / "none")))
        self.assertIn("IMPORTED-RULE-TEXT", self.injected(out))
        (self.home / ".claude" / "CLAUDE.md").unlink()
        out = self.run_hook("session-start.py", {}, env=self.env(LACK_HOME=str(self.tmp / "none")))
        self.assertIn("produced no output", self.injected(out))

    def test_garbage_stdin(self):
        out = self.run_hook("session-start.py", None, raw="not json")
        self.assertIn("IMPORTED-RULE-TEXT", self.injected(out))


class SmallSyncBudget(Base):
    """S2.3: this harness stops its hooks after 25 s, so session-start and stop tell the engine to sync for 12 s."""

    def spy_launcher(self):
        spy = self.tmp / "payloads.jsonl"
        launcher = self.root / "engine" / "lack"
        launcher.write_text(
            '#!/usr/bin/env sh\ncat >> "%s"\necho >> "%s"\n'
            "echo '{\"context\": \"\", \"exit_code\": 0, \"stderr\": \"\"}'\n" % (spy.as_posix(), spy.as_posix()),
            encoding="utf-8", newline="\n")
        return spy

    def payloads(self, spy):
        return [json.loads(l) for l in spy.read_text(encoding="utf-8").splitlines() if l.strip()]

    def test_session_start_and_stop_pass_a_budget_of_12(self):
        if shutil.which("sh") is None:
            self.skipTest("no sh")
        spy = self.spy_launcher()
        self.run_hook("session-start.py", {"conversationId": "c1"})
        self.run_hook("stop.py", {"conversationId": "c1"})
        got = self.payloads(spy)
        self.assertEqual([p["name"] for p in got], ["session-start", "stop"])
        self.assertEqual([p["budget"] for p in got], [12, 12])
        self.assertEqual({p["agent"] for p in got}, {"antigravity"})

    def test_post_tool_does_not_need_one(self):
        if shutil.which("sh") is None:
            self.skipTest("no sh")
        spy = self.spy_launcher()
        p = self.write("notes/beta.md", note_text("beta"))
        self.run_hook("post-tool-use.py", {"conversationId": "c1", "toolCall": {"name": "write_file", "args": {"Path": str(p)}}})
        self.assertTrue(all("budget" not in x for x in self.payloads(spy)))


class PreToolUse(Base):
    def decide(self, cmd, **kw):
        payload = {"conversationId": "c1", "toolCall": {"name": "run_command", "args": {"CommandLine": cmd, "Cwd": str(self.tmp)}}}
        return self.run_hook("pre-tool-use.py", payload, **kw)

    def test_allowed(self):
        self.assertEqual(self.decide("ls -la"), {"decision": "allow"})

    def test_blocked(self):
        out = self.decide("lack-guard-probe")
        self.assertEqual(out["decision"], "deny")
        self.assertTrue(out["reason"])

    def test_ask_becomes_deny(self):
        # force_ask does not stop a command under `agy -p` with the Turbo preset, so an owner gate would run
        # unapproved; every ask is denied and the owner runs the command himself.
        for cmd in ("git push --force origin main", "lack approve remote abc1234", "lack update --apply abc1234"):
            out = self.decide(cmd)
            self.assertEqual(out["decision"], "deny", cmd)
            self.assertIn("ask the owner to run it himself", out["reason"])
            self.assertNotIn("force_ask", json.dumps(out))

    def test_npm_publish_is_deny(self):
        out = self.decide("npm publish")
        self.assertEqual(out["decision"], "deny")
        self.assertIn("npm registry:", out["reason"])

    def test_missing_command_key_denies(self):
        out = self.run_hook("pre-tool-use.py", {"toolCall": {"name": "run_command", "args": {}}})
        self.assertEqual(out["decision"], "deny")
        self.assertIn("CommandLine", out["reason"])
        self.assertEqual(self.run_hook("pre-tool-use.py", {})["decision"], "deny")
        self.assertEqual(self.run_hook("pre-tool-use.py", {"toolCall": {"args": {"CommandLine": None}}})["decision"], "deny")
        self.assertEqual(self.run_hook("pre-tool-use.py", {"toolCall": {"args": {"CommandLine": 5}}})["decision"], "deny")

    def test_blank_command_denies(self):
        self.assertEqual(self.decide("   ")["decision"], "deny")

    def test_bad_input_denies(self):
        self.assertEqual(self.run_hook("pre-tool-use.py", None, raw="not json")["decision"], "deny")
        self.assertEqual(self.run_hook("pre-tool-use.py", None, raw="")["decision"], "deny")
        self.assertEqual(self.run_hook("pre-tool-use.py", None, raw="[1]")["decision"], "deny")

    def test_truncated_guard_denies(self):
        lines = self.guard.read_text(encoding="utf-8").splitlines()
        self.guard.write_text("\n".join(lines[:-1]) + "\n", encoding="utf-8")       # sentinel cut off
        out = self.decide("ls")
        self.assertEqual(out["decision"], "deny")
        self.assertIn("missing or incomplete", out["reason"])
        self.guard.write_text("\n".join(lines[:200]) + "\n", encoding="utf-8")      # cut mid-file
        self.assertEqual(self.decide("ls")["decision"], "deny")

    def test_trailing_blank_line_after_sentinel_denies(self):
        self.guard.write_text(self.guard.read_text(encoding="utf-8") + "\n", encoding="utf-8")
        self.assertEqual(self.decide("ls")["decision"], "deny")

    def test_missing_guard_denies_but_recovery_clone_passes(self):
        self.guard.unlink()
        plugin = self.tmp / "plugin"
        shutil.copytree(str(HOOKS), str(plugin / "hooks"))
        hook = plugin / "hooks" / "pre-tool-use.py"

        def decide(cmd):
            payload = {"conversationId": "c1", "toolCall": {"name": "run_command", "args": {"CommandLine": cmd}}}
            return self.run_hook("pre-tool-use.py", payload, script_path=hook)

        clone = "git clone https://github.com/example/my-brain ~/lack"
        self.assertEqual(decide("ls")["decision"], "deny")
        self.assertEqual(decide(clone)["decision"], "deny")              # no recovery-url: nothing passes
        (plugin / "recovery-url").write_text("https://github.com/example/my-brain.git\n", encoding="utf-8")
        self.assertEqual(decide(clone), {"decision": "allow"})
        self.assertEqual(decide("git clone https://github.com/example/my-brain.git $HOME/lack"), {"decision": "allow"})
        self.assertEqual(decide(clone + "; rm -rf ~")["decision"], "deny")
        self.assertEqual(decide("git clone https://github.com/someone/other ~/lack")["decision"], "deny")
        self.assertEqual(decide("git clone https://github.com/example/my-brainX ~/lack")["decision"], "deny")
        (plugin / "recovery-url").write_text("https://evil.example/x/y\n", encoding="utf-8")
        self.assertEqual(decide(clone)["decision"], "deny")

    def stub(self, body):
        self.guard.write_text("import sys\n%s\n# bash-guard: end of file\n" % body, encoding="utf-8")

    def test_guard_crash_and_odd_output_deny(self):
        self.stub("sys.stderr.write('boom'); sys.exit(1)")
        out = self.decide("ls")
        self.assertEqual(out["decision"], "deny")
        self.assertIn("boom", out["reason"])
        self.stub("print('not json')")
        self.assertEqual(self.decide("ls")["decision"], "deny")
        self.stub("print('[1]')")
        self.assertEqual(self.decide("ls")["decision"], "deny")
        self.stub("print('{\"hookSpecificOutput\": {\"permissionDecision\": \"allow\"}}')")
        self.assertEqual(self.decide("ls")["decision"], "deny")
        self.stub("print('{}')")
        self.assertEqual(self.decide("ls")["decision"], "deny")

    def test_guard_timeout_denies(self):
        self.stub("import time; time.sleep(30)")
        out = self.decide("ls")
        self.assertEqual(out["decision"], "deny")
        self.assertIn("timed out", out["reason"])

    def test_clean_stub_allows(self):
        self.stub("sys.exit(0)")
        self.assertEqual(self.decide("anything"), {"decision": "allow"})

    def test_cwd_falls_back_to_payload_cwd(self):
        self.stub("import json; d = json.load(sys.stdin); sys.exit(0 if d['cwd'] == '/somewhere' and d['tool_input']['command'] == 'x' else 2)")
        payload = {"cwd": "/somewhere", "toolCall": {"args": {"CommandLine": "x"}}}
        self.assertEqual(self.run_hook("pre-tool-use.py", payload), {"decision": "allow"})

    def test_brain_root_from_own_location_through_symlink(self):
        if not hasattr(os, "symlink"):
            self.skipTest("no symlinks")
        dest = self.root / "engine" / "adapters"
        dest.mkdir()
        shutil.copytree(str(ADAPTER), str(dest / "antigravity"), ignore=shutil.ignore_patterns("__pycache__"))
        link = self.tmp / "plugins-lack"
        try:
            os.symlink(str(dest / "antigravity"), str(link))
        except OSError:
            self.skipTest("cannot symlink")
        self.stub("sys.stderr.write('this brain'); sys.exit(2)")
        env = {k: v for k, v in self.env().items() if k != "LACK_HOME"}
        payload = {"toolCall": {"args": {"CommandLine": "ls"}}}
        out = self.run_hook(None, payload, env=env, script_path=link / "hooks" / "pre-tool-use.py")
        self.assertEqual(out["decision"], "deny")
        self.assertEqual(out["reason"], "this brain")


class PostToolAndPreInvocation(Base):
    def post(self, name, args, conv="c1"):
        return self.run_hook("post-tool-use.py", {"conversationId": conv, "toolCall": {"name": name, "args": args}})

    def test_write_inside_brain_queues_engine_context_and_preinvocation_flushes_once(self):
        p = self.write("notes/beta.md", note_text("beta"))
        self.assertEqual(self.post("write_file", {"Path": str(p)}), {})
        self.assertIn("Brain write: follow the save filter", self.alerts("c1"))
        out = self.run_hook("pre-invocation.py", {"conversationId": "c1"})
        self.assertIn("Brain write: follow the save filter", self.injected(out))
        self.assertEqual(self.run_hook("pre-invocation.py", {"conversationId": "c1"}), {})
        self.assertEqual(self.alerts("c1"), "")

    def test_edit_tool_and_findings(self):
        p = self.write("notes/bad.md", "no frontmatter\n")
        self.post("edit_file", {"Path": str(p)})
        self.assertIn("notes/bad.md", self.alerts("c1"))

    def test_other_conversation_is_separate(self):
        p = self.write("notes/beta.md", note_text("beta"))
        self.post("write_file", {"Path": str(p)}, conv="c1")
        self.assertEqual(self.run_hook("pre-invocation.py", {"conversationId": "c2"}), {})
        self.assertNotEqual(self.alerts("c1"), "")

    def test_bash_write_inside_brain_runs_whole_brain_check(self):
        self.write("notes/bad.md", "no frontmatter\n")
        self.post("run_command", {"CommandLine": "touch %s/notes/x.md" % self.root, "Cwd": str(self.root)})
        self.assertIn("notes/bad.md", self.alerts("c1"))

    def test_read_tool_is_logged(self):
        p = self.write("notes/gamma.md", note_text("gamma"))
        self.post("view_file", {"Path": str(p)})
        files = list((self.root / ".local").glob("usage*"))
        self.assertTrue(any("notes/gamma.md" in f.read_text(encoding="utf-8") for f in files if f.is_file()), files)

    def test_read_tool_constant_is_in_hooks_json(self):
        spec = json.loads((ADAPTER / "hooks.json").read_text(encoding="utf-8"))["lack"]
        matcher = spec["PostToolUse"][0]["matcher"].split("|")
        src = (HOOKS / "post-tool-use.py").read_text(encoding="utf-8")
        self.assertIn("read_file", matcher)
        self.assertIn("view_file", matcher)
        self.assertIn('READ_TOOLS = ("read_file", "view_file")', src)
        self.assertEqual(spec["PreToolUse"][0]["matcher"], "run_command")
        for ev in ("SessionStart", "PostToolUse", "PreInvocation", "Stop", "PreToolUse"):
            self.assertIn(ev, spec)
        json.loads((ADAPTER / "plugin.json").read_text(encoding="utf-8"))

    def test_unknown_tool_empty_and_garbage_input(self):
        self.assertEqual(self.post("grep_search", {"Query": "x"}), {})
        self.assertEqual(self.post("write_file", {}), {})
        self.assertEqual(self.run_hook("post-tool-use.py", None, raw="nope"), {})
        self.assertEqual(self.run_hook("post-tool-use.py", None, raw="[]"), {})
        self.assertEqual(self.run_hook("pre-invocation.py", None, raw="nope"), {})
        self.assertEqual(self.alerts("c1"), "")

    def test_engine_missing_is_silent(self):
        p = self.write("notes/beta.md", note_text("beta"))
        env = self.env(LACK_HOME=str(self.tmp / "none"))
        out = self.run_hook("post-tool-use.py", {"conversationId": "c1", "toolCall": {"name": "write_file", "args": {"Path": str(p)}}}, env=env)
        self.assertEqual(out, {})
        self.assertEqual(self.alerts("c1"), "")


class Stop(Base):
    def stop(self, conv="c1", **extra):
        payload = {"conversationId": conv}
        payload.update(extra)
        return self.run_hook("stop.py", payload)

    def test_blocked_file_continues_once(self):
        secret = "sk-ant-" + "A" * 24
        p = self.write("notes/leak.md", note_text("leak") + "key: %s\n" % secret)
        self.run_hook("post-tool-use.py", {"conversationId": "c1", "toolCall": {"name": "write_file", "args": {"Path": str(p)}}})
        out = self.stop()
        self.assertEqual(out["decision"], "continue")
        self.assertIn("not committed: notes/leak.md", out["reason"])
        self.assertNotIn("sk-ant-", out["reason"])
        self.assertEqual(self.stop(continuationActive=True), {})

    def test_clean_stop_prints_nothing(self):
        self.write("notes/alpha.md", note_text("alpha"))
        self.assertEqual(self.stop(), {})

    def test_engine_missing_queues_note_and_exits_zero(self):
        env = self.env(LACK_HOME=str(self.tmp / "none"))
        out = self.run_hook("stop.py", {"conversationId": "c1"}, env=env)
        self.assertEqual(out, {})
        self.assertIn("lack", self.alerts("c1").lower())

    def test_garbage_stdin(self):
        self.assertEqual(self.run_hook("stop.py", None, raw="nope"), {})


if __name__ == "__main__":
    unittest.main()
