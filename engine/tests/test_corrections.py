import json
import os
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from lacklib import core, corrections


def iso(days_ago=0.0, hours_ago=0.0):
    t = datetime.now(timezone.utc) - timedelta(days=days_ago, hours=hours_ago)
    return t.strftime("%Y-%m-%dT%H:%M:%S.123Z")


def user_line(content, days_ago=0.0, hours_ago=0.0, **extra):
    d = {"type": "user", "isSidechain": False, "timestamp": iso(days_ago, hours_ago),
         "userType": "external", "message": {"role": "user", "content": content}}
    d.update(extra)
    return json.dumps(d, ensure_ascii=False)


def tool_line(path, name="Edit", hours_ago=0.0, **extra):
    d = {"type": "assistant", "isSidechain": False, "timestamp": iso(hours_ago=hours_ago),
         "message": {"role": "assistant", "content": [
             {"type": "text", "text": "ok"},
             {"type": "tool_use", "id": "t1", "name": name, "input": {"file_path": str(path), "old_string": "a"}}]}}
    d.update(extra)
    return json.dumps(d)


class CorrectionsTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name).resolve()
        self.brain = core.Brain(self.tmp / "brain", host="t")
        self.projects = self.tmp / "projects"
        (self.projects / "-home-x-web").mkdir(parents=True)

    def session(self, lines, name="1a2b3c4d-0000-0000-0000-000000000000", project="-home-x-web", raw=None):
        d = self.projects / project
        d.mkdir(parents=True, exist_ok=True)
        p = d / (name + ".jsonl")
        p.write_text(raw if raw is not None else "\n".join(lines) + "\n", encoding="utf-8")
        return p

    def find(self, **kw):
        return corrections.find(self.brain, projects_dir=self.projects, **kw)

    def test_string_content_matches_and_fields(self):
        self.session([user_line("hayır, öyle değil, tekrar yap")])
        found = self.find()
        self.assertEqual(len(found), 1)
        c = found[0]
        self.assertEqual(c.session, "1a2b3c4d")
        self.assertEqual(c.project, "-home-x-web")
        self.assertEqual(c.phrase, "not this")
        self.assertRegex(c.when, r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}$")
        self.assertIn("tekrar yap", c.text)

    def test_block_content_text_blocks_only(self):
        blocks = [{"type": "text", "text": "this is wrong"}, {"type": "image", "source": {}}]
        self.session([user_line(blocks)])
        found = self.find()
        self.assertEqual([c.phrase for c in found], ["not this"])

    def test_tool_result_sidechain_and_wrappers_skipped(self):
        self.session([
            user_line([{"type": "tool_result", "content": "wrong", "tool_use_id": "x"},
                       {"type": "text", "text": "wrong"}]),
            user_line("wrong", isSidechain=True),
            user_line("<command-name>/clear</command-name> wrong"),
            user_line("wrong " + "x" * 1600),
            user_line("wrong", userType="internal"),
            user_line("wrong", isMeta=True),
            json.dumps({"type": "assistant", "timestamp": iso(), "message": {"content": "wrong"}}),
        ])
        self.assertEqual(self.find(), [])

    def test_usertype_absent_is_accepted(self):
        d = json.loads(user_line("wrong"))
        d.pop("userType")
        self.session([json.dumps(d)])
        self.assertEqual(len(self.find()), 1)

    def test_time_window_by_turn_and_by_file_mtime(self):
        p = self.session([user_line("wrong old", days_ago=40), user_line("wrong new", days_ago=2)])
        found = self.find(days=30)
        self.assertEqual([c.text for c in found], ["wrong new"])
        old = time.time() - 50 * 86400
        os.utime(str(p), (old, old))
        self.assertEqual(self.find(days=30), [])
        self.assertEqual(len(self.find(days=60)), 2)

    def test_newest_first_and_limit(self):
        self.session([user_line("wrong a", hours_ago=5), user_line("wrong b", hours_ago=1),
                      user_line("wrong c", hours_ago=3)])
        self.assertEqual([c.text for c in self.find()], ["wrong b", "wrong c", "wrong a"])
        self.assertEqual([c.text for c in self.find(limit=2)], ["wrong b", "wrong c"])

    def test_mark_then_find(self):
        self.session([user_line("wrong a", hours_ago=2)])
        self.assertEqual(len(self.find()), 1)
        msg = corrections.mark(self.brain)
        self.assertIn("reviewed", msg)
        self.assertTrue((self.brain.local / "corrections-seen").is_file())
        self.assertEqual(self.find(), [])
        self.assertEqual(len(self.find(since_mark=False)), 1)
        # a turn newer than the mark shows up again
        (self.brain.local / "corrections-seen").write_text(str(int(time.time()) - 3 * 3600) + "\n")
        self.assertEqual(len(self.find()), 1)

    def test_turkish_case_variants(self):
        for text in ("YANLIŞ bu", "Yanlış bu", "yanlis bu", "KAÇ KERE SÖYLEDİM SANA", "kac kere soyledim sana",
                     "SÜREKLİ AYNI ŞEYİ YAPIYORSUN", "surekli ayni seyi yapiyosun"):
            with self.subTest(text):
                self.assertIsNotNone(corrections._match(text))

    def test_config_adds_phrases(self):
        self.brain.ensure_local()
        (self.brain.local / "config.json").write_text('{"correction_phrases": ["nein", 5, ""]}', encoding="utf-8")
        self.session([user_line("Nein, nicht so"), user_line("neinsager")])
        self.assertEqual([c.phrase for c in self.find()], ["nein"])

    def test_english_case_and_word_boundaries(self):
        self.session([user_line("WRONG file"), user_line("I TOLD YOU, tabs"), user_line("Don’t ever do that"),
                      user_line("wrongdoing happened"), user_line("hayırlı olsun"), user_line("looks fine")])
        self.assertEqual(sorted(c.text for c in self.find()), ["Don’t ever do that", "I TOLD YOU, tabs", "WRONG file"])

    def test_output_is_sanitized_and_cut(self):
        text = "you keep\x1b[31m\u202e hidden\x00 " + "y" * 400
        self.session([user_line(text)])
        c = self.find()[0]
        self.assertLessEqual(len(c.text), 300)
        self.assertNotIn("\x1b", c.text)
        self.assertNotIn("\u202e", c.text)
        self.assertNotIn("\x00", c.text)
        self.assertNotIn("\x1b", corrections.report(self.brain, projects_dir=self.projects))

    def test_corrupt_file_and_bad_lines_are_skipped(self):
        good = user_line("wrong good")
        self.session([], name="aaaaaaaa", raw="not json\n{\n" + good + "\n[1,2]\n\"str\"\n")
        (self.projects / "-home-x-web" / "bbbbbbbb.jsonl").write_bytes(b"\xff\xfe\x00bad\n")
        (self.projects / "-home-x-web" / "cccccccc.jsonl").mkdir()
        self.session([json.dumps({"type": "user", "timestamp": "garbage", "message": {"content": "wrong"}}),
                      json.dumps({"type": "user", "message": {"content": 5}}),
                      json.dumps({"type": "user", "timestamp": iso(), "message": None})], name="dddddddd")
        found = self.find()
        self.assertEqual([c.text for c in found], ["wrong good"])

    def test_missing_projects_dir_never_raises(self):
        self.assertEqual(corrections.find(self.brain, projects_dir=self.tmp / "nope"), [])
        self.assertIn("No correction candidates", corrections.report(self.brain, projects_dir=self.tmp / "nope"))

    def test_report_format(self):
        self.session([user_line("yanlış yaptın")])
        out = corrections.report(self.brain, days=30, projects_dir=self.projects)
        lines = out.split("\n")
        self.assertTrue(lines[0].startswith("Correction candidates from the last 30 days (1)."))
        self.assertIn("lack corrections --mark", lines[0])
        self.assertRegex(lines[1], r'^\d{4}-\d{2}-\d{2} \d{2}:\d{2} 1a2b3c4d \[-home-x-web\]: "yanlış yaptın" \(matched: not this\)$')
        empty = corrections.report(self.brain, days=7, projects_dir=self.tmp / "nope")
        self.assertEqual(empty, "No correction candidates in the last 7 days.")

    # --- S2.7: only what the human typed ---

    def test_non_human_origin_and_turn_origin_are_skipped(self):
        self.session([
            user_line("wrong a", origin={"kind": "task-notification"}),
            user_line("wrong b", origin={"kind": "peer"}),
            user_line("wrong c", turnOrigin="scheduled"),
            user_line("wrong d", origin={"kind": "human"}, turnOrigin="machine"),
            user_line("wrong human", origin={"kind": "human"}, turnOrigin="human"),
        ])
        self.assertEqual([c.text for c in self.find()], ["wrong human"])

    def test_origin_keys_that_do_not_exist_are_accepted(self):
        self.session([user_line("wrong plain"), user_line("wrong o", origin={"other": 1}),
                      user_line("wrong t", turnOrigin="human")])
        self.assertEqual(len(self.find()), 3)

    def test_task_notification_and_other_wrappers_are_skipped(self):
        self.session([user_line("<task-notification><summary>wrong</summary></task-notification>"),
                      user_line([{"type": "text", "text": "<system-reminder>wrong</system-reminder>"}]),
                      user_line("wrong typed")])
        self.assertEqual([c.text for c in self.find()], ["wrong typed"])

    def test_skilltest_project_directories_are_skipped(self):
        self.session([user_line("wrong from a script")], project="-tmp-lack-skilltest-abc123-project", name="eeeeeeee")
        self.session([user_line("wrong from me")])
        found = self.find()
        self.assertEqual([c.text for c in found], ["wrong from me"])

    def test_quote_inside_the_text_cannot_end_the_quoted_span(self):
        self.session([user_line('wrong "quoted" and \\ back')])
        out = corrections.report(self.brain, projects_dir=self.projects)
        line = out.split("\n")[1]
        start, end = line.index(": ") + 2, line.rindex(" (matched: ")
        self.assertEqual(json.loads(line[start:end]), 'wrong "quoted" and \\ back')
        self.assertTrue(line.endswith("(matched: not this)"))

    def test_turkish_text_is_not_escaped_in_the_report(self):
        self.session([user_line("yanlış yaptın")])
        self.assertIn('"yanlış yaptın"', corrections.report(self.brain, projects_dir=self.projects))

    def test_reads_only_never_writes_into_projects(self):
        p = self.session([user_line("wrong")])
        before = (p.read_bytes(), sorted(x.name for x in self.projects.rglob("*")))
        self.find()
        corrections.report(self.brain, projects_dir=self.projects)
        self.assertEqual(before, (p.read_bytes(), sorted(x.name for x in self.projects.rglob("*"))))
        self.assertFalse(self.brain.local.exists())


class SignalTests(unittest.TestCase):
    """Synthetic turns only."""

    def check(self, texts, expected):
        for text in texts:
            with self.subTest(text):
                self.assertEqual(corrections._match(text) is not None, expected, corrections._score(text))

    def test_turkish_corrections(self):
        self.check([
            "sürekli uzun uzun anlatıyorsun, kısa kes",                    # a habit, named with a verb ending
            "her sorduğumda sana baştan anlatmam gerekiyor",
            "şu tablo yapma huyunu bırak",
            "her işte onay istemeyi bırak",
            "bundan sonra commit atmadan önce testleri çalıştır",          # a standing order
            "artık işleri sen bölüyorsun, testleri ayrı bir ajan koşsun",   # a new way of working
            "sen artık raporu en sonda ver, arada özet geçme",
            "neden test etmedin bunu",
            "bak böyle şeyleri hep atlıyorsun",
            "daha önce söylemiştim, yine unutmuşsun",
        ], True)

    def test_english_corrections(self):
        self.check([
            "you keep adding comments nobody asked for",
            "stop summarizing every step",
            "from now on run the tests before you commit",
            "Never deploy without asking me.",
            "why did you skip the tests again",
            "I already told you to use tabs",
            "don't do this again, you forgot the changelog",
            "you always rewrite the whole file",
        ], True)

    def test_product_feedback_is_not_a_correction(self):
        self.check([
            "sayfa hâlâ açılmıyor, olmadı", "site sürekli yeniden başlıyor", "ödeme sayfası neden açılmıyor",
            "yeni versiyon neden yavaş", "bu fonksiyon sürekli hata veriyor", "buton yanlış yerde duruyor",
            "bundan sonra alan müşterilere yeni fiyatı göster",
            "it still disconnects", "the login page keeps crashing", "the total is wrong on the invoice page",
            "don't show the banner on mobile", "the server never restarts",
        ], False)

    def test_plain_answers_approvals_and_questions_are_not_corrections(self):
        self.check([
            "hayır", "hayır olmaz, ikinci seçenek kalsın", "no", "no, keep the second one",
            "hepsini onaylıyorum", "onaylıyoruz devam et", "approved, go ahead", "lgtm",
            "sen ne öneriyorsun", "sence hangisi daha iyi, ne düşünüyorsun", "neden böyle diyorsun",
            "what do you think", "can you run the tests", "testleri çalıştır", "stop the server",
        ], False)

    def test_scoped_instruction_is_not_a_correction(self):
        self.check(["a.txt dosyasına bir satır ekle, başka bir şey yapma", "sen oraya dokunma ben bakarım"], False)

    def test_pasted_document_needs_more_evidence(self):
        line = "sen artık raporu en sonda ver"
        self.check([line], True)
        self.check(["Plan:\n- " + line, "1. " + line, "`x.py`: " + line], False)

    def test_reason_is_short(self):
        reason = corrections._match("neden sürekli böyle şeyleri yapıyorsun, artık bu kuralı unutma")
        self.assertEqual(len(reason.split(", ")), 3)
        self.assertTrue(reason.startswith("you do this, "))


class RecordedTests(unittest.TestCase):
    setUp = CorrectionsTests.setUp
    session = CorrectionsTests.session
    find = CorrectionsTests.find

    def rule(self, name="x.md"):
        return self.brain.root / "rules" / name

    def test_rules_write_records_the_message_before_it(self):
        self.session([user_line("always run the tests first", hours_ago=3), user_line("wrong order", hours_ago=2),
                      tool_line(self.rule(), hours_ago=1)])
        got = corrections.recorded(self.brain, projects_dir=self.projects)
        self.assertEqual([(r.text, r.matched, r.session, r.project) for r in got],
                         [("wrong order", True, "1a2b3c4d", "-home-x-web")])
        self.assertRegex(got[0].when, r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}$")
        self.session([user_line("please keep it short", hours_ago=2), tool_line(self.rule(), name="Write", hours_ago=1)],
                     name="2a2b3c4d-0000-0000-0000-000000000000")
        got = corrections.recorded(self.brain, projects_dir=self.projects)
        self.assertEqual([(r.text, r.matched) for r in got], [("wrong order", True), ("please keep it short", False)])

    def test_non_rules_paths_and_other_roots_are_not_recorded(self):
        other = self.tmp / "other-brain" / "rules" / "x.md"
        self.session([user_line("please keep it short", hours_ago=4),
                      tool_line(self.brain.root / "notes" / "x.md", hours_ago=3),
                      tool_line(self.brain.root / "rules" / "x.txt", hours_ago=3),
                      tool_line(other, hours_ago=3),
                      tool_line("rules/x.md", hours_ago=3),
                      tool_line(self.rule(), name="Bash", hours_ago=3),
                      tool_line(self.rule(), isSidechain=True, hours_ago=3)])
        self.assertEqual(corrections.recorded(self.brain, projects_dir=self.projects), [])

    def test_two_rule_writes_after_one_message_count_once(self):
        self.session([user_line("please keep it short", hours_ago=3), tool_line(self.rule(), hours_ago=2),
                      tool_line(self.rule("y.md"), name="MultiEdit", hours_ago=1)])
        self.assertEqual(len(corrections.recorded(self.brain, projects_dir=self.projects)), 1)

    def test_write_without_human_message_before_it_is_ignored(self):
        self.session([tool_line(self.rule(), hours_ago=1), user_line("wrong", hours_ago=0)])
        self.assertEqual(corrections.recorded(self.brain, projects_dir=self.projects), [])

    def test_recorded_message_is_not_an_open_candidate(self):
        self.session([user_line("wrong order", hours_ago=3), tool_line(self.rule(), hours_ago=2),
                      user_line("wrong again", hours_ago=1)])
        self.assertEqual([c.text for c in self.find()], ["wrong again"])
        self.assertEqual(len(corrections.recorded(self.brain, projects_dir=self.projects)), 1)

    def test_recorded_ignores_the_seen_mark(self):
        self.session([user_line("please keep it short", hours_ago=3), tool_line(self.rule(), hours_ago=2)])
        corrections.mark(self.brain)
        self.assertEqual(len(corrections.recorded(self.brain, projects_dir=self.projects)), 1)

    def test_report_without_recorded_has_no_extra_text(self):
        self.session([user_line("wrong")])
        out = corrections.report(self.brain, projects_dir=self.projects)
        self.assertNotIn("Recorded as rules", out)

    def test_report_all_matched(self):
        self.session([user_line("wrong order", hours_ago=3), tool_line(self.rule(), hours_ago=2)])
        out = corrections.report(self.brain, projects_dir=self.projects)
        self.assertEqual(out.split("\n"), ["No correction candidates in the last 30 days.",
                                           "Recorded as rules in the last 30 days: 1; the detector matches 1 of them."])

    def test_report_lists_unmatched_at_most_ten(self):
        lines = []
        for i in range(12):
            lines += [user_line("please keep it short %d" % i, hours_ago=30 - i), tool_line(self.rule(), hours_ago=29 - i)]
        lines += [user_line("wrong order", hours_ago=1), tool_line(self.rule(), hours_ago=0.5)]
        self.session(lines)
        out = corrections.report(self.brain, projects_dir=self.projects).split("\n")
        self.assertEqual(out[1], "Recorded as rules in the last 30 days: 13; the detector matches 1 of them.")
        self.assertTrue(out[2].startswith("Not matched (") and '"correction_phrases"' in out[2])
        self.assertEqual(len(out), 3 + 10)
        self.assertRegex(out[3], r'^\d{4}-\d{2}-\d{2} \d{2}:\d{2} 1a2b3c4d \[-home-x-web\]: "please keep it short 11"$')

    def test_approvals_are_counted_but_not_listed_as_missed(self):
        self.session([user_line("hepsini onaylıyorum", hours_ago=6), tool_line(self.rule(), hours_ago=5),
                      user_line("please keep it short", hours_ago=4), tool_line(self.rule(), hours_ago=3),
                      user_line("onaylıyorum ama sürekli soru soruyorsun", hours_ago=2), tool_line(self.rule(), hours_ago=1)])
        self.assertEqual([(r.matched, r.approval) for r in corrections.recorded(self.brain, projects_dir=self.projects)],
                         [(True, False), (False, False), (False, True)])
        out = corrections.report(self.brain, projects_dir=self.projects).split("\n")
        self.assertEqual(out[1], "Recorded as rules in the last 30 days: 3; the detector matches 1 of them, "
                                 "1 are approvals of a proposed rule.")
        self.assertEqual(len(out), 4)
        self.assertIn("please keep it short", out[3])

    def test_config_phrase_makes_it_matched(self):
        self.brain.ensure_local()
        (self.brain.local / "config.json").write_text('{"correction_phrases": ["keep it short"]}', encoding="utf-8")
        self.session([user_line("please keep it short", hours_ago=3), tool_line(self.rule(), hours_ago=2)])
        self.assertTrue(corrections.recorded(self.brain, projects_dir=self.projects)[0].matched)


if __name__ == "__main__":
    unittest.main()
