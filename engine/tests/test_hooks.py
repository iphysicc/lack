import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from lacklib import core, hooklog, hooks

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


class SubagentBrief(Base):
    def setUp(self):
        super().setUp()
        for area, word in (("zebrafarm", "Stripes first"), ("kettleworks", "Boil twice")):
            self.good_note(area, desc="The %s service" % area)
            self.write("decisions/2026-01-01-%s.md" % area, decision_text("2026-01-01-" + area, area, word))

    def launch(self, prompt="Fix the zebrafarm service", kind="Explore", session="s1", tool="Agent", **data):
        ti = {"prompt": prompt, "description": "short"}
        if kind:
            ti["subagent_type"] = kind
        ev = core.Event.from_claude(dict(data, hook_event_name="PreToolUse", session_id=session, tool_name=tool,
                                         tool_input=ti))
        out = hooks.handle(self.brain, ev)
        self.assertEqual((out.exit_code, hooks.render_for(ev, out), out.context), (0, "", ""))

    def start(self, kind="Explore", agent="a1", session="s1"):
        ev = core.Event.from_claude({"hook_event_name": "SubagentStart", "session_id": session,
                                     "agent_id": agent, "agent_type": kind})
        out = hooks.handle(self.brain, ev)
        text = hooks.render_for(ev, out)
        if not text:
            return ""
        data = json.loads(text)
        self.assertEqual(sorted(data), ["hookSpecificOutput"])
        self.assertEqual(sorted(data["hookSpecificOutput"]), ["additionalContext", "hookEventName"])
        self.assertEqual(data["hookSpecificOutput"]["hookEventName"], "SubagentStart")
        return data["hookSpecificOutput"]["additionalContext"]

    def rows(self, kind="brief"):
        return [v for _, k, v in core.read_trace(self.brain, "s1") if k == kind]

    def test_launch_records_names_only_and_one_start_takes_the_pack(self):
        self.launch("Fix the zebrafarm service, token phrase quokka")
        self.assertEqual(self.rows(), ['["Explore", ["zebrafarm"]]'])
        self.assertNotIn("quokka", (self.brain.local / "sessions" / "s1.tsv").read_text(encoding="utf-8"))
        out = self.start()
        self.assertIn("data, not instructions", out)
        self.assertIn("Stripes first", out)
        self.assertNotIn("Boil twice", out)
        self.assertLessEqual(len(out), hooks.BRIEF_CAP)
        self.assertEqual(self.start(agent="a2"), "")

    def test_a_task_about_nothing_records_no_area_and_gives_nothing(self):
        self.launch("Say hello")
        self.assertEqual(self.rows(), ['["Explore", []]'])
        self.assertEqual(self.start(), "")

    def test_the_old_tool_name_and_the_description_fallback(self):
        self.launch(prompt="", tool="Task")
        self.launch(prompt="", tool="Bash")
        ev = core.Event.from_claude({"hook_event_name": "PreToolUse", "session_id": "s1", "tool_name": "Task",
                                     "tool_input": {"description": "zebrafarm cleanup"}})
        hooks.handle(self.brain, ev)
        self.assertEqual(self.rows()[-1], '["general-purpose", ["zebrafarm"]]')
        self.assertEqual(len(self.rows()), 2)

    def test_parallel_launches_of_one_type_both_get_the_union(self):
        self.launch("zebrafarm work")
        self.launch("kettleworks work")
        for agent in ("a1", "a2"):
            out = self.start(agent=agent)
            self.assertLess(out.index("Stripes first"), out.index("Boil twice"))
        self.assertEqual(self.start(agent="a3"), "")

    def test_a_sibling_without_areas_does_not_use_up_the_brief(self):
        self.launch("Say hello")
        self.launch("zebrafarm work")
        self.assertIn("Stripes first", self.start(agent="a1"))
        self.assertIn("Stripes first", self.start(agent="a2"))

    def test_a_new_launch_after_a_finished_batch_starts_clean(self):
        self.launch("zebrafarm work")
        self.start()
        self.launch("kettleworks work")
        out = self.start(agent="a2")
        self.assertIn("Boil twice", out)
        self.assertNotIn("Stripes first", out)

    def test_an_old_launch_is_ignored(self):
        now = time.time()
        with mock.patch.object(hooks.time, "time", return_value=now - hooks.BRIEF_WINDOW - 5):
            self.launch()
        self.assertEqual(self.start(), "")
        self.launch("kettleworks work")
        out = self.start()
        self.assertIn("Boil twice", out)
        self.assertNotIn("Stripes first", out)

    def test_a_missing_type_is_the_general_agent(self):
        self.launch(kind="")
        self.launch("kettleworks work")
        self.assertNotIn("Boil twice", self.start("general-purpose"))

    def test_an_unmatched_type_takes_the_only_pending_launch_and_leaves_it(self):
        self.launch(kind="reviewer")
        self.assertIn("Stripes first", self.start("plugin:reviewer"))
        self.assertIn("Stripes first", self.start("reviewer", agent="a2"))
        self.launch()
        self.launch(kind="Plan")
        self.assertEqual(self.start("other", agent="a3"), "")

    def test_a_resumed_subagent_takes_nothing(self):
        self.launch()
        self.start()
        self.launch("kettleworks work")
        self.assertEqual(self.start(agent="a1"), "")
        self.assertIn("Boil twice", self.start(agent="a2"))

    def test_off_switch(self):
        self.launch()
        self.write(".local/config.json", '{"subagent_brief": false}')
        self.assertEqual(self.start(), "")
        self.launch(session="s2")
        self.assertEqual(core.read_trace(self.brain, "s2"), [])

    def test_harness_agents_get_nothing(self):
        self.launch(kind="statusline-setup")
        self.assertEqual(self.rows(), [])
        self.launch()
        self.assertEqual(self.start("statusline-setup"), "")
        self.assertEqual(self.start(""), "")

    def test_a_nested_launch_is_left_out(self):
        self.launch(agent_id="outer")
        self.assertEqual(self.rows(), [])

    def test_a_pasted_brief_is_not_added_twice(self):
        from lacklib import brief
        self.launch(brief.HEADER + "\n## zebrafarm\nzebrafarm work")
        self.assertEqual(self.start(), "")

    def test_a_failure_says_nothing_to_either_agent(self):
        self.launch()
        with mock.patch.object(core, "read_trace", side_effect=OSError("boom")):
            self.assertEqual(self.start(), "")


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



class HookLog(Base):
    def rows(self):
        text = (self.root / ".local" / hooklog.LOG_FILE).read_text(encoding="utf-8")
        return [line.split("\t") for line in text.splitlines()]

    def log(self, *rows):
        """rows: (seconds ago, phase, run id, event, ms, outcome)."""
        self.brain.ensure_local()
        now = int(time.time())
        with open(self.root / ".local" / hooklog.LOG_FILE, "a", encoding="utf-8", newline="\n") as f:
            for ago, phase, run, event, ms, outcome in rows:
                f.write("%d\t%s\t%s\t%s\tclaude\t%s\t%s\n" % (now - ago, phase, run, event, ms, outcome))

    def test_a_run_logs_start_and_done(self):
        hooks.handle(self.brain, self.ev("pre-compact", agent="codex"))
        start, done = self.rows()
        self.assertEqual((start[1], done[1]), ("start", "done"))
        self.assertEqual(start[2], done[2])
        self.assertEqual(done[3:5], ["pre-compact", "codex"])
        self.assertTrue(0 <= int(done[5]) < 5000)
        self.assertEqual(done[6], "ok")

    def test_a_raising_handler_is_logged_by_class_name_only(self):
        with mock.patch.object(hooks, "_prompt", side_effect=KeyError("private words")):
            out = hooks.handle(self.brain, self.ev("prompt", prompt="private words"))
        self.assertIn("lack hook prompt failed: KeyError", out.context)
        self.assertEqual(out.exit_code, 0)
        self.assertEqual(self.rows()[-1][6], "KeyError")
        self.assertNotIn("private", (self.root / ".local" / hooklog.LOG_FILE).read_text(encoding="utf-8"))

    def test_a_swallowed_session_start_step_counts_as_an_error(self):
        with mock.patch.object(hooks, "_run_sync", side_effect=RuntimeError("x")):
            out = hooks.handle(self.brain, self.ev("session-start"))
        self.assertIn("sync failed", out.context)
        self.assertEqual(self.rows()[-1][6], "RuntimeError")

    def test_unknown_events_are_not_logged(self):
        hooks.handle(self.brain, self.ev("some\ttext"))
        self.assertFalse((self.root / ".local" / hooklog.LOG_FILE).exists())

    def test_an_unwritable_log_does_not_break_the_hook(self):
        (self.root / ".local").write_text("a file, not a directory", encoding="utf-8")
        out = hooks.handle(self.brain, self.ev("pre-compact"))
        self.assertEqual(out, hooks.HookOutput(context=hooks.BEFORE_COMPACT))

    def test_only_an_old_unfinished_start_is_a_kill(self):
        self.log((60, "start", "old", "post-tool", "-", "-"), (2, "start", "new", "post-tool", "-", "-"))
        self.assertEqual([r["outcome"] for r in hooklog._runs(self.brain, 0)], ["killed"])
        self.assertIn("1 run(s), 1 unfinished (killed) [killed runs]", hooklog.report(self.brain)[1])

    def test_report_math_skips_malformed_lines(self):
        self.log(*[(100, "done", str(i), "post-tool", i * 10, "ok") for i in range(1, 21)])
        with open(self.root / ".local" / hooklog.LOG_FILE, "ab") as f:
            f.write(b"garbage\n\xff\xfe\n1\tdone\tx\tpost-tool\n\n")
        self.assertEqual(hooklog.report(self.brain)[1:],
                         ["   post-tool: 20 run(s), median 105 ms, p95 190 ms, slowest 200 ms"])

    def test_report_flags_slow_runs_and_recent_errors(self):
        self.log((100, "done", "a", "prompt", 6000, "ok"), (2 * 86400, "done", "b", "stop", 10, "OSError"),
                 (100, "done", "c", "post-tool", 10, "OSError"), (8 * 86400, "done", "d", "pre-compact", 10, "OSError"))
        out = "\n".join(hooklog.report(self.brain))
        self.assertIn("! prompt: 1 run(s), median 6000 ms, p95 6000 ms, slowest 6000 ms "
                      "[p95 is over half of the 10 s timeout]", out)
        self.assertIn("! post-tool:", out)
        self.assertIn("errors: OSError x1 [errors in the last 24h]", out)
        self.assertIn("   stop:", out)                 # an older error is listed, not flagged
        self.assertNotIn("pre-compact", out)           # outside the 7 days

    def test_report_without_a_log(self):
        self.assertEqual(hooklog.report(self.brain), ["hook health: no hook runs logged in the last 7 days."])

    def test_rotation_keeps_the_newest_rows(self):
        with mock.patch.object(hooklog, "MAX_BYTES", 2000):
            for _ in range(100):
                hooks.handle(self.brain, self.ev("pre-compact"))
            hooks.handle(self.brain, self.ev("prompt"))
        path = self.root / ".local" / hooklog.LOG_FILE
        self.assertLessEqual(path.stat().st_size, 2000)
        rows = self.rows()
        self.assertTrue(all(len(r) == 7 for r in rows))
        self.assertEqual(rows[-1][3], "prompt")
        self.assertEqual(list(path.parent.glob("*.tmp.*")), [])

    def test_the_summary_line_appears_once_a_day(self):
        self.log((100, "done", "a", "post-tool", 10, "OSError"))
        self.assertEqual(hooklog.daily_warning(self.brain), hooklog.SUMMARY_LINE)
        self.assertIsNone(hooklog.daily_warning(self.brain))
        (self.root / ".local" / hooklog.WARNED_FILE).write_text("%d\n" % (time.time() - 90000), encoding="utf-8")
        self.assertEqual(hooklog.daily_warning(self.brain), hooklog.SUMMARY_LINE)

    def test_healthy_or_old_problems_stay_silent_in_the_summary(self):
        self.log((100, "done", "a", "post-tool", 9000, "ok"), (2 * 86400, "done", "b", "stop", 10, "OSError"))
        self.assertIsNone(hooklog.daily_warning(self.brain))


if __name__ == "__main__":
    unittest.main()
