import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from lacklib import check, core, index

TODAY = "2026-11-30"


def fm(name, desc="A description", typ="project", extra=""):
    return "---\nname: %s\ndescription: %s\nmetadata:\n  type: %s\n%s---\n" % (name, desc, typ, extra)


class CheckBase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.brain = core.Brain(self.root, host="alpha")
        p = mock.patch.object(core, "today", return_value=TODAY)
        p.start()
        self.addCleanup(p.stop)

    def write(self, rel, text):
        p = self.root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")

    def note(self, name, body="Body\n", desc="A description", typ="project", verified=TODAY, extra=""):
        self.write("notes/%s.md" % name, fm(name, desc, typ, "verified: %s\n%s" % (verified, extra)) + body)

    def decision(self, name, status="active", area="global", source="owner", extra=""):
        self.write("decisions/%s.md" % name, fm(name, "Decided", "project",
                   "status: %s\narea: %s\nsource: %s\n%s" % (status, area, source, extra)) + "Body\n")

    def run_check(self, **kw):
        return check.check(self.brain, **kw)

    def codes(self, rel=None, **kw):
        return [f.code for f in self.run_check(**kw) if rel is None or f.rel == rel]

    def assertFlags(self, code, rel=None, **kw):
        self.assertIn(code, self.codes(rel, **kw), check.format_findings(self.run_check(**kw)))

    def assertNotFlags(self, code, rel=None, **kw):
        self.assertNotIn(code, self.codes(rel, **kw), check.format_findings(self.run_check(**kw)))


class CleanTests(CheckBase):
    def test_empty_brain_is_clean(self):
        self.assertEqual(check.format_findings(self.run_check()), check.CLEAN_MESSAGE)

    def test_valid_brain_is_clean(self):
        self.note("alpha-note", "See [[beta-note]] and [x](beta-note.md).\n")
        self.note("beta-note")
        self.write("me/profile.md", fm("profile", typ="user"))
        self.write("rules/r.md", fm("r", typ="feedback"))
        self.write("skills/s/SKILL.md", "---\nname: s\ndescription: A skill\n---\nSteps\n")
        self.write("open.md", "# Open\n- 2026-11-25 ask something\n")
        self.write("README.md", "Readme\n")
        index.write_index(self.brain)
        self.assertEqual(check.format_findings(self.run_check()), check.CLEAN_MESSAGE)


class LayoutTests(CheckBase):
    def test_stray_markdown_in_root(self):
        self.write("stray.md", "x\n")
        fs = [f for f in self.run_check() if f.code == "layout"]
        self.assertEqual([f.rel for f in fs], ["stray.md"])
        self.assertIn("notes/", fs[0].message)

    def test_unknown_entry(self):
        (self.root / "junk").mkdir()
        self.assertFlags("layout", "junk")

    def test_allowed_entries_pass(self):
        for d in ("notes", "engine", ".local", ".git"):
            (self.root / d).mkdir()
        for f in ("README.md", "open.md", ".gitignore"):
            self.write(f, "x\n")
        self.assertNotFlags("layout")

    def test_atomic_write_temp_file_ignored(self):
        self.write(".MEMORY.md.tmp.123", "x")
        self.assertNotFlags("layout")


class FrontmatterTests(CheckBase):
    def test_missing_frontmatter(self):
        self.write("notes/a.md", "no frontmatter\n")
        self.assertFlags("frontmatter", "notes/a.md")

    def test_unclosed_and_bad_line(self):
        self.write("notes/a.md", "---\nname: a\n")
        self.assertFlags("frontmatter", "notes/a.md")
        self.write("notes/b.md", "---\nname: b\nthis is wrong\n---\n")
        self.assertFlags("frontmatter", "notes/b.md")

    def test_missing_fields(self):
        self.write("notes/a.md", "---\nverified: %s\n---\n" % TODAY)
        msgs = " ".join(f.message for f in self.run_check() if f.code == "frontmatter")
        self.assertIn("`name`", msgs)
        self.assertIn("`description`", msgs)
        self.assertIn("`metadata.type`", msgs)

    def test_complete_frontmatter_passes(self):
        self.note("a")
        self.assertNotFlags("frontmatter")

    def test_skill_needs_no_type(self):
        self.write("skills/s/SKILL.md", "---\nname: s\ndescription: d\n---\n")
        self.assertEqual(self.codes(), [])


class NameTests(CheckBase):
    def test_name_mismatch(self):
        self.write("notes/a.md", fm("b") + "verified: x\n")
        self.assertFlags("name-mismatch", "notes/a.md")

    def test_name_matches(self):
        self.note("a")
        self.assertNotFlags("name-mismatch")

    def test_skill_name_uses_directory(self):
        self.write("skills/real/SKILL.md", "---\nname: other\ndescription: d\n---\n")
        self.assertFlags("name-mismatch", "skills/real/SKILL.md")
        self.write("skills/ok/SKILL.md", "---\nname: ok\ndescription: d\n---\n")
        self.assertNotFlags("name-mismatch", "skills/ok/SKILL.md")

    def test_name_format(self):
        self.write("notes/Bad_Name.md", fm("Bad_Name"))
        self.assertFlags("name-format", "notes/Bad_Name.md")
        self.note("good-name")
        self.assertNotFlags("name-format", "notes/good-name.md")

    def test_decision_name_format(self):
        self.decision("no-date")
        self.assertFlags("name-format", "decisions/no-date.md")
        self.decision("2026-11-01-ok")
        self.assertNotFlags("name-format", "decisions/2026-11-01-ok.md")

    def test_name_duplicate_across_dirs(self):
        self.note("same")
        self.write("me/other.md", fm("same", typ="user"))
        self.assertFlags("name-duplicate", "notes/same.md")
        self.assertFlags("name-duplicate", "me/other.md")

    def test_skill_name_may_equal_note_name(self):
        self.note("same")
        self.write("skills/same/SKILL.md", "---\nname: same\ndescription: d\n---\n")
        self.assertNotFlags("name-duplicate")


class TypeDescriptionTests(CheckBase):
    def test_type_not_allowed(self):
        self.note("a", typ="feedback")
        self.assertFlags("type", "notes/a.md")
        self.write("rules/r.md", fm("r", typ="project"))
        self.assertFlags("type", "rules/r.md")

    def test_type_allowed(self):
        self.note("a", typ="reference")
        self.write("machines/alpha/m.md", fm("m", typ="reference", extra="verified: %s\n" % TODAY))
        self.assertNotFlags("type")

    def test_description_empty_and_long(self):
        self.note("a", desc="")
        self.assertFlags("description", "notes/a.md")
        self.note("b", desc="x" * (core.MAX_DESCRIPTION + 1))
        self.assertFlags("description", "notes/b.md")

    def test_description_at_limit_passes(self):
        self.note("a", desc="x" * core.MAX_DESCRIPTION)
        self.assertNotFlags("description")


class LanguageTests(CheckBase):
    def test_other_latin_letters_flagged_but_symbols_are_not(self):
        self.note("a", "a café nearby\n")
        self.assertFlags("language", "notes/a.md")
        self.note("a", "arrows → and dashes — are fine\n")
        self.assertNotFlags("language")

    def test_english_only_can_be_turned_off(self):
        self.brain.ensure_local()
        (self.brain.local / "config.json").write_text('{"english_only": false}', encoding="utf-8")
        self.note("a", "bir şey var\n")
        self.assertNotFlags("language")

    def test_turkish_outside_quotes_reported_once_with_line(self):
        self.note("a", "fine\nbir şey var\nbaşka şey\n")
        fs = [f for f in self.run_check() if f.code == "language"]
        self.assertEqual(len(fs), 1)
        self.assertIn("line 9", fs[0].message)   # 7 frontmatter lines + 1 + first body line

    def test_quotes_backticks_and_fences_allowed(self):
        self.note("a", 'He said "şöyle" and `ığ` ok\n```\nşey burada\n```\n~~~\nçok\n~~~\n')
        self.assertNotFlags("language")

    def test_unclosed_quote_line_still_flagged(self):
        self.note("a", "plain ş text\n")
        self.assertFlags("language", "notes/a.md")


class LinkTests(CheckBase):
    def test_missing_wikilink(self):
        self.note("a", "See [[ghost]].\n")
        self.assertFlags("link", "notes/a.md")

    def test_existing_wikilink_note_and_skill(self):
        self.note("b")
        self.write("skills/s/SKILL.md", "---\nname: s\ndescription: d\n---\n")
        self.note("a", "[[b]] [[s]] [[b|alias]] [[b#heading]]\n")
        self.assertNotFlags("link")

    def test_wikilinks_in_code_ignored(self):
        self.note("a", "`[[ghost]]`\n```\n[[ghost2]]\n```\n")
        self.assertNotFlags("link")

    def test_markdown_link_missing_and_present(self):
        self.note("a", "[x](nope.md) and [y](b.md)\n")
        self.note("b")
        msgs = [f.message for f in self.run_check() if f.code == "link"]
        self.assertEqual(len(msgs), 1)
        self.assertIn("nope.md", msgs[0])

    def test_markdown_link_relative_to_file_dir_with_anchor(self):
        self.write("decisions/2026-11-01-x.md", fm("2026-11-01-x", "d", "project",
                   "status: active\narea: global\nsource: owner\n") + "[n](../notes/b.md#sec)\n")
        self.note("b")
        self.assertNotFlags("link")

    def test_markdown_links_skipped_forms(self):
        self.note("a", "[a](https://x.y/z) [b](#top) [c](/abs) [d](~/home) [e](mailto:x@y.z) "
                       "`[f](gone.md)`\n```\n[g](gone2.md)\n```\n")
        self.assertNotFlags("link")


class SizeTests(CheckBase):
    def test_note_too_big_and_ok(self):
        self.note("a", "x" * core.BUDGET_NOTE + "\n")
        self.assertFlags("size", "notes/a.md")
        self.note("b", "short\n")
        self.assertNotFlags("size", "notes/b.md")

    def test_skill_too_big(self):
        self.write("skills/s/SKILL.md", "---\nname: s\ndescription: d\n---\n" + "x" * core.BUDGET_SKILL)
        self.assertFlags("size", "skills/s/SKILL.md")

    def test_rules_total(self):
        half = "x" * (core.BUDGET_RULES_TOTAL // 2 + 100)
        self.write("rules/a.md", fm("a", typ="feedback") + half)
        self.assertNotFlags("size", "")
        self.write("rules/b.md", fm("b", typ="feedback") + half)
        self.assertFlags("size", "")

    def test_index_size(self):
        for i in range(core.BUDGET_INDEX_LINES + 5):
            self.note("n%03d" % i)
        self.assertFlags("size", "MEMORY.md")


class VerifiedTests(CheckBase):
    def test_missing_verified(self):
        self.write("notes/a.md", fm("a"))
        self.assertFlags("verified", "notes/a.md")
        self.write("machines/alpha/m.md", fm("m"))
        self.assertFlags("verified", "machines/alpha/m.md")

    def test_invalid_verified(self):
        self.note("a", verified="2026-13-99")
        self.assertFlags("verified", "notes/a.md")

    def test_present_verified_and_not_needed_elsewhere(self):
        self.note("a")
        self.write("me/p.md", fm("p", typ="user"))
        self.assertNotFlags("verified")

    def test_stale_full_only(self):
        self.note("a", verified="2026-01-01")
        self.assertFlags("stale", "notes/a.md")
        self.assertNotFlags("stale", fast=True)

    def test_sixty_days_exactly_is_not_stale(self):
        self.note("a", verified="2026-10-01")   # 60 days before 2026-11-30
        self.assertNotFlags("stale")

    def test_other_machine_not_stale_but_still_needs_verified(self):
        self.write("machines/beta/m.md", fm("m", extra="verified: 2020-01-01\n"))
        self.assertNotFlags("stale")


class DecisionTests(CheckBase):
    def test_valid_decision_clean(self):
        self.decision("2026-11-01-a")
        self.assertEqual([c for c in self.codes() if c.startswith("decision")], [])

    def test_status(self):
        self.decision("2026-11-01-a", status="maybe")
        self.assertFlags("decision-status")

    def test_area(self):
        self.decision("2026-11-01-a", area="ghost")
        self.assertFlags("decision-area")
        self.note("real")
        self.decision("2026-11-02-b", area="real")
        self.assertNotFlags("decision-area", "decisions/2026-11-02-b.md")
        self.decision("2026-11-03-c", area="lack")
        self.assertNotFlags("decision-area", "decisions/2026-11-03-c.md")

    def test_source(self):
        self.decision("2026-11-01-a", source="bot")
        self.assertFlags("decision-source")

    def test_chain_valid(self):
        self.decision("2026-11-01-old", status="superseded", extra="superseded_by: 2026-11-02-new\n")
        self.decision("2026-11-02-new", extra="supersedes: 2026-11-01-old\n")
        self.assertNotFlags("decision-chain")

    def test_chain_supersedes_missing_target(self):
        self.decision("2026-11-02-new", extra="supersedes: 2026-11-01-ghost\n")
        self.assertFlags("decision-chain")

    def test_chain_target_not_marked(self):
        self.decision("2026-11-01-old")
        self.decision("2026-11-02-new", extra="supersedes: 2026-11-01-old\n")
        self.assertFlags("decision-chain", "decisions/2026-11-02-new.md")

    def test_superseded_needs_superseded_by(self):
        self.decision("2026-11-01-old", status="superseded")
        self.assertFlags("decision-chain")
        self.decision("2026-11-01-old", status="superseded", extra="superseded_by: 2026-11-09-ghost\n")
        self.assertFlags("decision-chain")


class ReviewAtTests(CheckBase):
    def test_invalid(self):
        self.note("a", extra="review_at: soon\n")
        self.assertFlags("review-at", "notes/a.md")

    def test_valid(self):
        self.note("a", extra="review_at: 2026-12-15\n")
        self.assertNotFlags("review-at")


class OpenTests(CheckBase):
    def test_bad_bullet(self):
        self.write("open.md", "- no date here\n- 2026-11-29 fine\n")
        fs = [f for f in self.run_check() if f.code == "open-item"]
        self.assertEqual(len(fs), 1)
        self.assertIn("Line 1", fs[0].message)

    def test_prose_and_headings_ignored(self):
        self.write("open.md", "# Open items\n\nSome prose.\n- 2026-11-29 fine\n  - nested note\n")
        self.assertNotFlags("open-item")

    def test_stale_full_only(self):
        self.write("open.md", "- 2026-10-01 old thing\n")
        self.assertFlags("open-stale", "open.md")
        self.assertNotFlags("open-stale", fast=True)

    def test_unknown_machine_tag(self):
        self.write("open.md", "- 2026-11-29 @ghost do it\n- 2026-11-29 @alpha ok\n")
        self.write("machines/alpha/x.md", fm("x", extra="verified: %s\n" % TODAY))
        fs = [f for f in self.run_check() if f.code == "open-item"]
        self.assertEqual(len(fs), 1)
        self.assertIn("Line 1", fs[0].message)
        self.assertIn("@ghost", fs[0].message)
        self.assertIn("drop the tag", fs[0].message)

    def test_stale_item_for_another_machine_is_not_flagged(self):
        self.write("machines/beta/x.md", fm("x", extra="verified: %s\n" % TODAY))
        self.write("open.md", "- 2026-10-01 @beta old thing\n")
        self.assertNotFlags("open-stale")
        self.write("machines/alpha/x.md", fm("x", extra="verified: %s\n" % TODAY))
        self.write("open.md", "- 2026-10-01 @alpha old thing\n")
        self.assertFlags("open-stale", "open.md")

    def test_long_headline(self):
        self.write("open.md", "- 2026-11-29 " + "x" * 141 + "\n- 2026-11-29 " + "y" * 140 + ". " + "z" * 300 + "\n")
        for fast in (False, True):
            fs = [f for f in self.run_check(fast=fast) if f.code == "open-headline"]
            self.assertEqual(len(fs), 1)
            self.assertIn("Line 1: the first sentence is 141 characters (max 140)", fs[0].message)

    def test_thirty_days_exactly_is_not_stale(self):
        self.write("open.md", "- 2026-10-31 thing\n")
        self.assertNotFlags("open-stale")


class RepoMapTests(CheckBase):
    def setUp(self):
        super().setUp()
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.cfg = {}

    def config(self, **kw):
        import json
        self.cfg = dict({"repos": [str(self.repo)]}, **kw)
        self.write(".local/config.json", json.dumps(self.cfg))

    def test_size_with_import(self):
        (self.repo / "CLAUDE.md").write_bytes(b"x" * 100 + b"\n@AGENTS.md\n@missing.md\n")   # bytes: write_text adds CR on Windows
        (self.repo / "AGENTS.md").write_bytes(b"y" * 50)
        self.assertEqual(check.repo_map_size(str(self.repo)), 100 + len("\n@AGENTS.md\n@missing.md\n") + 50)

    def test_only_agents_md(self):
        (self.repo / "AGENTS.md").write_bytes(b"y" * 70)
        self.assertEqual(check.repo_map_size(str(self.repo)), 70)

    def test_no_map_or_no_repo(self):
        self.assertIsNone(check.repo_map_size(str(self.repo)))
        self.assertIsNone(check.repo_map_size(str(self.root / "nope")))

    def test_import_outside_repo_is_ignored(self):
        (self.root / "other.md").write_bytes(b"z" * 500)
        (self.repo / "CLAUDE.md").write_bytes(b"@../other.md\n")
        self.assertEqual(check.repo_map_size(str(self.repo)), len("@../other.md\n"))

    def test_over_default_limit_is_flagged(self):
        (self.repo / "CLAUDE.md").write_bytes(b"a" * 18000 + b"\n@AGENTS.md\n")
        (self.repo / "AGENTS.md").write_bytes(b"b" * 1000)
        self.config()
        fs = [f for f in self.run_check() if f.code == "repo-map-size"]
        self.assertEqual(len(fs), 1)
        self.assertEqual(fs[0].rel, str(self.repo))
        self.assertIn("The repo map is 19012 bytes (max 18432).", fs[0].message)
        self.assertIn(str(self.repo), check.format_findings(fs))

    def test_under_limit_is_clean(self):
        (self.repo / "CLAUDE.md").write_bytes(b"a" * 18432)
        self.config()
        self.assertNotFlags("repo-map-size")

    def test_custom_limit(self):
        (self.repo / "CLAUDE.md").write_bytes(b"a" * 200)
        self.config(repo_map_max_bytes=100)
        self.assertFlags("repo-map-size")
        self.config(repo_map_max_bytes=300)
        self.assertNotFlags("repo-map-size")

    def test_bad_limit_falls_back_to_default(self):
        (self.repo / "CLAUDE.md").write_bytes(b"a" * 200)
        for bad in (0, -5, "100", 1.5, True, None):
            self.config(repo_map_max_bytes=bad)
            self.assertNotFlags("repo-map-size")
        (self.repo / "CLAUDE.md").write_bytes(b"a" * 20000)
        self.config(repo_map_max_bytes="100")
        self.assertFlags("repo-map-size")

    def test_missing_repo_and_label_form(self):
        import json
        self.write(".local/config.json", json.dumps({"repos": [str(self.root / "nope"), 5, str(self.repo) + "|label"]}))
        (self.repo / "CLAUDE.md").write_bytes(b"a" * 20000)
        fs = [f for f in self.run_check() if f.code == "repo-map-size"]
        self.assertEqual([f.rel for f in fs], [str(self.repo)])

    def test_fast_mode_skips(self):
        (self.repo / "CLAUDE.md").write_bytes(b"a" * 20000)
        self.config()
        self.assertFlags("repo-map-size")
        self.assertNotFlags("repo-map-size", fast=True)

    def test_missing_config_repos_and_recall_repos(self):
        import json
        missing = str(self.root / "gone-repo")
        missing_recall = str(self.root / "gone-recall")
        self.write(".local/config.json", json.dumps({
            "repos": [missing, str(self.repo) + "|label"],
            "recall_repos": {missing_recall: "area", "bare-name": "area", str(self.repo): "area"},
        }))
        fs = [f for f in self.run_check() if f.code == "missing-repo"]
        self.assertEqual(len(fs), 2)
        msgs = " ".join(f.message for f in fs)
        self.assertIn(missing, msgs)
        self.assertIn(missing_recall, msgs)
        self.assertNotIn("bare-name", msgs)
        self.assertNotFlags("missing-repo", fast=True)


class WiderSecretScanTests(unittest.TestCase):
    """Every fake secret is assembled from pieces so this file itself passes the scan."""

    BODY = "a1B2c3D4e5"

    def hex(self, n):
        return ("0a1b2c3d" * 20)[:n]

    def pad(self, n):
        return (self.BODY * 12)[:n]

    def assertFlagged(self, samples):
        for s in samples:
            self.assertTrue(core.SECRET_RE.search(s), s[:24])

    def assertText(self, samples):
        for s in samples:
            self.assertFalse(core.SECRET_RE.search(s), s)

    def test_url_credentials(self):
        pw = "Zq8" + "vT3mLp0"
        self.assertFlagged(["htt" + "ps://deploy:" + pw + "@git.example.com/x.git",
                            "ft" + "p://u:" + pw + "@10.0.0.1/"])
        self.assertText(["https://user:pass@host/x", "https://USER:PASSWORD@host", "https://u:<password>@host",
                         "https://u:$DB_PASS@host", "https://x-access-token:${GH_TOKEN}@github.com/o/r",
                         "https://u:xxxxxxxxxx@host", "https://u:**********@host", "https://u:...@host",
                         "https://u:your-password@host", "http://localhost:3000/@vite/client"])

    def test_authorization_headers(self):
        self.assertFlagged(["Authorization: Ba" + "sic " + "dXNlcjpodW50ZXIy",
                            "Authorization: to" + "ken " + self.pad(24)])
        self.assertText(["Authorization: Basic <base64>", "Authorization: Basic authentication",
                         "Authorization: Basic BASE64ENCODEDCREDENTIALS", "Authorization: token $GH_TOKEN",
                         "Authorization: token YOUR_PERSONAL_ACCESS_TOKEN"])

    def test_command_line_credentials(self):
        pw = "hunt" + "er2024x"
        self.assertFlagged(["cu" + "rl -u admin:" + pw + " https://x", "cu" + "rl -s --user 'admin:" + pw + "' x",
                            "ssh" + "pass -p " + pw + " ssh h", "mys" + "ql -u root -p" + pw + " db",
                            "mys" + "qldump --pass" + "word=" + pw, "tool --pass" + "word " + pw,
                            "docker log" + "in -u me -p " + pw, "redis-" + "cli -a " + pw + " ping"])
        self.assertText(["curl -u admin:$PASS https://x", "curl -u user:password https://x",
                         "curl -u <user>:<password> url", "sshpass -p \"$SSH_PASS\" ssh h",
                         "mysql -u root -p dbname", "mysql -u root -p", "the --password argument is required",
                         "tool --password-stdin < ~/.secrets/pw1", "docker login -p ${TOKEN_VALUE_1}",
                         "docker run --user 1000:1000 img", "redis-cli -a \"$REDIS_PASSWORD\" ping"])

    def test_provider_tokens(self):
        a = self.pad
        h = self.hex
        self.assertFlagged([
            "wh" + "sec_" + a(32), "https://hooks.sl" + "ack.com/services/T" + "0" * 8 + "/B" + "1" * 8 + "/" + a(24),
            "GOC" + "SPX-" + a(28), "sb_" + "secret_" + a(24), "sb" + "p_" + h(40), "xa" + "i-" + a(80),
            "r" + "8_" + a(37), "nv" + "api-" + a(64), "dc" + "kr_pat_" + a(27), "do" + "p_v1_" + h(64),
            "sh" + "pat_" + h(32), "py" + "pi-AgEI" + a(60), "AGE-SECRET" + "-KEY-1" + "Q" * 58,
            "S" + "K" + h(32), "lin" + "_api_" + a(40), "nt" + "n_" + "1" * 11 + a(35),
            "sec" + "ret_" + a(43), "snt" + "rys_" + a(60),
        ])
        self.assertText(["the whsec_ prefix marks a Stripe webhook secret", "hooks.slack.com/services/T.../B.../...",
                         "GOCSPX-<value>", "sbp_ tokens", "xai-grok-beta", "r8_model", "nvapi-...", "SK" + "0" * 8,
                         "secret_santa_list_for_the_whole_office_party_2026", "ntn_ token", "AGE-SECRET-KEY-1..."])

    def test_query_string_and_account_key(self):
        v = self.pad(24)
        self.assertFlagged(["https://h/p?access_" + "token=" + v, "https://h/p?a=1&s" + "ig=" + v,
                            "https://h/p?api_" + "key=" + v, "Account" + "Key=" + self.pad(86) + "=="])
        self.assertText(["https://h/p?access_token=<token>", "https://h/p?token=$TOKEN",
                         "https://h/p?sig=YOUR_SIGNATURE_GOES_HERE_1", "https://h/p?page=2&sort=name",
                         "AccountKey=<key>"])

    def test_assignments(self):
        v = self.pad(24)
        self.assertFlagged(["db_pass" + "word=" + v, "api" + 'Key: "' + v + '"', '"api_' + 'key": "' + v + '"',
                            "client_sec" + "ret: " + v, "par" + "ola: " + v, "\u015fif" + "re = " + v,
                            "aws_secret_access_" + "key = " + "wJalr7/K3MDENG+bPxRfiCY9"])
        self.assertText([
            "set the password: see the vault", "api_key: <value>", "api_key: $API_KEY_FROM_VAULT_1",
            "api_key: ${UPSTREAM_KEY_2}", "api_key: OPENAI_API_KEY_V2_PROD", "ssh_key: ~/.ssh/id_ed25519",
            "ssh_key=/home/u/.ssh/id_ed25519", "ssh_key: ./keys/deploy2", "key: keys/prod/server2",
            "token: https://example.com/oauth2/token", "api_key: `config/keys2`", "`api_key`: see note 12",
            "secret: process.env.SECRET_V2", "key: settings-2026-profile-v2", "secret: rotate-every-90-days",
            "cache_key: " + v, "publishableKey: " + v, "NEXT_PUBLIC_site_key=" + v,
            "password: short1", "max_tokens: 4096", "key: getKeyFromVault2()",
        ])

    def test_evm_private_key_needs_its_name(self):
        h = "0x" + self.hex(64)
        self.assertFlagged(["Private " + "key: " + h, "priv" + "key " + h, h + " is the private " + "key"])
        self.assertText(["tx " + h, "keccak hash: " + h, "the secret is out: contract 0x" + self.hex(40)])

    def test_long_lines_finish_quickly(self):
        start = time.time()
        for s in ("a" * 5000, "=" * 5000, "a=" * 2500, "key" * 1700, "curl " * 1000, "://a:" * 1000,
                  "password: " * 500, "a-" * 2500):
            core.SECRET_RE.search(s)
        self.assertLess(time.time() - start, 5)


class ScanBlockingTests(unittest.TestCase):
    def test_secret_families_flagged_without_echo(self):
        samples = [
            "sk-ant-" + "A" * 20,
            "AKIA" + "B" * 16,
            "-----BEGIN " + "RSA PRIVATE KEY-----",
            "gh" + "p_" + "c" * 30,
            "postgres" + "://user:" + "p" * 12 + "@host/db",
        ]
        for s in samples:
            fs = check.scan_blocking("notes/a.md", "ok\nkey = %s\n" % s)
            self.assertEqual(len(fs), 1, s[:8])
            self.assertTrue(fs[0].blocking)
            self.assertIn("line(s) 2", fs[0].message)
            self.assertNotIn(s[:12], fs[0].message)

    def test_secret_in_fenced_block_still_flagged(self):
        s = "sk-ant-" + "A" * 20
        self.assertEqual(len(check.scan_blocking("a.md", "```\n%s\n```\n" % s)), 1)

    def test_conflict_markers(self):
        text = "a\n" + "<" * 7 + " HEAD\nmine\n" + "=" * 7 + "\ntheirs\n" + ">" * 7 + " other\n"
        fs = check.scan_blocking("a.md", text)
        self.assertEqual(len(fs), 1)
        self.assertIn("2, 4, 6", fs[0].message)

    def test_bare_equals_alone_is_a_heading_underline(self):
        self.assertEqual(check.scan_blocking("a.md", "Title\n=======\ntext\n"), [])

    def test_start_marker_in_fence_is_flagged_but_bare_equals_in_fence_is_not(self):
        # changed in fix set 2.3: a fence no longer hides <<<<<<< / >>>>>>> lines (a conflict inside a
        # code block is still a conflict); a bare ======= alone inside a fence is documentation
        text = "```\n" + "<" * 7 + " HEAD\n```\n"
        self.assertEqual(len(check.scan_blocking("a.md", text)), 1)
        self.assertEqual(check.scan_blocking("a.md", "```\n" + "=" * 7 + "\n```\n"), [])

    def test_hidden_unicode(self):
        fs = check.scan_blocking("a.md", "ok\nzero\u200bwidth\n")
        self.assertEqual(len(fs), 1)
        self.assertIn("line(s) 2", fs[0].message)
        self.assertTrue(fs[0].blocking)

    def test_bom_at_start_allowed_but_not_later(self):
        self.assertEqual(check.scan_blocking("a.md", "\ufeffhello\n"), [])
        self.assertEqual(len(check.scan_blocking("a.md", "hello\n\ufeffworld\n")), 1)

    def test_clean_text(self):
        self.assertEqual(check.scan_blocking("a.md", "plain text\nsk-ant is a prefix\n"), [])


class AllFormatCharactersTests(unittest.TestCase):
    """S2.8: every Unicode format character (category Cf) is hidden text, plus the blank-looking fillers."""

    def blocked(self, ch):
        return any(f.blocking for f in check.scan_blocking("a.md", "before %s after\n" % ch))

    def test_every_format_character_is_blocked(self):
        import unicodedata
        missed = [hex(cp) for cp in range(0x110000)
                  if unicodedata.category(chr(cp)) == "Cf" and cp != 0xFEFF and not self.blocked(chr(cp))]
        self.assertEqual(missed, [])

    def test_blank_looking_characters_are_blocked(self):
        for cp in (0x115F, 0x1160, 0x17B4, 0x17B5, 0x180E, 0x2800, 0x3164, 0xFFA0):
            self.assertTrue(self.blocked(chr(cp)), hex(cp))

    def test_bom_only_at_file_start_and_fe0f_allowed(self):
        self.assertEqual(check.scan_blocking("a.md", chr(0xFEFF) + "text\n"), [])
        self.assertTrue(self.blocked(chr(0xFEFF)))
        self.assertFalse(self.blocked(chr(0xFE0F)))

    def test_ordinary_text_is_not_flagged(self):
        text = "caf\u00e9 \u00e7\u011f\u0131\u00f6\u015f\u00fc \u2192 \u201cquoted\u201d \u4e2d\u6587 \U0001F600 \u0e01\u0e32\n"
        self.assertEqual(check.scan_blocking("a.md", text), [])

    def test_message_names_the_line_and_never_echoes_the_character(self):
        f = check.scan_blocking("a.md", "ok\nbad %s line\n" % chr(0x0600))[0]
        self.assertIn("line(s) 2", f.message)
        self.assertNotIn(chr(0x0600), f.message)


class BlockingInCheckTests(CheckBase):
    def test_note_skill_open_readme_scanned(self):
        secret = "sk-ant-" + "A" * 20
        self.note("a", "%s\n" % secret)
        self.write("skills/s/SKILL.md", "---\nname: s\ndescription: d\n---\n%s\n" % secret)
        self.write("open.md", "- 2026-11-29 %s\n" % secret)
        self.write("README.md", "%s\n" % secret)
        rels = {f.rel for f in self.run_check() if f.code == "blocking"}
        self.assertEqual(rels, {"notes/a.md", "skills/s/SKILL.md", "open.md", "README.md"})
        self.assertTrue(all(f.blocking for f in self.run_check() if f.code == "blocking"))

    def test_no_blocking_when_clean(self):
        self.note("a")
        self.assertNotFlags("blocking")


class DeadPathTests(CheckBase):
    def setUp(self):
        super().setUp()
        self.home = self.root / "fakehome"
        self.home.mkdir()
        (self.home / "exists").mkdir()
        p = mock.patch.dict(os.environ, {"HOME": str(self.home), "USERPROFILE": str(self.home)})
        p.start()
        self.addCleanup(p.stop)

    def config(self, **cfg):
        import json
        self.write(".local/config.json", json.dumps(cfg))

    def test_synced_machine_config_is_ignored(self):
        # fix set 2.1: machines/<host>/config.json arrives from the remote and is never read
        import json
        self.write("machines/alpha/config.json", json.dumps({"check_paths": True}))
        self.note("a", "See `~/missing/dir`.\n")
        self.assertNotFlags("dead-path")
        self.assertEqual(self.brain.config(), {})

    def test_off_by_default(self):
        self.note("a", "See `~/missing/dir`.\n")
        self.assertNotFlags("dead-path")

    def test_missing_path_flagged_when_enabled(self):
        self.config(check_paths=True)
        self.note("a", "See `~/missing/dir` and ~/exists.\n")
        fs = [f for f in self.run_check() if f.code == "dead-path"]
        self.assertEqual(len(fs), 1)
        self.assertIn("~/missing/dir", fs[0].message)
        self.assertNotIn("~/exists`", fs[0].message)

    def test_skipped_in_fast_mode(self):
        self.config(check_paths=True)
        self.note("a", "`~/missing`\n")
        self.assertNotFlags("dead-path", fast=True)

    def test_patterns_and_ignore_list(self):
        self.config(check_paths=True, path_ignore=["~/ignored"])
        self.note("a", "`~/foo-` `~/x/<name>` `~/a/*` `~/ignored/deep` `~/…` ~/exists.\n")
        self.assertNotFlags("dead-path")

    def test_other_machine_notes_not_checked(self):
        self.config(check_paths=True)
        self.write("machines/beta/m.md", fm("m", extra="verified: %s\n" % TODAY) + "`~/missing`\n")
        self.assertNotFlags("dead-path")


class IndexDriftTests(CheckBase):
    def test_absent_index_not_flagged(self):
        self.note("a")
        self.assertNotFlags("index-drift")

    def test_in_sync_and_drifted(self):
        self.note("a")
        index.write_index(self.brain)
        self.assertNotFlags("index-drift")
        self.note("a", desc="changed")
        self.assertFlags("index-drift", "MEMORY.md")


class OnlyAndOrderTests(CheckBase):
    def test_only_limits_per_file_checks(self):
        self.write("notes/a.md", "broken\n")
        self.write("notes/b.md", "broken\n")
        rels = {f.rel for f in self.run_check(only=["notes/a.md"])}
        self.assertEqual(rels, {"notes/a.md"})

    def test_only_uses_whole_brain_for_lookups(self):
        self.note("target")
        self.note("a", "[[target]]\n")
        self.assertEqual(self.run_check(only=["notes/a.md"]), [])

    def test_only_nonexistent_path_returns_nothing(self):
        self.note("a")
        self.assertEqual(self.run_check(only=["notes/ghost.md", "nowhere/x.md"]), [])

    def test_only_accepts_dot_slash_and_backslashes(self):
        self.write("notes/a.md", "broken\n")
        self.assertTrue(self.run_check(only=[".\\notes\\a.md"]))

    def test_only_layout_for_stray_file(self):
        self.write("stray.md", "x\n")
        self.assertEqual([f.code for f in self.run_check(only=["stray.md"])], ["layout"])
        self.assertEqual(self.run_check(only=["notes/a.md"]), [])

    def test_findings_sorted_by_rel_then_code(self):
        self.write("notes/b.md", "broken\n")
        self.write("notes/a.md", "broken\n")
        self.write("open.md", "- bad\n")
        fs = self.run_check()
        keys = [(f.rel, f.code) for f in fs]
        self.assertEqual(keys, sorted(keys))
        self.assertEqual(fs, self.run_check())

    def test_check_never_calls_git(self):
        with mock.patch.object(core.Brain, "git", side_effect=AssertionError("git called")):
            self.note("a")
            self.run_check()


class FormatTests(unittest.TestCase):
    def test_clean(self):
        self.assertEqual(check.format_findings([]), check.CLEAN_MESSAGE)

    def test_line_format(self):
        out = check.format_findings([check.Finding("notes/a.md", "link", "bad"), check.Finding("", "size", "big")])
        self.assertEqual(out.split("\n"), ["notes/a.md: bad [link]", "(repo): big [size]"])




class ScannerHardeningTests(unittest.TestCase):
    """Fix set 2.3: scanner coverage. Invisible characters and secret-like text are built from escapes."""

    def flagged(self, text):
        return [f for f in check.scan_blocking("notes/a.md", text) if f.blocking]

    def test_conflict_marker_lengths_and_bare_cr(self):
        self.assertEqual(len(self.flagged("a\n" + "<" * 8 + " HEAD\nb\n")), 1)       # 8 markers, not just 7
        self.assertEqual(len(self.flagged("a\n" + "<" * 9 + " HEAD\n" + "=" * 9 + "\nb\n")), 1)
        self.assertEqual(self.flagged("a\n" + "<" * 6 + " HEAD\nb\n"), [])             # too short
        self.assertEqual(self.flagged("Title\n" + "=" * 9 + "\ntext\n"), [])           # underline alone is fine
        fs = self.flagged("a\r" + "<" * 7 + " HEAD\rmine\r" + "=" * 7 + "\rtheirs\r" + ">" * 7 + " x\r")
        self.assertEqual(len(fs), 1)
        self.assertIn("2, 4, 6", fs[0].message)                                   # bare \r splits lines
        fs = self.flagged("a\r\n" + "<" * 7 + " HEAD\r\nb\r\n")
        self.assertIn("line(s) 2", fs[0].message)

    def test_end_marker_in_fence_flagged(self):
        self.assertEqual(len(self.flagged("```\n" + ">" * 7 + " other\n```\n")), 1)

    def test_new_hidden_characters_flagged(self):
        chars = ["\u00ad", "\u034f", "\u115f", "\u1160", "\u3164", "\u2028", "\u2029", "\ufff9", "\ufffa",
                 "\ufffb", "\ufe00", "\ufe0e", "\U000e0100", "\U000e01ef", "\u200b", "\U000e0041"]
        for ch in chars:
            fs = self.flagged("ok\nhid%sden\n" % ch)
            self.assertEqual(len(fs), 1, "U+%04X" % ord(ch))
            self.assertIn("line(s) 2", fs[0].message)

    def test_emoji_selector_and_leading_bom_allowed(self):
        self.assertEqual(self.flagged("heart \u2764\ufe0f ok\n"), [])
        self.assertEqual(self.flagged("\ufeffstarts with a BOM\n"), [])
        self.assertEqual(len(self.flagged("\ufeffa\nb\ufeffc\n")), 1)

    def test_new_secret_families_positive(self):
        jwt = "ey" + "J" + "a" * 12 + "." + "ey" + "J" + "b" * 12 + "." + "c" * 12
        samples = [
            "xo" + "xa-" + "1" * 12, "xo" + "xr-" + "1" * 12, "xo" + "xs-" + "1" * 12,
            "xa" + "pp-" + "1-" + "A" * 12, "np" + "m_" + "A" * 36, "rk" + "_live_" + "A" * 20,
            "rk" + "_test_" + "b" * 20, "s" + "k-" + "A1" * 20, jwt,
            "my" + "sql://root:" + "p" * 12 + "@db/x", "maria" + "db://root:" + "p" * 12 + "@db/x",
            "am" + "qp://u:" + "p" * 12 + "@mq/", "am" + "qps://u:" + "p" * 12 + "@mq/",
        ]
        for s in samples:
            fs = self.flagged("a\nkey = %s\n" % s)
            self.assertEqual(len(fs), 1, s[:10])
            self.assertNotIn(s[:14], fs[0].message)

    def test_new_secret_families_negative(self):
        samples = [
            "s" + "k-" + "short", "np" + "m_" + "A" * 10, "rk" + "_live_" + "A" * 5, "eyJabc.eyJdef.ghi",
            "my" + "sql://root@db/x", "my" + "sql://root:" + "p" * 4 + "@db/x", "xapp-1", "the sk-learn module",
        ]
        for s in samples:
            self.assertEqual(self.flagged("a\n%s\n" % s), [], s)

    def test_provider_token_and_env_line_families(self):
        body = "a1B2c3D4e5"
        samples = [
            "s" + "k-" + "or-v1-" + body * 6,                                   # dashed key body
            "h" + "f_" + (body * 4)[:34], "gs" + "k_" + body * 4, "gl" + "pat-" + body * 2,
            "S" + "G." + (body * 3)[:22] + "." + (body * 5)[:43], "ya" + "29." + body * 3,
            "MT" + "A" + (body * 3)[:22] + "." + body[:6] + "." + (body * 3)[:27],   # Discord bot token
            "12345" + "67890:" + "AA" + (body * 4)[:33],                          # Telegram bot token
            "AS" + "IA" + "ABCDEFGHIJ234567", "Authorization: Bea" + "rer " + body * 2,
            "red" + "is://:" + "p" * 12 + "@cache:6379", "red" + "iss://u:" + "p" * 12 + "@cache/0",
            "CRON_" + "SECRET=" + body * 2, "export SMTP_" + "PASSWORD='" + body * 2 + "'",
            "ADMIN_API_" + "KEY = " + body * 2, "DISCORD_" + "TOKEN=" + body + "!x#" + body,
        ]
        for s in samples:
            fs = self.flagged("a\n%s\n" % s)
            self.assertEqual(len(fs), 1, s[:12])
            self.assertNotIn(body, fs[0].message)

    def test_env_names_placeholders_and_public_keys_stay_text(self):
        body = "a1B2c3D4e5"
        samples = [
            "Set `CRON_" + "SECRET` in `~/web/app/.env`.", "CRON_" + "SECRET=<value>", "CRON_" + "SECRET=$(openssl rand -hex 32)",
            "API_" + "KEY=${UPSTREAM_KEY_FROM_VAULT_1}", "ADMIN_API_" + "KEY=changeme", "SSH_" + "KEY=/home/u/.ssh/id_ed25519_deploy",
            "NEXT_PUBLIC_CLERK_PUBLISHABLE_" + "KEY=" + body * 3, "VAPID_PUBLIC_" + "KEY=" + body * 3,
            "TURNSTILE_SITE_" + "KEY=" + body * 3, "max_tokens=" + body * 3, "cache key: user:1234:session:abcd9",
            "a bea" + "rer token goes in the header", "Authorization: Bea" + "rer YOUR_API_KEY_GOES_HERE_PLEASE",
            "the task-force-alpha-2026-review-of-everything-notes", "Module.config.a_very_long_identifier_name_here",
            "red" + "is://cache:6379/0", "MAX_" + "TOKEN=1234567890123456",
        ]
        for s in samples:
            self.assertEqual(self.flagged("a\n%s\n" % s), [], s)

    def test_nul_character_blocks(self):
        fs = self.flagged("ok\x00text\n")
        self.assertEqual(len(fs), 1)
        self.assertIn("NUL", fs[0].message)
        self.assertEqual(self.flagged("plain text\n"), [])
        # UTF-16 text decoded as UTF-8 with replacement still carries NULs
        self.assertEqual(len(self.flagged("h\x00i\x00")), 1)

    def test_secret_on_crlf_line_reported_with_right_number(self):
        s = "gh" + "p_" + "c" * 30
        fs = self.flagged("a\r\nb\r\n%s\r\n" % s)
        self.assertIn("line(s) 3", fs[0].message)


if __name__ == "__main__":
    unittest.main()


class DeadPathMarkers(unittest.TestCase):
    """A note may name a path that is deliberately not on this machine, if the same line says so."""

    def test_gone_and_elsewhere_markers_silence_the_line_only(self):
        import json
        import tempfile
        from lacklib import check, core
        with tempfile.TemporaryDirectory() as d:
            b = core.Brain(d, host="h")
            (b.root / "notes").mkdir()
            b.ensure_local()
            (b.local / "config.json").write_text(json.dumps({"check_paths": True}), encoding="utf-8")
            fm = "---\nname: a\ndescription: d\nmetadata:\n  type: project\n  verified: %s\n---\n" % core.today()
            body = ("- cookies were at `~/lack-test-no-such-1` (gone; deleted)\n"
                    "- users keep data in `~/lack-test-no-such-2` (elsewhere: on their machines)\n"
                    "- and `~/lack-test-no-such-3` is simply wrong\n")
            with open(b.root / "notes" / "a.md", "w", encoding="utf-8", newline="") as f:
                f.write(fm + body)
            found = [f for f in check.check(b) if f.code == "dead-path"]
            self.assertEqual(len(found), 1)
            self.assertIn("lack-test-no-such-3", found[0].message)
            self.assertNotIn("lack-test-no-such-1", found[0].message)
            self.assertNotIn("lack-test-no-such-2", found[0].message)
