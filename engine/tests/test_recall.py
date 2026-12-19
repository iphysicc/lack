"""Cross-adapter regression checks using disposable brains and synthetic transcripts."""
import datetime
import json
import os
import sqlite3
import time
from unittest import mock

from lacklib import core, check, corrections, recall
from tests.test_hooks import Base, note_text
from tests.test_codex_adapter import load, HOOK


def var(value):
    return bytes([value]) if value < 128 else bytes([128 | value % 128]) + var(value >> 7)


def field(tag, data):
    return var(tag * 8 + 2) + var(len(data)) + data


class Recall(Base):
    def decision(self, name, status, desc):
        self.write("decisions/%s.md" % name, note_text(
            name, desc=desc, extra="status: %s\narea: alpha\nsource: owner\n" % status))

    def test_rejected_link_and_retired(self):
        self.write("notes/alpha.md", note_text("alpha") + "[[beta]]\n")
        self.good_note("beta")
        self.decision("old", "superseded", "retired option")
        self.decision("current", "rejected", "Rejected: add a cache")
        out = recall.suggest(self.brain, "alpha cache", "beta")
        self.assertIn("REJECTED", out)
        self.assertIn("add a cache", out)
        self.assertNotIn("retired option", out)
        self.assertLess(out.index("alpha.md"), out.index("beta.md"))
        self.assertIn("beta.md", recall.suggest(self.brain, "", "alpha"))

    def test_suggest_names_the_checkout_from_the_repo_map_line(self):
        # Seen live 2026-12-17: recall named the right note but not where the code lives; the session guessed a
        # path, grepped the whole home directory and only then read the note for it.
        (self.home / "proj").mkdir()
        self.write("notes/alpha.md", note_text("alpha") + "Repo map and gotchas: `~/proj/CLAUDE.md`.\n")
        self.write("notes/beta.md", note_text("beta") + "Repo map: `~/gone/CLAUDE.md`.\n")
        with mock.patch.dict(os.environ, {"HOME": str(self.home)}):
            self.assertIn("alpha.md`  (repo `~/proj`)", recall.suggest(self.brain, "alpha"))
            self.assertNotIn("(repo", recall.suggest(self.brain, "beta"))   # a checkout not on this machine

    def test_repo_once_then_full_read(self):
        path = self.make_repo("alpha") / "file"
        note = self.good_note("alpha")
        self.decision("current", "rejected", "Rejected: add a cache")
        self.assertIn("REJECTED", self.write_ev(str(path)).context)
        self.assertNotIn("REJECTED", self.write_ev(str(path)).context)
        self.assertIn("REJECTED", self.post("Read", file_path=str(note)).context)

    def test_config_and_conflict_scope(self):
        self.write(".local/config.json", '{"recall_repos":{"client":"alpha"}}')
        self.good_note("alpha")
        self.good_note("beta", desc="Always add a cache")
        self.decision("negative", "rejected", "Rejected: add a cache")
        self.assertIn("alpha.md", recall.suggest(self.brain, "", "client"))
        self.assertFalse(list(recall.conflicts(core.iter_notes(self.brain))))
        self.write("rules/general.md", note_text("general", typ="feedback") + "- Always add a cache.\n")
        self.assertIn("contradiction", [f.code for f in check.check(self.brain)])

    def test_freshness_override_and_invalid(self):
        old = (datetime.date.today() - datetime.timedelta(days=15)).isoformat()
        self.write(".local/config.json", '{"stale_days":{"notes":14}}')
        self.good_note("alpha", verified=old)
        self.good_note("beta", verified=old, extra="review_days: 30\n")
        self.good_note("gamma", verified=old, extra="review_days: 0\n")
        findings = check.check(self.brain)
        self.assertEqual([f.rel for f in findings if f.code == "stale"], ["notes/alpha.md"])
        self.assertIn("review-days", [f.code for f in findings])

    def test_compact_byte_budget(self):
        mod = load("codex_compact", HOOK)
        parts = ["## ~/.claude/CLAUDE.md\n\nImportant\n" + "x\n" * 8000,
                 "## Lack session start\n\nalert\n" + "z" * 5000,
                 "## MEMORY.md (Lack index)\n\n- [alpha](notes/alpha.md)\n" + "x" * 9000]
        out = mod.compact_start(parts)
        for word in ("Important", "alert", "alpha", "Compact startup", "lack summary"):
            self.assertIn(word, out)
        self.assertLessEqual(len(out.encode()), 7200)

    def test_cd_reads(self):
        from lacklib import shell_reads as mod
        note = self.good_note("alpha")
        for sep in (";", "&&", "\n"):
            cmd = 'cd "brain" %s head -4 notes/alpha.md' % sep
            self.assertEqual(mod.read_paths(cmd, str(self.tmp), str(self.root)), [str(note)])
        self.assertEqual(mod.read_paths("cd brain; cat ../other.md", str(self.tmp), str(self.root)), [])
        self.assertEqual(mod.HOME_LEAD.sub("H", "$HOME_REPO/a.md"), "$HOME_REPO/a.md")   # whole names only
        self.assertEqual(mod.HOME_LEAD.sub("H", "${HOME}/a.md"), "H/a.md")

    def test_correction_sources(self):
        now = int(time.time()) - 2
        stamp = datetime.datetime.fromtimestamp(now, datetime.timezone.utc).isoformat()
        def event(kind):
            return json.dumps({"timestamp": stamp, "type": "event_msg", "payload": {
                "type": "item_completed", "item": {"type": kind, "content": [
                    {"type": "text", "text": "wrong choice"}]}}})
        path = self.home / ".codex/sessions/2026/01/01/example.jsonl"
        path.parent.mkdir(parents=True)
        path.write_text("\n".join(["{", event("AgentMessage"), event("UserMessage")]))
        db = self.home / ".gemini/antigravity-cli/conversations/example.db"
        db.parent.mkdir(parents=True)
        conn = sqlite3.connect(str(db))
        try:
            conn.execute("create table steps(step_type,step_format,step_payload)")
            blob = b"\x08\x0e" + field(5, field(1, b"\x08" + var(now))) + field(19, field(2, b"wrong option"))
            for kind, body in [(14, b"bad"), (15, blob), (14, blob)]:
                conn.execute("insert into steps values (?,0,?)", (kind, body))
            conn.commit()
        finally:
            conn.close()
        with mock.patch.dict(os.environ, {"CODEX_HOME": str(self.home / ".codex")}):
            self.assertCountEqual([c.project for c in corrections.find(self.brain)], ["codex", "antigravity"])
            corrections.mark(self.brain)
            self.assertFalse(corrections.find(self.brain))
