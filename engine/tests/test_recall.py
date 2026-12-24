"""Cross-adapter regression checks using disposable brains and synthetic transcripts."""
import datetime
import json
import os
import sqlite3
import time
from unittest import mock

from lacklib import core, check, corrections, recall
from tests.test_hooks import Base, note_text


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

    def section(self, rel, heading, text, desc="d"):
        parts = rel[:-3].split("/")
        name = parts[1] if parts[0] == "skills" else parts[-1]
        return self.write(rel, note_text(name, desc=desc) + "## %s\n%s\n" % (heading, text))

    def rank(self, query):
        return recall.rank(list(core.iter_notes(self.brain)), self.brain.config(), query)

    def test_turkish_endings_fold_on_both_sides(self):
        for forms in ("yedek yedeği yedeğimiz yedekler yedekten",
                      "sunucu sunucuda sunucuların sunucusunda sunucudaki sunucudan",
                      "not notların notlarda", "kitap kitabı kitapta kitaplarında", "dizin dizini dizinde",
                      "adres adresi adreste", "ağaç ağacı ağaçlar"):
            self.assertEqual(len({frozenset(recall.tokens(w)) for w in forms.split()}), 1, forms)
        self.assertEqual(recall.tokens("yedeği"), recall.tokens("backup"))
        self.assertEqual(recall.tokens("evde"), {"evde"})       # a stem keeps at least three letters
        for pair in ("table tab", "handler hand", "update up", "note not", "domain dom", "mode mod"):
            a, b = pair.split()
            self.assertNotEqual(recall.tokens(a), recall.tokens(b), pair)

    def test_body_answers_what_no_description_says(self):
        self.section("notes/alpha.md", "Night work", "The greenhouse sprinkler runs from the northern tank.")
        self.section("notes/beta.md", "Kitaplık", "Eski kitaplar bodrumdaki dolapta duruyor.")
        out = recall.suggest(self.brain, "which tank feeds the sprinkler")
        self.assertIn("- `notes/alpha.md`  § `Night work`", out)
        self.assertNotIn("northern", out)                       # a locator, never note text
        self.assertIn("notes/beta.md", recall.suggest(self.brain, "kitabı hangi dolaba koyduk"))
        self.assertEqual(self.rank("sprinkler"), [])             # one shared word is not evidence
        self.assertEqual(self.rank("bugün which tank feeds the sprinkler"), ["alpha"])      # a date in passing
        for chatter in ("tamam devam", "selam", "teşekkürler eline sağlık", "ok thanks, go on", "what about this"):
            self.assertEqual(recall.suggest(self.brain, chatter), "", chatter)

    def test_headings_skip_code_and_long_sections_split(self):
        bullets = "\n".join("- ordinary line %d %s" % (i, "x" * 90) for i in range(30))
        self.section("notes/alpha.md", "Real", "```\n# fake heading\n```\n%s\n- copper kettle" % bullets)
        pieces = list(recall._sections(next(core.iter_notes(self.brain))))
        self.assertEqual({h for h, _ in pieces}, {"", "Real"})
        self.assertGreater(len(pieces), 3)
        self.assertIn("§ `Real`", recall.suggest(self.brain, "copper kettle"))

    def test_identifiers(self):
        self.section("notes/alpha.md", "Accepted", "GHSA-ab12-cd34-ef56 stays open; see D-68 and CVE-2026-1111.")
        self.section("notes/beta.md", "Paths", "`ntpath.isabs` changed, merge=union in src/tools/hooks.py, sk_live_x keys, v1.2.3")
        for query in ("GHSA-ab12-cd34-ef56", "GHSA-ab12 advisory", "ab12", "D-68 neydi", "cve-2026-1111"):
            self.assertEqual(self.rank(query)[:1], ["alpha"], query)
        for query in ("ntpath.isabs", "ntpath isabs", "merge=union", "hooks.py", "lib/hooks.py'de hata", "sk_live", "v1.2.3"):
            self.assertEqual(self.rank(query)[:1], ["beta"], query)
        for query in ("CVE-2026-2222", "D-69", "union"):
            self.assertEqual(self.rank(query), [], query)

    def test_decision_and_other_files_are_pointed_to(self):
        self.good_note("alpha")
        for i in range(5):
            self.decision("2026-01-0%d-other" % (i + 1), "active", "Unrelated choice %d" % i)
        self.decision("2025-01-01-kept", "active", "Keep the old way")
        path = self.root / "decisions/2025-01-01-kept.md"
        path.write_text(path.read_text(encoding="utf-8") + "The walnut veneer cracked.\n", encoding="utf-8")
        out = recall.suggest(self.brain, "walnut veneer")
        self.assertIn("notes/alpha.md", out)
        self.assertIn("Keep the old way", out)
        self.assertNotIn("cracked", out)
        self.section("skills/bake/SKILL.md", "Oven", "Preheat the ceramic stone.")
        self.section("machines/testhost/disk.md", "Mounts", "The violet volume holds archives.")
        self.section("machines/elsewhere/disk.md", "Mounts", "The orange volume holds archives.")
        self.write("open.md", "- 2026-01-02 @testhost Renew badge ZX-81\n- 2026-01-02 @elsewhere Renew badge ZX-82\n")
        shown = []
        self.assertIn("- `skills/bake/SKILL.md`  § `Oven`", recall.suggest(self.brain, "preheat ceramic", shown=shown))
        self.assertEqual(shown, ["skills/bake/SKILL"])           # what `skip` takes back
        self.assertEqual(recall.suggest(self.brain, "preheat ceramic", skip=shown), "")
        self.assertIn("machines/testhost/disk.md", recall.suggest(self.brain, "violet volume"))
        self.assertNotIn("elsewhere", recall.suggest(self.brain, "orange volume archives"))
        self.assertIn("- `open.md`", recall.suggest(self.brain, "ZX-81"))
        self.assertEqual(recall.suggest(self.brain, "ZX-82"), "")

    def test_long_paste_keeps_its_rarest_terms(self):
        for i in range(20):
            self.section("notes/filler%d.md" % i, "Part", "server started request finished worker process status")
        self.section("notes/alpha.md", "Crash", "The worker dies with frobnicate underflow.")
        paste = " ".join("server started request finished worker process status line%d" % i for i in range(30))
        self.assertEqual(self.rank(paste), [])
        self.assertEqual(self.rank(paste + " frobnicate underflow"), ["alpha"])

    def test_name_hits_keep_precedence_and_weak_ones_do_not(self):
        self.section("notes/alpha.md", "Intro", "nothing")
        self.section("notes/beta.md", "Kiln", "Alpha glaze firing schedule and cobalt ratio.")
        self.assertEqual(self.rank("alpha cobalt ratio firing")[:2], ["alpha", "beta"])
        self.section("notes/gamma.md", "Intro", "nothing", desc="weekly schedule of the ratio meeting")
        self.assertEqual(self.rank("cobalt glaze firing schedule ratio")[0], "beta")

    def test_limit_reports_only_printed_names(self):
        self.section("notes/alpha.md", "Kiln", "cobalt glaze ratio")
        self.section("notes/beta.md", "Kiln", "cobalt glaze ratio")
        shown = []
        out = recall.suggest(self.brain, "cobalt glaze", limit=110, shown=shown)
        self.assertLessEqual(len(out), 110)
        self.assertEqual(shown, ["alpha"])

    def test_holdout_is_reported_and_never_fails(self):
        self.section("notes/alpha.md", "Kiln", "cobalt glaze ratio")
        self.section("skills/bake/SKILL.md", "Oven", "Preheat the ceramic stone.")
        self.write(".local/recall-cases.json", '[{"query": "alpha", "expect": "alpha"}]')
        self.assertNotIn("Holdout", recall.benchmark(self.brain)[1])
        self.write(".local/recall-holdout.json", json.dumps([
            {"query": "cobalt glaze", "expect": "alpha"}, {"query": "preheat ceramic", "expect": "skills/bake/SKILL"},
            {"query": "selam", "expect": None}, {"query": "alpha", "expect": "missing"}]))
        code, text = recall.benchmark(self.brain)
        self.assertEqual(code, 0)
        self.assertIn("Holdout hit@1: 3/4\nHoldout hit@3: 3/4", text)
        self.assertIn("Holdout miss 4", text)
        self.assertTrue(text.splitlines()[-1].startswith("2/2 passed"))      # the session summary quotes this line
        self.write(".local/recall-holdout.json", "{")
        self.assertEqual(recall.benchmark(self.brain)[0], 0)
