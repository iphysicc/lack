import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from lacklib import core, hooks

ENGINE = Path(__file__).resolve().parent.parent


def git(path, *args):
    return subprocess.run(["git", "-C", str(path), *args], check=True, capture_output=True, text=True).stdout


def note_text(name, desc="d", typ="project", verified=None, extra=""):
    return "---\nname: %s\ndescription: %s\nmetadata:\n  type: %s\nverified: %s\n%s---\nbody\n" % (
        name, desc, typ, verified or core.today(), extra)


def decision_text(name, area, desc, status="active"):
    return ("---\nname: %s\ndescription: %s\nmetadata:\n  type: project\n  status: %s\n  area: %s\n"
            "  source: owner\n---\nwhy\n" % (name, desc, status, area))


class Base(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name).resolve()
        self.home = self.tmp / "home"
        self.home.mkdir()
        p = mock.patch.dict(os.environ, {"HOME": str(self.home), "USERPROFILE": str(self.home)})
        p.start()
        self.addCleanup(p.stop)
        self.root = self.tmp / "brain"
        self.root.mkdir()
        git(self.root, "init", "-q", "-b", "main")
        git(self.root, "config", "user.name", "t")
        git(self.root, "config", "user.email", "t@t")
        (self.root / ".gitignore").write_text(".local/\nMEMORY.md\n")
        self.brain = core.Brain(self.root, host="testhost")

    def write(self, rel, text):
        p = self.root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
        return p

    def good_note(self, name, **kw):
        return self.write("notes/%s.md" % name, note_text(name, **kw))

    def ev(self, name, **kw):
        kw.setdefault("session", "s1")
        return core.Event(name=name, **kw)

    def post(self, tool, **kw):
        return hooks.handle(self.brain, self.ev("post-tool", tool=tool, **kw))

    def write_ev(self, rel_or_path, session="s1", tool="Write"):
        p = rel_or_path if os.path.isabs(rel_or_path) else str(self.root / rel_or_path)
        return self.post(tool, file_path=p, session=session)

    def make_repo(self, name):
        d = self.tmp / name
        d.mkdir()
        git(d, "init", "-q", "-b", "main")
        return d

    def stop(self, session="s1", **kw):
        return hooks.handle(self.brain, self.ev("stop", session=session, **kw))


class CompactAndUnknown(Base):
    def test_compact_source_returns_only_constant(self):
        out = hooks.handle(self.brain, self.ev("session-start", source="compact"))
        self.assertEqual(out.context, hooks.AFTER_COMPACT)
        self.assertFalse((self.root / "MEMORY.md").exists())

    def test_pre_compact_constant(self):
        out = hooks.handle(self.brain, self.ev("pre-compact"))
        self.assertIn("Memory to persist", out.context)

    def test_unknown_and_removed_events_are_empty(self):
        for name in ("nonsense", "session-end", "pre-tool"):
            self.assertEqual(hooks.handle(self.brain, self.ev(name)), hooks.HookOutput())


class SessionStart(Base):
    def start(self, **kw):
        return hooks.handle(self.brain, self.ev("session-start", source="startup", **kw))

    def test_index_is_written_and_delta_shown(self):
        self.good_note("alpha")
        from lacklib import index
        index.write_index(self.brain)
        self.good_note("beta", desc="the beta note")
        out = self.start()
        self.assertIn("- [beta](notes/beta.md) — the beta note", out.context)
        self.assertNotIn("- [alpha](notes/alpha.md)", out.context)
        self.assertTrue((self.root / "MEMORY.md").exists())

    def test_pending_messages_shown_once(self):
        self.brain.ensure_local()
        (self.brain.local / hooks.PENDING_FILE).write_text("not committed: notes/x.md: why\n", encoding="utf-8")
        self.assertIn("not committed: notes/x.md", self.start().context)
        self.assertNotIn("not committed: notes/x.md", self.start().context)


class PostWrite(Base):
    def test_first_write_reminds_once_and_lints(self):
        self.write("notes/bad.md", "no frontmatter\n")
        out = self.write_ev("notes/bad.md")
        self.assertIn(hooks.WRITE_REMINDER, out.context)
        self.assertIn("notes/bad.md", out.context)
        self.good_note("fine")
        out2 = self.write_ev("notes/fine.md")
        self.assertNotIn(hooks.WRITE_REMINDER, out2.context)
        self.assertTrue((self.root / "MEMORY.md").exists())

    def test_hand_edit_of_the_index_is_overwritten(self):
        self.good_note("alpha")
        self.write("MEMORY.md", "hand edit\n")
        out = self.write_ev("MEMORY.md")
        self.assertEqual(out.context, hooks.INDEX_OVERWRITTEN)
        self.assertNotIn("hand edit", (self.root / "MEMORY.md").read_text(encoding="utf-8"))

    def test_rules_write_asks_to_show_the_diff_and_logs_adapter_writes(self):
        self.write("rules/a.md", note_text("a", typ="feedback"))
        self.assertIn(hooks.RULES_CHANGED, self.write_ev("rules/a.md").context)
        self.assertFalse((self.brain.local / hooks.RULE_WRITES_FILE).exists())
        self.post("Write", file_path=str(self.root / "rules/a.md"), session="codex_x", agent="codex")
        rows = (self.brain.local / hooks.RULE_WRITES_FILE).read_text(encoding="utf-8").splitlines()
        self.assertEqual([r.split("\t")[1] for r in rows], ["codex_x"])

    def test_write_outside_the_brain_is_silent(self):
        other = self.tmp / "elsewhere.md"
        other.write_text("x", encoding="utf-8")
        self.assertEqual(self.write_ev(str(other)).context, "")

    def test_shell_write_in_the_brain_is_linted(self):
        self.write("notes/bad.md", "no frontmatter\n")
        out = self.post("Bash", cwd=str(self.root), command="echo x >> notes/bad.md")
        self.assertIn("notes/bad.md", out.context)
        out = self.post("Bash", cwd=str(self.tmp), command="ls")
        self.assertEqual(out.context, "")


class Legacy(Base):
    def test_retired_guard_stub_allows_and_keeps_the_old_sentinel(self):
        stub = ENGINE / "guard" / "bash-guard.py"
        self.assertEqual(stub.read_text(encoding="utf-8").rstrip("\n").split("\n")[-1], "# bash-guard: end of file")
        res = subprocess.run([sys.executable, "-I", str(stub)], input="{}", capture_output=True, text=True)
        self.assertEqual((res.returncode, res.stdout), (0, ""))
        ag = ENGINE / "adapters" / "antigravity" / "hooks" / "pre-tool-use.py"
        res = subprocess.run([sys.executable, str(ag)], input="{}", capture_output=True, text=True)
        self.assertEqual(json.loads(res.stdout), {"decision": "allow"})

    def test_session_start_warns_about_old_hooks_in_settings(self):
        settings = self.home / ".claude" / "settings.json"
        settings.parent.mkdir()
        settings.write_text(json.dumps({"hooks": {"SessionEnd": [{"hooks": [
            {"type": "command", "command": "sh ~/lack/engine/lack hook session-end"}]}]}}), encoding="utf-8")
        out = hooks.handle(self.brain, self.ev("session-start", source="startup"))
        self.assertIn(hooks.LEGACY_HOOKS, out.context)
        settings.write_text("{}", encoding="utf-8")
        out = hooks.handle(self.brain, self.ev("session-start", source="startup"))
        self.assertNotIn(hooks.LEGACY_HOOKS, out.context)


class PostRead(Base):
    def test_reading_a_note_shows_its_decisions_once_per_session(self):
        p = self.good_note("alpha")
        self.write("decisions/2026-01-01-pick.md", decision_text("2026-01-01-pick", "alpha", "Use the blue one"))
        self.assertIn("Use the blue one", self.post("Read", file_path=str(p)).context)
        self.assertEqual(self.post("Read", file_path=str(p)).context, "")
        self.assertIn("Use the blue one", self.post("Read", file_path=str(p), session="s2").context)

    def test_shell_read_counts_as_a_read(self):
        self.good_note("alpha")
        self.write("decisions/2026-01-01-pick.md", decision_text("2026-01-01-pick", "alpha", "Use the blue one"))
        out = self.post("Bash", cwd=str(self.root), command="cat notes/alpha.md")
        self.assertIn("Use the blue one", out.context)


class Prompt(Base):
    def setUp(self):
        super().setUp()
        self.good_note("billing", desc="Billing, refunds and checkout")
        self.good_note("gateway", desc="Edge gateway")
        self.write("decisions/2026-11-01-no-crypto.md", decision_text(
            "2026-11-01-no-crypto", "billing", "Rejected: crypto refunds", "rejected"))
        self.write("decisions/2026-11-02-own-call.md", decision_text(
            "2026-11-02-own-call", "billing", "Rejected: a billing cache", "rejected").replace(
                "source: owner", "source: agent"))

    def ask(self, text, session="s1"):
        return hooks.handle(self.brain, self.ev("prompt", session=session, prompt=text)).context

    def test_a_prompt_gets_pointers_once_per_session_and_never_note_text(self):
        out = self.ask("ödeme ve iade akışı nasıl çalışıyordu")
        self.assertIn("notes/billing.md", out)
        self.assertIn("REJECTED `Rejected: crypto refunds`", out)
        self.assertIn("REJECTED by agent `Rejected: a billing cache`", out)
        self.assertNotIn("gateway", out)
        self.assertLessEqual(len(out), hooks.PROMPT_CAP)
        self.assertEqual(self.ask("billing refunds again"), "")            # already pointed to in this session
        self.assertIn("notes/billing.md", self.ask("billing refunds", session="s2"))

    def test_silence_for_unrelated_text_commands_read_notes_and_the_switch(self):
        self.assertEqual(self.ask("bugün hava nasıl"), "")
        self.assertEqual(self.ask("/billing refunds"), "")
        self.assertEqual(self.ask(""), "")
        self.post("Read", file_path=str(self.root / "notes" / "gateway.md"), session="s3")
        self.assertEqual(self.ask("edge gateway", session="s3"), "")         # the session read that note itself
        self.write(".local/config.json", '{"prompt_recall": false}')
        self.assertEqual(self.ask("billing refunds", session="s4"), "")

    def submit(self, text, session="s1"):
        """Through the harness payload parser, where machine-written turns are dropped."""
        ev = core.Event.from_claude({"hook_event_name": "UserPromptSubmit", "session_id": session, "prompt": text})
        return hooks.handle(self.brain, ev).context

    def test_turns_the_harness_wrote_get_no_recall_and_no_marks(self):
        reminder = "<system-reminder>\nbilling refunds\n</system-reminder>\n"
        note = "<task-notification>\n<task-id>a1</task-id>\n<summary>billing refunds</summary>\n</task-notification>"
        for text in (note, reminder + note, reminder + reminder, "<system-reminder>\nbilling refunds",
                     "[SYSTEM NOTIFICATION - NOT USER INPUT]\nbilling refunds",
                     '  <wake reason="external-event">billing refunds</wake>',
                     "<webhook-payload>billing refunds</webhook-payload>",
                     "<child-session-event>billing refunds</child-session-event>",
                     'Another Claude session sent a message:\n<agent-message from="a">billing refunds</agent-message>',
                     '<agent-message from="a">billing refunds</agent-message>',
                     "<local-command-stdout>billing refunds</local-command-stdout>",
                     "<command-name>/x</command-name> billing refunds", "<bash-input>billing refunds</bash-input>"):
            self.assertEqual(self.submit(text), "", text)
        self.assertEqual(core.read_trace(self.brain, "s1"), [])
        ev = core.Event.from_normalized({"name": "prompt", "session": "s1", "prompt": note})
        self.assertEqual(hooks.handle(self.brain, ev).context, "")

    def test_human_text_still_recalls_around_those_tags(self):
        reminder = "<system-reminder>\n" + "x" * core.PROMPT_MAX + "\n</system-reminder>\n\n"
        self.assertIn("notes/billing.md", self.submit(reminder + "billing refunds"))
        self.assertIn("notes/billing.md", self.submit("why does <task-notification> mention billing refunds?", "s2"))
        self.assertIn("notes/billing.md", self.submit('<pasted_content id="1">\nbilling refunds', "s3"))

    def compact(self, session="s1"):
        out = hooks.handle(self.brain, self.ev("session-start", source="compact", session=session))
        self.assertEqual(out.context, hooks.AFTER_COMPACT)

    def test_a_compaction_shows_decisions_and_pointers_again(self):
        note = str(self.root / "notes" / "billing.md")
        repo = self.make_repo("app")
        self.assertIn("crypto", self.post("Read", file_path=note).context)
        self.assertIn("notes/gateway.md", self.ask("edge gateway"))
        self.post("Edit", file_path=str(repo / "a.py"))
        core.trace(self.brain, "s1", "write", "notes/billing.md")
        core.trace(self.brain, "s1", "note", "desc:notes/billing.md")
        self.compact()
        rows = core.read_trace(self.brain, "s1")
        live = hooks._live_marks(rows)
        self.assertEqual(live, {"desc:notes/billing.md"})
        self.assertIn(("write", "notes/billing.md"), [(k, v) for _, k, v in rows])
        self.assertIn("notes/gateway.md", self.ask("edge gateway"))
        self.assertIn("crypto", self.post("Read", file_path=note).context)
        self.assertEqual(self.post("Read", file_path=note).context, "")     # marked again after the reset
        self.post("Edit", file_path=str(repo / "a.py"))
        self.assertTrue(any(v.startswith("recall:") for v in hooks._live_marks(core.read_trace(self.brain, "s1"))))

    def test_a_subagent_read_does_not_count_for_the_parent(self):
        def read(**kw):
            ev = core.Event.from_claude(dict({
                "hook_event_name": "PostToolUse", "session_id": "s1", "tool_name": "Read",
                "tool_input": {"file_path": str(self.root / "notes" / "billing.md")}}, **kw))
            return hooks.handle(self.brain, ev).context

        self.assertIn("crypto", read(agent_id="a1", agent_type="Explore"))
        self.assertEqual(read(agent_id="a1"), "")
        self.assertIn("notes/billing.md", self.ask("billing refunds"))       # the parent has not seen it
        self.assertIn("crypto", read())
        self.assertIn("crypto", read(agent_id="a2"))
        self.assertEqual(read(agent_type="reviewer"), "")                    # --agent main thread: same context

    def test_rendered_for_claude_as_prompt_context(self):
        ev = core.Event.from_claude({"hook_event_name": "UserPromptSubmit", "session_id": "s5",
                                     "prompt": "billing refunds " + "x" * 5000})
        self.assertEqual((ev.name, len(ev.prompt)), ("prompt", core.PROMPT_MAX))
        out = json.loads(hooks.render_for(ev, hooks.handle(self.brain, ev)))["hookSpecificOutput"]
        self.assertEqual(out["hookEventName"], "UserPromptSubmit")
        self.assertIn("notes/billing.md", out["additionalContext"])
        quiet = core.Event.from_claude({"hook_event_name": "UserPromptSubmit", "session_id": "s6", "prompt": "hi"})
        self.assertEqual(hooks.render_for(quiet, hooks.handle(self.brain, quiet)), "")


class Stop(Base):
    def secret_note(self, name):
        secret = "sk-ant-" + "A" * 24
        return self.write("notes/%s.md" % name, note_text(name) + "key: %s\n" % secret)

    def test_clean_stop_commits_everything(self):
        self.good_note("alpha")
        self.write("rules/r.md", note_text("r", typ="feedback"))
        out = self.stop()
        self.assertEqual(out.exit_code, 0)
        self.assertEqual(git(self.root, "status", "--porcelain").strip(), "")
        self.assertIn("notes/alpha.md", git(self.root, "show", "--name-only", "HEAD"))

    def test_own_blocked_file_continues_the_turn(self):
        p = self.secret_note("leak")
        self.write_ev(str(p))
        out = self.stop()
        self.assertEqual(out.exit_code, 2)
        self.assertIn("not committed: notes/leak.md", out.stderr)
        self.assertNotIn("sk-ant-", out.stderr)
        self.assertEqual(self.stop(stop_active=True).exit_code, 0)

    def test_continuation_turn_still_syncs_and_never_blocks(self):
        p = self.secret_note("leak")
        self.write_ev(str(p))
        self.good_note("fixed")
        out = self.stop(stop_active=True)
        self.assertEqual(out.exit_code, 0)
        self.assertIn("notes/fixed.md", git(self.root, "ls-files"))
        self.assertIn("notes/leak.md", (self.brain.local / hooks.PENDING_FILE).read_text(encoding="utf-8"))

    def test_someone_elses_blocked_file_waits_for_the_next_session(self):
        self.secret_note("leak")
        out = self.stop()
        self.assertEqual(out.exit_code, 0)
        pending = (self.brain.local / hooks.PENDING_FILE).read_text(encoding="utf-8")
        self.assertIn("not committed: notes/leak.md", pending)


if __name__ == "__main__":
    unittest.main()
