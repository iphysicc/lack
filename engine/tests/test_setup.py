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
        (self.root / "engine").mkdir(parents=True)
        self.brain = core.Brain(self.root, host="t")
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

    def test_fragment_has_no_guard_and_no_session_end(self):
        hooks = setup.settings_fragment(self.brain)["hooks"]
        self.assertEqual(sorted(hooks), ["PostToolUse", "PreCompact", "PreToolUse", "SessionStart", "Stop",
                                         "SubagentStart", "UserPromptSubmit"])
        self.assertEqual(hooks["PreToolUse"][0]["matcher"], "Agent|Task")
        self.assertTrue(hooks["PreToolUse"][0]["hooks"][0]["command"].endswith("engine/lack hook pre-tool"))
        self.assertTrue(hooks["SubagentStart"][0]["hooks"][0]["command"].endswith("engine/lack hook subagent-start"))
        self.assertTrue(hooks["UserPromptSubmit"][0]["hooks"][0]["command"].endswith("engine/lack hook prompt"))
        self.assertNotIn("bash-guard", json.dumps(hooks))

    def test_doctor_clean(self):
        self.write_settings()
        self.assertEqual(self.doctor(), [])

    def test_doctor_reports_legacy_hooks(self):
        def mut(d):
            d["hooks"]["PreToolUse"] = [{"matcher": "Bash", "hooks": [
                {"type": "command", "command": "python3 ~/lack" + setup.LEGACY_GUARD}]}]
        self.write_settings(mut)
        self.assertTrue(any("older Lack engine" in p for p in self.doctor()), self.doctor())

        def mut2(d):
            d["hooks"]["SessionEnd"] = [{"hooks": [
                {"type": "command", "command": setup.hook_command(self.brain, "session-end")}]}]
        self.write_settings(mut2)
        self.assertTrue(any("older Lack engine" in p for p in self.doctor()), self.doctor())

    def test_doctor_reports_disable_all_hooks(self):
        def mut(d):
            d["disableAllHooks"] = True
        self.write_settings(mut)
        self.assertTrue(any("disableAllHooks" in p for p in self.doctor()), self.doctor())

        def mut2(d):
            d["disableAllHooks"] = False
        self.write_settings(mut2)
        self.assertEqual(self.doctor(), [])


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
        (self.root / "engine").mkdir(parents=True)
        self.brain = core.Brain(self.root, host="t")
        self.settings = self.tmp / "settings.json"
        self.md = self.tmp / "CLAUDE.md"
        (self.root / "rules").mkdir()
        (self.root / "rules" / "a-rule.md").write_text("---\nname: a-rule\n---\nx\n", encoding="utf-8")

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

    def test_legacy_guard_and_session_end_hooks_are_removed(self):
        guard = {"type": "command", "command": "bash -c 'python3 \"$HOME/lack%s\"'" % setup.LEGACY_GUARD, "timeout": 30}
        end = {"type": "command", "command": setup.hook_command(self.brain, "session-end"), "timeout": 30}
        self.settings.write_text(json.dumps({"hooks": {
            "PreToolUse": [{"matcher": "Bash", "hooks": [guard]},
                           {"matcher": "Bash", "hooks": [{"type": "command", "command": "my-own-bash-check"}]}],
            "SessionEnd": [{"hooks": [end]}]}}), encoding="utf-8")
        self.assertTrue(any("older Lack engine" in m for m in self.doctor()), self.doctor())
        self.apply()
        h = self.load()["hooks"]
        self.assertNotIn("SessionEnd", h)
        self.assertEqual([x["command"] for e in h["PreToolUse"] for x in e["hooks"]],
                         ["my-own-bash-check", setup.hook_command(self.brain, "pre-tool")])
        self.assertEqual(self.doctor(), [])

    def test_replace_leaves_user_hooks_in_events_lack_never_used(self):
        self.settings.write_text(json.dumps({"hooks": {"Notification": [{"hooks": [
            {"type": "command", "command": "notify ~/.claude/memory/x"}]}]}}), encoding="utf-8")
        self.apply(replace=[".claude/memory/"])
        self.assertEqual(len(self.load()["hooks"]["Notification"]), 1)

    def test_a_users_own_session_end_hook_is_not_legacy(self):
        self.settings.write_text(json.dumps({"hooks": {"SessionEnd": [{"hooks": [
            {"type": "command", "command": "slack-notify hook session-end"}]}]}}), encoding="utf-8")
        self.apply()
        self.assertEqual(len(self.load()["hooks"]["SessionEnd"]), 1)
        self.assertFalse(setup.legacy_hooks_left(self.brain, self.settings))
        self.settings.write_text(json.dumps({"hooks": {"SessionEnd": [{"hooks": [
            {"type": "command", "command": 'sh "$HOME/lack/engine/lack" hook session-end'}]}]}}), encoding="utf-8")
        self.assertTrue(setup.legacy_hooks_left(self.brain, self.settings))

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
        ours = setup.settings_fragment(self.brain)["hooks"]["PreToolUse"]
        self.assertEqual(after["hooks"]["PreToolUse"], before["hooks"]["PreToolUse"] + ours)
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
                         ["other-bash-hook", setup.hook_command(self.brain, "pre-tool")])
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
        (self.root / "engine").mkdir(parents=True)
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

    def test_a_wiring_without_the_brief_events_is_outdated_and_apply_adds_them_once(self):
        self.apply()
        data = self.load()
        del data["hooks"]["PreToolUse"], data["hooks"]["SubagentStart"]
        self.settings.write_text(json.dumps(data), encoding="utf-8")
        problems = self.doctor()
        for event in ("PreToolUse", "SubagentStart"):
            self.assertTrue(any("missing or outdated %s" % event in p for p in problems), problems)
        self.apply()
        self.apply()
        self.assertEqual(self.load()["hooks"], setup.settings_fragment(self.brain)["hooks"])
        self.assertEqual(self.doctor(), [])

    def test_doctor_reports_a_pre_tool_matcher_that_differs(self):
        self.apply()
        data = self.load()
        data["hooks"]["PreToolUse"][0]["matcher"] = "*"
        self.settings.write_text(json.dumps(data), encoding="utf-8")
        problems = self.doctor()
        self.assertTrue(any("PreToolUse" in p and "matcher" in p for p in problems), problems)
        self.apply()
        self.assertEqual(self.doctor(), [])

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
