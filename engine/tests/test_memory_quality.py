"""Recall and hook behavior on synthetic data. No external sessions or private content."""
import json
import re
import time
from unittest import mock

from lacklib import check, corrections, recall, usage
from tests.test_hooks import Base, note_text


class Quality(Base):
    def decision(self, name, area, desc, extra="", status="active"):
        self.write("decisions/%s.md" % name, note_text(
            name, desc=desc, extra="status: %s\narea: %s\nsource: owner\n%s" % (status, area, extra)))

    def names(self, text, cwd=""):
        return re.findall(r"notes/([\w-]+).md", recall.suggest(self.brain, text, cwd))

    def test_bilingual(self):
        examples = [
            ("usage-limits", "Shared usage limits", "KULLANIM LİMİTLERİ neydi", "usage limits"),
            ("payments", "Billing, refunds and checkout", "ödeme ve iade", "billing and refunds"),
            ("desktop", "Desktop terminal", "masaüstü uygulamasında terminal", "desktop terminal"),
            ("team-mobile", "Team mobile app notifications", "team mobil bildirimleri", "team mobile"),
            ("support-agent", "Customer support agent", "destek asistanı", "support assistant"),
            ("vpn-service", "VPN devices", "VPN'e cihaz ekleyelim", "add a device to vpn"),
        ]
        self.good_note("team")
        for name, desc, _, _ in examples:
            self.good_note(name, desc=desc)
        for name, _, tr, en in examples:
            for q in (tr, en, name):
                with self.subTest(q=q):
                    self.assertEqual(self.names(q)[:1], [name])
        self.assertEqual(self.names("bambaşka bir şey"), [])
        self.assertEqual(self.names("team"), ["team"])

    def test_path_mapping_and_task_override(self):
        for name in ("alpha", "beta", "gamma"):
            self.good_note(name)
        root = str(self.tmp / "mobile" / "client")
        self.write(".local/config.json", json.dumps({
            "recall_repos": {"client": "alpha", root: "beta"},
            "recall_aliases": {"gamma": ["hesap kurtarma"]}}))
        self.assertEqual(self.names("", root)[0], "beta")
        self.assertEqual(self.names("", str(self.tmp / "web/client"))[0], "alpha")
        self.assertEqual(self.names("hesap kurtarma", root)[0], "gamma")
        self.assertNotIn("beta", self.names("totally unrelated", root))
        self.assertEqual(self.names("", str(self.tmp / "mobile/client2")), [])

    def test_topic_from_current_decision_and_budget(self):
        self.good_note("alpha")
        self.decision("old", "alpha", "Archive violet widgets", "superseded_by: new\n", "superseded")
        self.decision("new", "alpha", "Use indigo containers", "supersedes: old\n")
        self.decision("other", "alpha", "Rejected: " + "abc " * 36, status="rejected")
        self.assertEqual(self.names("violet widgets"), [])
        self.assertEqual(self.names("indigo containers"), ["alpha"])
        text = recall.suggest(self.brain, "alpha", limit=160)
        self.assertLessEqual(len(text), 160)
        self.assertIn("Use indigo containers", text)
        self.assertNotIn("abc", text)
        self.assertIn("more", text)

    def test_retirement_across_areas(self):
        for name in ("alpha", "beta"):
            self.good_note(name)
        self.decision("new", "alpha", "The store now uses plans", "retires: store packs, voucher books\n")
        self.decision("old", "beta", "Store packs can be bought online")
        self.decision("valid", "beta", "Cloud packs can be bought online")
        found = [f.rel for f in check.check(self.brain) if f.code == "retired-topic"]
        self.assertEqual(found, ["decisions/old.md"])
        self.decision("old", "beta", "Store packs can be bought online", "superseded_by: new\n", "superseded")
        self.assertNotIn("retired-topic", [f.code for f in check.check(self.brain)])

    def test_multiple_predecessors_and_cycle(self):
        self.good_note("alpha")
        for name in ("old", "older"):
            self.decision(name, "alpha", "Previous", "superseded_by: new\n", "superseded")
        self.decision("new", "alpha", "Current", "supersedes: old, older\n")
        self.assertNotIn("decision-chain", [f.code for f in check.check(self.brain)])
        self.decision("new", "alpha", "Current", "superseded_by: old\n", "superseded")
        self.assertIn("decision-chain", [f.code for f in check.check(self.brain)])

    def test_shared_shell_reads(self):
        for name in ("alpha", "beta"):
            self.good_note(name)
            self.decision(name + "-choice", name, "Choose " + name)
        for agent in ("claude", "antigravity", "codex"):
            text = self.post("Bash", session=agent, agent=agent, cwd=str(self.root),
                             command="cat notes/{alpha,beta}.md").context
            for name in ("alpha", "beta"):
                self.assertIn("Choose " + name, text)
        self.post("Bash", cwd=str(self.root), command="head -1 notes/alpha.md")
        c = usage.counts(self.brain)
        self.assertEqual(c["read", "notes/alpha.md"], 3)
        self.assertEqual(c["partial", "notes/alpha.md"], 1)

    def test_skill_read_distinct_from_invocation(self):
        p = self.write("skills/demo/SKILL.md", "Example")
        self.post("Read", file_path=str(p))
        with mock.patch.object(usage, "_window_covered", return_value=True), \
                mock.patch.object(usage, "_old_enough", return_value=True):
            self.assertNotIn("demo", usage._skills_never_used(self.brain, 30))

        self.assertNotIn(("skill", "demo"), usage.counts(self.brain))
        self.assertIn("demo 1", usage.report(self.brain))

    def test_nested_review_days(self):
        self.write("notes/example.md", note_text("example").replace("  type: project", "  type: project\n  review_days: 0"))
        self.assertIn("review-days", [f.code for f in check.check(self.brain)])

    def test_adapter_receipts_are_scoped_to_session_and_turn(self):
        now = int(time.time())
        self.write("rules/general.md", note_text("general", typ="feedback"))
        for agent, prefix in (("antigravity", "agy_"), ("codex", "codex_")):
            self.post("Write", agent=agent, session=prefix + "example", file_path=str(self.root / "rules/general.md"))
            turns = [(agent, "example", now - 20, "wrong choice"),
                     (agent, "example", now - 10, "wrong colour"),
                     (agent, "other", now - 5, "wrong size")]
            with mock.patch("lacklib.transcripts.turns", return_value=turns):
                self.assertEqual([r.text for r in corrections.recorded(self.brain)], ["wrong colour"])
                self.assertCountEqual([c.text for c in corrections.find(self.brain)], ["wrong choice", "wrong size"])

    def test_private_examples_fail_closed(self):
        self.good_note("alpha")
        self.assertEqual(recall.benchmark(self.brain)[0], 2)
        path = ".local/recall-cases.json"
        self.write(path, json.dumps([{"query": "unrelated", "expect": None}]))
        self.assertEqual(recall.benchmark(self.brain)[0], 0)
        self.write(path, json.dumps([{"query": "unrelated", "expect": "alpha"}]))
        self.assertEqual(recall.benchmark(self.brain)[0], 1)
        self.write(path, "[]")
        self.assertEqual(recall.benchmark(self.brain)[0], 2)

    def test_decision_preview_balances_status_without_dropping_topic_hit(self):
        self.good_note("example")
        for i in range(4):
            self.decision("option-%d" % i, "example", "Rejected: variant %d" % i, status="rejected")
        for label in ("one", "two", "three"):
            self.decision(label, "example", "Current theme " + label)
        default = recall.suggest(self.brain, "example")
        self.assertIn("REJECTED", default)
        self.assertIn("ACTIVE", default)
        self.assertEqual(recall.suggest(self.brain, "example theme").count("ACTIVE"), 3)

    def test_alias_does_not_override_an_exact_name(self):
        self.good_note("client")
        self.good_note("other")
        self.write(".local/config.json", '{"recall_aliases":{"other":["client"]}}')
        self.assertEqual(self.names("client")[0], "client")
