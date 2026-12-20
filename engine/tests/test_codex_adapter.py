"""The Codex adapter: hooks/codex-hook.py driven as a subprocess with payloads shaped like the ones codex-cli 0.177
sends (session_id, cwd, hook_event_name, tool_name Bash|apply_patch, tool_input.command, stop_hook_active), and the
pure parts of install.py. A temp brain (copy of the engine, git-initialised) and a temp HOME keep it isolated."""
import importlib.util
import json
import ntpath
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ENGINE = Path(__file__).resolve().parent.parent
ADAPTER = ENGINE / "adapters" / "codex"
HOOK = ADAPTER / "hooks" / "codex-hook.py"


def git(path, *args):
    subprocess.run(["git", "-C", str(path), *args], check=True, capture_output=True)


def note_text(name, desc="a test note"):
    return "---\nname: %s\ndescription: %s\nmetadata:\n  type: project\n  verified: 2026-11-30\n---\nbody\n" % (name, desc)


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, str(path))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class Base(unittest.TestCase):
    def setUp(self):
        if shutil.which("sh") is None:
            self.skipTest("no sh")
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name).resolve()
        self.home = self.tmp / "home"
        (self.home / ".claude").mkdir(parents=True)
        (self.home / "imported.md").write_text("IMPORTED-RULE-TEXT\n", encoding="utf-8")
        (self.home / ".claude" / "CLAUDE.md").write_text("# Machine rules\n@~/imported.md\n", encoding="utf-8")
        self.root = self.tmp / "brain"
        self.root.mkdir()
        shutil.copytree(str(ENGINE), str(self.root / "engine"),
                        ignore=shutil.ignore_patterns("__pycache__", "tests", "adapters"))
        git(self.root, "init", "-q", "-b", "main")
        git(self.root, "config", "user.name", "t")
        git(self.root, "config", "user.email", "t@t")
        (self.root / ".gitignore").write_text(".local/\nMEMORY.md\n", encoding="utf-8")

    def env(self, **extra):
        e = {k: v for k, v in os.environ.items() if k not in ("LACK_HOME", "HOME", "USERPROFILE")}
        e.update({"HOME": str(self.home), "USERPROFILE": str(self.home), "LACK_HOME": str(self.root),
                  "LACK_HOST": "testhost"})
        e.update(extra)
        return e

    def hook(self, event, payload, raw=None, env=None):
        stdin = raw if raw is not None else json.dumps(payload)
        res = subprocess.run([sys.executable, str(HOOK), event], input=stdin.encode("utf-8"),
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env or self.env(), timeout=90)
        return res.returncode, res.stdout.decode("utf-8", "replace"), res.stderr.decode("utf-8", "replace")

    def write(self, rel, text):
        p = self.root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
        return p

    def payload(self, **kw):
        d = {"session_id": "s-1", "cwd": str(self.tmp), "hook_event_name": "x"}
        d.update(kw)
        return d


class SessionStart(Base):
    def test_injects_rules_engine_context_and_index_in_order(self):
        self.write("notes/alpha.md", note_text("alpha", "alpha description line"))
        code, out, _ = self.hook("SessionStart", self.payload(source="startup"))
        self.assertEqual(code, 0)
        self.assertIn("IMPORTED-RULE-TEXT", out)
        self.assertIn("## Lack session start", out)
        self.assertIn("alpha description line", out)                    # MEMORY.md as written by the engine
        self.assertLess(out.index("IMPORTED-RULE-TEXT"), out.index("## Lack session start"))
        self.assertLess(out.index("## Lack session start"), out.index("## MEMORY.md"))

    def test_long_startup_keeps_the_import_tail_alerts_and_global_decisions(self):
        imported = ("A shared rule in the imported file.\n" * 230) + "LAST-IMPORTED-RULE\n"
        (self.home / "imported.md").write_text(imported, encoding="utf-8")
        self.write("open.md", "# Open items\n\n- 2026-12-01 Check the startup alert.\n")
        self.write("decisions/2026-12-01-global-example.md",
                   "---\nname: 2026-12-01-global-example\ndescription: A global decision\n"
                   "metadata:\n  type: project\n  area: global\n  status: active\n  source: owner\n---\nwhy\n")
        code, out, _ = self.hook("SessionStart", self.payload(source="startup"))
        self.assertEqual(code, 0)
        self.assertIn(imported.strip(), "\n".join(out.splitlines()))
        self.assertIn("Check the startup alert", out)
        self.assertIn("A global decision", out)
        self.assertNotIn("Compact startup", out)
        self.assertNotIn("read MEMORY.md.", out)

    def test_engine_missing_and_garbage_never_break(self):
        code, out, _ = self.hook("SessionStart", self.payload(), env=self.env(LACK_HOME=str(self.tmp / "none")))
        self.assertEqual(code, 0)
        self.assertIn("IMPORTED-RULE-TEXT", out)
        self.assertEqual(self.hook("SessionStart", None, raw="nope")[0], 0)


class UserPrompt(Base):
    def ask(self, text, **kw):
        code, out, _ = self.hook("UserPromptSubmit", self.payload(prompt=text, **kw))
        self.assertEqual(code, 0)
        return json.loads(out)["hookSpecificOutput"] if out.strip() else {}

    def test_prompt_gets_recall_pointers_and_a_subagent_prompt_does_not(self):
        self.write("notes/billing.md", note_text("billing", "Billing, refunds and checkout"))
        out = self.ask("billing refunds please")
        self.assertEqual(out["hookEventName"], "UserPromptSubmit")
        self.assertIn("notes/billing.md", out["additionalContext"])
        self.assertEqual(self.ask("billing refunds please"), {})                    # once per session
        self.assertEqual(self.ask("billing refunds", session_id="s-2", agent_id="worker-1"), {})
        self.assertEqual(self.ask("what a nice day", session_id="s-3"), {})

    def test_install_registers_the_prompt_hook(self):
        inst = load("codex_install_prompt", ADAPTER / "install.py")
        self.assertIn("UserPromptSubmit", inst.wanted_hooks())


class NoGuard(Base):
    def test_pre_tool_use_is_not_handled_and_never_blocks(self):
        p = self.payload(tool_name="Bash", tool_input={"command": "git push --force origin main"})
        self.assertEqual(self.hook("PreToolUse", p)[0], 0)

    def test_install_registers_no_pre_tool_use(self):
        inst = load("codex_install", ADAPTER / "install.py")
        self.assertNotIn("PreToolUse", inst.wanted_hooks())
        self.assertNotIn("exit 2", inst.command("Stop"))


class PostToolUse(Base):
    def post(self, tool, command, cwd=None):
        p = self.payload(tool_name=tool, tool_input={"command": command}, cwd=str(cwd or self.root))
        code, out, _ = self.hook("PostToolUse", p)
        self.assertEqual(code, 0)
        return json.loads(out)["hookSpecificOutput"]["additionalContext"] if out.strip() else ""

    def test_apply_patch_inside_brain_is_a_write(self):
        self.write("notes/bad.md", "no frontmatter\n")
        ctx = self.post("apply_patch", "*** Begin Patch\n*** Update File: notes/bad.md\n@@\n-a\n+b\n*** End Patch")
        self.assertIn("notes/bad.md", ctx)
        claims = list((self.root / ".local").rglob("*codex_s-1*"))
        self.assertTrue(claims, "the write is claimed by the codex_ session")

    def test_patch_paths_add_move_and_absolute(self):
        mod = load("codex_hook", HOOK)
        patch = ("*** Begin Patch\n*** Add File: a.md\n+x\n*** Update File: /abs/b.md\n*** Move to: c.md\n"
                 "*** Delete File: d.md\n*** End Patch")
        root = str(self.root)
        absolute = str(self.tmp / "b.md")
        patch = patch.replace("/abs/b.md", absolute)
        self.assertEqual(mod.patch_paths(patch, root),
                         [str(self.root / "a.md"), absolute, str(self.root / "c.md"), str(self.root / "d.md")])

    def test_native_windows_shell_paths(self):
        from lacklib import shell_reads
        root = r"C:\test\brain"
        with mock.patch.object(os, "name", "nt"), mock.patch.object(os, "path", ntpath):
            paths = shell_reads.read_paths(
                r'cat C:\test\brain\notes\a.md "C:\test\brain\notes\b c.md" C:\test\other\notes\a.md',
                root, root)
        self.assertEqual(paths, [root + r"\notes\a.md", root + r"\notes\b c.md"])

    def test_reading_a_note_through_the_shell_shows_its_decisions(self):
        self.write("notes/gamma.md", note_text("gamma"))
        self.write("decisions/2026-12-01-gamma-thing.md",
                   "---\nname: 2026-12-01-gamma-thing\ndescription: Do the gamma thing\nmetadata:\n  type: project\n"
                   "  status: active\n  area: gamma\n  source: owner\n---\nwhy\n")
        ctx = self.post("Bash", "sed -n 1,20p notes/gamma.md")
        self.assertIn("2026-12-01-gamma-thing", ctx)
        self.assertEqual(self.post("Bash", "cat notes/gamma.md"), "")            # once per session

    def test_read_paths_only_brain_markdown_and_read_commands(self):
        from lacklib import shell_reads as mod
        r = str(self.root)
        got = mod.read_paths("cat notes/a.md /etc/x.md && rm notes/b.md | head -5 %s/me/p.md" % r, r, r)
        self.assertEqual(got, [os.path.join(r, "notes", "a.md"), os.path.join(r, "me", "p.md")])

    def test_other_tools_and_garbage_are_silent(self):
        self.assertEqual(self.post("web_search", "x"), "")
        self.assertEqual(self.hook("PostToolUse", None, raw="nope"), (0, "", ""))


class Stop(Base):
    def test_blocked_file_continues_once(self):
        secret = "sk-ant-" + "A" * 24
        self.write("notes/leak.md", note_text("leak") + "key: %s\n" % secret)
        p = self.payload(tool_name="apply_patch", cwd=str(self.root),
                         tool_input={"command": "*** Begin Patch\n*** Add File: notes/leak.md\n+x\n*** End Patch"})
        self.hook("PostToolUse", p)
        code, _, err = self.hook("Stop", self.payload(stop_hook_active=False))
        self.assertEqual(code, 2)
        self.assertIn("not committed: notes/leak.md", err)
        self.assertNotIn("sk-ant-", err)
        self.assertEqual(self.hook("Stop", self.payload(stop_hook_active=True))[0], 0)

    def test_clean_stop_and_garbage(self):
        self.write("notes/alpha.md", note_text("alpha"))
        self.assertEqual(self.hook("Stop", self.payload())[0], 0)
        self.assertEqual(self.hook("Stop", None, raw="nope")[0], 0)
        self.assertEqual(self.hook("SessionEnd", self.payload())[0], 0)
        self.assertEqual(self.hook("PreCompact", self.payload())[0], 0)


class Install(unittest.TestCase):
    def setUp(self):
        self.inst = load("codex_install3", ADAPTER / "install.py")

    def test_startup_has_a_native_context_budget(self):
        hooks = self.inst.wanted_hooks()
        self.assertEqual(hooks["SessionStart"]["hooks"][0]["additionalContextLimit"], 4096)
        self.assertNotIn("additionalContextLimit", hooks["PostToolUse"]["hooks"][0])

    def test_merge_keeps_foreign_hooks_and_replaces_ours(self):
        foreign = {"hooks": [{"type": "command", "command": "echo mine"}]}
        stale = {"hooks": [{"type": "command", "command": "python3 /old/engine/adapters/codex/hooks/codex-hook.py Stop"}]}
        merged = self.inst.merged_hooks({"x": 1, "hooks": {"Stop": [stale, foreign], "SubagentStop": [foreign]}})
        self.assertEqual(merged["x"], 1)
        self.assertEqual(merged["hooks"]["Stop"][1:], [foreign])
        self.assertNotIn("/old/", json.dumps(merged))
        self.assertEqual(merged["hooks"]["SubagentStop"], [foreign])
        self.assertEqual(self.inst.merged_hooks(merged), merged)                 # idempotent
        self.assertEqual(set(merged["hooks"]) - {"SubagentStop"}, {e for e, _, _ in self.inst.EVENTS})

    def test_windows_hook_upgrade_and_second_install(self):
        path = r"D:\test root\engine\adapters\codex\hooks\codex-hook.py"
        old = {"hooks": [{"type": "command", "command": "python3 " + json.dumps(path) + " Stop"}]}
        with mock.patch.object(os, "name", "nt"), mock.patch.object(self.inst, "HOOK", path):
            new = self.inst.merged_hooks({"hooks": {"Stop": [old]}})
            self.assertEqual(self.inst.merged_hooks(new), new)
            self.assertEqual(len(new["hooks"]["Stop"]), 1)
            self.assertIn(self.inst.MARK, self.inst.command("Stop"))

    def test_write_trust_replaces_existing_table(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = os.path.join(td, "config.toml")
            with open(cfg, "w") as f:
                f.write('model = "x"\n\n[hooks.state."/h/hooks.json:stop:0:0"]\ntrusted_hash = "sha256:old"\n\n[other]\nk = 1\n')
            self.inst.write_trust(cfg, [("/h/hooks.json:stop:0:0", "sha256:new"), ("/h/hooks.json:pre_tool_use:0:0", "sha256:p")])
            with open(cfg) as f:
                text = f.read()
            self.assertNotIn("sha256:old", text)
            self.assertEqual(text.count('[hooks.state."/h/hooks.json:stop:0:0"]'), 1)
            self.assertIn('trusted_hash = "sha256:new"', text)
            self.assertIn('trusted_hash = "sha256:p"', text)
            self.assertIn("[other]\nk = 1", text)
            self.assertTrue(text.startswith('model = "x"'))


if __name__ == "__main__":
    unittest.main()
