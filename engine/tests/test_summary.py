import json
import os
import subprocess
import sys
import tempfile
import time
import types
import unittest
from pathlib import Path
from unittest import mock

from lacklib import core, summary

DAY = 86400
HEAD = "Session summary (generated at start; no need to re-check):"


def git(path, *args):
    subprocess.run(["git", "-C", str(path), *args], check=True, capture_output=True)


def init_repo(path):
    Path(path).mkdir(parents=True, exist_ok=True)
    git(path, "init", "-q", "-b", "main")
    git(path, "config", "user.name", "t")
    git(path, "config", "user.email", "t@t")


def commit_all(path, msg):
    git(path, "add", "-A")
    git(path, "commit", "-q", "-m", msg)


def note(name, extra="", typ="project"):
    return "---\nname: %s\ndescription: d\nmetadata:\n  type: %s\nverified: %s\n%s---\nbody\n" % (
        name, typ, core.today(), extra)


def write(brain, rel, text):
    p = brain.abs(rel)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")


def set_config(brain, cfg):
    write(brain, ".local/config.json", json.dumps(cfg))


def fake_sync(pending=(), review=False, crash=False):
    m = types.ModuleType("lacklib.sync")

    def pr(brain):
        if crash:
            raise RuntimeError("boom")
        return list(pending)

    def rr(brain):
        if crash:
            raise RuntimeError("boom")
        return review
    def gn(brain):
        # summary shows sync's own gate text verbatim (sync escapes remote-controlled names)
        if crash:
            raise RuntimeError("boom")
        return ("GATE NOTICE for %s" % ", ".join(pending)) if pending else ""
    m.pending_remote, m.rules_review_pending, m.gate_notice = pr, rr, gn
    return m


class SummaryTests(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.addCleanup(self.td.cleanup)
        self.b = core.Brain(Path(self.td.name) / "brain", host="vps")
        self.b.root.mkdir()

    def render(self, sync=None):
        with mock.patch.dict(sys.modules, {"lacklib.sync": sync}):
            return summary.render(self.b)

    def test_empty_brain_renders_empty_string(self):
        self.assertEqual(self.render(), "")

    def test_empty_git_brain_renders_empty_string(self):
        init_repo(self.b.root)
        self.assertEqual(self.render(), "")

    def test_pending_messages_shown_and_deleted(self):
        self.b.ensure_local()
        (self.b.local / "pending-messages").write_text("not committed: a.md: x\n\nsecond\n", encoding="utf-8")
        out = self.render()
        self.assertIn("not committed: a.md: x\nsecond", out)
        self.assertFalse((self.b.local / "pending-messages").exists())
        self.assertEqual(self.render(), "")

    def test_given_notice_is_used_and_gate_notice_is_not_called(self):
        sync = fake_sync(pending=["rules/a.md"])
        sync.gate_notice = mock.Mock(side_effect=AssertionError("assessed again"))
        with mock.patch.dict(sys.modules, {"lacklib.sync": sync}):
            out = summary.render(self.b, gate_notice="GIVEN NOTICE")
            self.assertIn("GIVEN NOTICE", out)
            self.assertEqual(summary.render(self.b, gate_notice=""), "")     # "" = nothing waits: still no second look
        sync.gate_notice.assert_not_called()

    def test_none_notice_still_asks_sync(self):
        out = self.render(fake_sync(pending=["rules/a.md"]))
        self.assertIn("GATE NOTICE for rules/a.md", out)

    def test_gated_remote_warning(self):
        out = self.render(fake_sync(pending=["rules/a.md", "engine/x.py"]))
        self.assertIn("GATE NOTICE for rules/a.md, engine/x.py", out)
        self.assertNotIn(HEAD, out)

    def test_rules_review_warning(self):
        out = self.render(fake_sync(review=True))
        self.assertIn('"lack review --ack"', out)

    def test_clean_sync_prints_nothing(self):
        self.assertEqual(self.render(fake_sync()), "")

    def test_missing_or_crashing_sync_only_drops_its_lines(self):
        self.b.ensure_local()
        (self.b.local / "pending-messages").write_text("keep me\n", encoding="utf-8")
        self.assertEqual(self.render(None), "keep me")                 # import fails
        (self.b.local / "pending-messages").write_text("keep me\n", encoding="utf-8")
        self.assertEqual(self.render(fake_sync(crash=True)), "keep me")

    def test_check_findings(self):
        write(self.b, "notes/bad.md", "no frontmatter here\n")
        write(self.b, "stray.txt", "x")
        out = self.render()
        self.assertIn("lack check: 2 finding(s)", out)
        self.assertIn("[frontmatter]", out)

    def test_check_shows_at_most_five_lines(self):
        for i in range(8):
            write(self.b, "notes/bad%d.md" % i, "no frontmatter\n")
        lines = self.render().splitlines()
        self.assertEqual(lines[0], "lack check: 8 finding(s)")
        self.assertEqual(len(lines), 6)

    def test_check_crash_is_skipped(self):
        bad = types.ModuleType("lacklib.check")
        bad.check = mock.Mock(side_effect=RuntimeError("x"))
        with mock.patch.dict(sys.modules, {"lacklib.check": bad}):
            self.assertEqual(self.render(), "")

    def test_review_due_names_what_it_needs_from_the_owner(self):
        write(self.b, "notes/own.md", note("own", "review_at: 2020-01-01\nreview_needs: dashboard numbers\n"))
        out = self.render()
        self.assertIn("Due for review: notes/own.md (2020-01-01) needs the owner: dashboard numbers", out)

    def test_review_due(self):
        write(self.b, "notes/due.md", note("due", "review_at: 2020-01-01\n"))
        write(self.b, "notes/later.md", note("later", "review_at: 2999-01-01\n"))
        out = self.render()
        self.assertIn("Due for review: notes/due.md (2020-01-01)", out)
        self.assertNotIn("later.md", out)

    def test_review_due_capped_at_eight(self):
        for i in range(10):
            write(self.b, "notes/n%d.md" % i, note("n%d" % i, "review_at: 2020-01-0%d\n" % (i % 9 + 1)))
        self.assertEqual(self.render().count("Due for review:"), 8)

    def test_other_active_sessions(self):
        home = os.path.expanduser("~")
        core.trace(self.b, "s-other", "repo", os.path.join(home, "web", "app"))
        core.trace(self.b, "s-other", "repo", "/srv/x")
        core.trace(self.b, "s-quiet", "write", "notes/a.md")
        old = self.b.local / "sessions" / "s-old.tsv"
        old.write_text("%d\trepo\t/srv/old\n" % (time.time() - 3 * 3600), encoding="utf-8")
        out = self.render()
        self.assertIn("Other active sessions on this host (check git status before editing):", out)
        self.assertIn("  ~/web/app, /srv/x (0m ago)", out)
        self.assertNotIn("/srv/old", out)
        self.assertNotIn("s-quiet", out)

    def test_debt_shown_and_deleted(self):
        self.b.ensure_local()
        rows = "".join("2026-11-%02d\t%d\t~/r%d\n" % (i, i, i) for i in range(1, 8))
        (self.b.local / "debt.tsv").write_text(rows, encoding="utf-8")
        out = self.render()
        self.assertIn("Memory debt (sessions that made repo edits and wrote nothing to the brain).", out)
        self.assertIn("already recorded means nothing to do", out)
        self.assertEqual(out.count("edit(s)"), 5)
        self.assertIn("2026-11-07: 7 edit(s) in ~/r7", out)
        self.assertNotIn("2026-11-02", out)
        self.assertFalse((self.b.local / "debt.tsv").exists())

    def _debt_with_commit(self, note_body):
        init_repo(self.b.root)
        self.b.ensure_local()
        old = time.strftime("%m-%d %H:%M", time.localtime(time.time() - 7200))
        new = time.strftime("%m-%d %H:%M", time.localtime(time.time() + 3600))
        (self.b.local / "debt.tsv").write_text("%s\t3\t~/web/alpha-app\n%s\t4\t~/b\n" % (old, new), encoding="utf-8")
        (self.b.root / "notes").mkdir(exist_ok=True)
        (self.b.root / "notes" / "x.md").write_text(note_body, encoding="utf-8")
        subprocess.run(["git", "-C", str(self.b.root), "add", "notes/x.md"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(self.b.root), "commit", "-q", "-m", "note"], check=True, capture_output=True)
        return self.render()

    def test_debt_row_is_dropped_when_a_note_about_its_repo_was_written_after_it(self):
        out = self._debt_with_commit("The repo ~/web/alpha-app now deploys with a new step.\n")
        self.assertNotIn("alpha-app", out)          # the brain was written about that repo after that session
        self.assertIn("~/b", out)

    def test_debt_row_is_dropped_by_the_repo_name_as_a_word(self):
        out = self._debt_with_commit("alpha-app: the build moved to a new runner.\n")
        self.assertNotIn("alpha-app", out)

    def test_an_unrelated_brain_write_does_not_pay_a_debt(self):
        # Another session's profile or product note written after the debt is no evidence the lesson was saved.
        out = self._debt_with_commit("Prefers short replies; unrelated to any repo.\n")
        self.assertIn("~/web/alpha-app", out)
        self.assertIn("~/b", out)

    def test_a_longer_repo_path_does_not_pay_a_shorter_ones_debt(self):
        out = self._debt_with_commit("Moved ~/web/alpha-app-extra to the new runner; alpha-app-extra is live.\n")
        self.assertIn("~/web/alpha-app", out)

    def test_an_old_mention_in_a_file_edited_for_another_reason_does_not_pay(self):
        # The note already named the repo before the debt; the later commit only added an unrelated line.
        init_repo(self.b.root)
        (self.b.root / "notes").mkdir(exist_ok=True)
        (self.b.root / "notes" / "x.md").write_text("About ~/web/alpha-app.\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(self.b.root), "add", "notes/x.md"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(self.b.root), "commit", "-q", "-m", "old", "--date", "2000-01-01"],
                       check=True, capture_output=True,
                       env=dict(os.environ, GIT_COMMITTER_DATE="2000-01-01T00:00:00"))
        out = self._debt_with_commit("About ~/web/alpha-app.\nUnrelated profile line.\n")
        self.assertIn("~/web/alpha-app", out)

    def test_worker_written_files_are_named_every_session(self):
        core.record_worker_write(self.b, "wk-1", "notes/a.md")
        core.record_worker_write(self.b, "wk-1", "notes/a.md")     # recorded once
        core.record_worker_write(self.b, "codex_t2", "open.md")
        for _ in range(2):                                           # not consumed: repeated until resolved
            out = self.render()
            self.assertIn("Brain files written by worker sessions, held back from every commit:", out)
            self.assertIn("notes/a.md (worker wk-1)", out)
            self.assertIn("open.md (worker codex_t2)", out)
        core.release_worker_writes(self.b, ["notes/a.md", "open.md"])
        self.assertNotIn("written by worker sessions", self.render())

    def test_unfinished_merge(self):
        init_repo(self.b.root)
        (self.b.root / ".git" / "MERGE_HEAD").write_text("0" * 40 + "\n")
        self.assertIn("unfinished merge/rebase", self.render())

    def test_unpushed_and_stale_fetch(self):
        origin = Path(self.td.name) / "origin.git"
        origin.mkdir()
        git(origin, "init", "-q", "--bare", "-b", "main")
        init_repo(self.b.root)
        write(self.b, "notes/a.md", note("a"))
        commit_all(self.b.root, "one")
        git(self.b.root, "remote", "add", "origin", str(origin))
        git(self.b.root, "push", "-q", "origin", "main")
        git(self.b.root, "fetch", "-q", "origin")
        self.assertNotIn("unpushed", self.render())
        write(self.b, "notes/b.md", note("b"))
        commit_all(self.b.root, "two")
        self.assertIn("Brain has 1 unpushed commit(s)", self.render())
        fh = self.b.root / ".git" / "FETCH_HEAD"
        os.utime(str(fh), (time.time() - 5 * DAY,) * 2)
        self.assertIn("not fetched for 5 days", self.render())

    def monitor(self, **over):
        data = {"son_tur": int(time.time()), "kosullar": {}, "isler": {}, "anlik": {"surecler": [], "servisler": []}}
        data.update(over)
        mf = Path(self.td.name) / "status.json"
        mf.write_text(json.dumps(data), encoding="utf-8")
        return mf

    def test_monitor_clean(self):
        mf = self.monitor(kosullar={"disk": {"sorun": False, "mesaj": "", "baslangic": 0}})
        set_config(self.b, {"monitor_file": str(mf)})
        out = self.render()
        self.assertEqual(out, HEAD + "\nServer: monitor clean.")

    def test_monitor_problems(self):
        mf = self.monitor(
            kosullar={"disk": {"sorun": True, "mesaj": "disk 95%", "baslangic": int(time.time())},
                      "noisy": {"sorun": True, "mesaj": "ignored", "baslangic": 1}},
            isler={"backup": {"ardisik_hata": 3}, "ok": {"ardisik_hata": 0}},
            anlik={"surecler": [{"ad": "api", "durum": "errored"}, {"ad": "web", "durum": "online"}],
                   "servisler": [["nginx", True], ["redis", False]]})
        set_config(self.b, {"monitor_file": str(mf), "monitor_silent": ["noisy"]})
        out = self.render()
        self.assertIn("Server monitor:", out)
        self.assertIn("disk: disk 95%", out)
        self.assertIn("job backup failed 3 time(s) in a row", out)
        self.assertIn("process api: errored", out)
        self.assertIn("service redis is down", out)
        self.assertNotIn("noisy", out)
        self.assertNotIn("web", out)
        self.assertNotIn("nginx", out)
        self.assertNotIn("monitor clean", out)

    def test_monitor_stale_and_line_cap(self):
        conds = {"c%d" % i: {"sorun": True, "mesaj": "bad", "baslangic": 0} for i in range(10)}
        mf = self.monitor(son_tur=int(time.time()) - 3600, kosullar=conds)
        set_config(self.b, {"monitor_file": str(mf)})
        lines = self.render().splitlines()
        self.assertEqual(len(lines), 7)                      # header + 6
        self.assertIn("status file is 60 min old", lines[1])
        self.assertTrue(lines[-1].strip().startswith("+"))

    def test_monitor_missing_file_or_bad_json_is_silent(self):
        set_config(self.b, {"monitor_file": str(Path(self.td.name) / "nope.json")})
        self.assertEqual(self.render(), "")
        bad = Path(self.td.name) / "bad.json"
        bad.write_text("{not json", encoding="utf-8")
        set_config(self.b, {"monitor_file": str(bad)})
        self.assertEqual(self.render(), "")

    def test_recent_notes_from_git_log(self):
        init_repo(self.b.root)
        write(self.b, "notes/alpha.md", note("alpha"))
        write(self.b, "skills/deploy/SKILL.md", "---\nname: deploy\ndescription: d\n---\nx\n")
        write(self.b, "skills/deploy/extra.md", "x")
        write(self.b, "machines/other/theirs.md", note("theirs"))
        write(self.b, "machines/vps/data.json", "{}")
        commit_all(self.b.root, "first")
        write(self.b, "me/profile.md", note("profile", typ="user"))
        commit_all(self.b.root, "second")
        out = self.render()
        line = [ln for ln in out.splitlines() if ln.startswith("Recent notes (48h):")]
        self.assertEqual(len(line), 1)
        self.assertTrue(line[0].startswith("Recent notes (48h): profile, "))
        self.assertIn("alpha", line[0])
        self.assertEqual(line[0].count("skill:deploy"), 1)
        self.assertNotIn("theirs", line[0])
        self.assertNotIn("config", line[0])
        self.assertIn(HEAD, out)

    def test_recent_notes_skip_deleted(self):
        init_repo(self.b.root)
        write(self.b, "notes/kept.md", note("kept"))
        write(self.b, "notes/gone.md", note("gone"))
        commit_all(self.b.root, "add")
        (self.b.root / "notes/gone.md").unlink()
        commit_all(self.b.root, "delete")
        line = [ln for ln in self.render().splitlines() if ln.startswith("Recent notes")][0]
        self.assertIn("kept", line)
        self.assertNotIn("gone", line)

    def test_recent_notes_max_six(self):
        init_repo(self.b.root)
        for i in range(9):
            write(self.b, "notes/n%d.md" % i, note("n%d" % i))
        commit_all(self.b.root, "many")
        line = [ln for ln in self.render().splitlines() if ln.startswith("Recent notes")][0]
        self.assertEqual(len(line.split(": ", 1)[1].split(", ")), 6)

    def test_recent_commits(self):
        r1, r2, r3 = (Path(self.td.name) / n for n in ("one", "two", "three"))
        for r in (r1, r2, r3):
            init_repo(r)
            (r / "f.txt").write_text("1")
            commit_all(r, "init commit in " + r.name + " " + "x" * 100)
        (r1 / "f.txt").write_text("2")                              # tracked change -> uncommitted
        old_env = dict(os.environ, GIT_COMMITTER_DATE="2020-01-01T00:00:00", GIT_AUTHOR_DATE="2020-01-01T00:00:00")
        (r3 / "g.txt").write_text("1")
        git(r3, "add", "-A")
        subprocess.run(["git", "-C", str(r3), "commit", "-q", "-m", "ancient"], env=old_env, check=True)
        set_config(self.b, {"repos": [str(r1) + "|alpha", str(r2), str(r3), str(Path(self.td.name) / "missing")]})
        out = self.render()
        self.assertIn("Recent commits:", out)
        commits = out.split("Recent commits:", 1)[1]
        self.assertRegex(commits, r"  \d\d-\d\d \d\d:\d\d  alpha: init commit in one x+\.\.\. \[uncommitted\]")
        self.assertIn("  two: init commit in two", commits)
        self.assertNotIn("three", commits)
        self.assertNotIn("missing", commits)
        self.assertIn("[missing-repo]", out)
        subject = [ln for ln in out.splitlines() if "alpha:" in ln][0].split("alpha: ", 1)[1]
        self.assertEqual(subject.replace(" [uncommitted]", ""), ("init commit in one " + "x" * 100)[:77] + "...")

    def test_recall_warning_only_on_failure(self):
        write(self.b, "notes/alpha.md", note("alpha"))
        self.assertNotIn("lack recall --test", self.render())
        (self.b.local / "recall-cases.json").write_text(
            json.dumps([{"query": "alpha", "expect": "alpha"}]), encoding="utf-8")
        self.assertNotIn("lack recall --test", self.render())
        (self.b.local / "recall-cases.json").write_text(
            json.dumps([{"query": "alpha", "expect": None}]), encoding="utf-8")
        out = self.render()
        self.assertIn("lack recall --test:", out)
        self.assertIn("Case 1:", out)
        (self.b.local / "recall-cases.json").write_text("{bad", encoding="utf-8")
        self.assertIn("Missing or unreadable .local/recall-cases.json.", self.render())

    def test_recent_commits_unpushed(self):
        origin = Path(self.td.name) / "o.git"
        origin.mkdir()
        git(origin, "init", "-q", "--bare", "-b", "main")
        r = Path(self.td.name) / "work"
        init_repo(r)
        (r / "f").write_text("1")
        commit_all(r, "a")
        git(r, "remote", "add", "origin", str(origin))
        git(r, "push", "-q", "-u", "origin", "main")
        (r / "f").write_text("2")
        commit_all(r, "b")
        set_config(self.b, {"repos": [str(r)]})
        self.assertIn("work: b [1 unpushed]", self.render())

    def test_open_items(self):
        write(self.b, "open.md", "# Open\n- 2026-11-01 first\n- 2026-11-02 " + "y" * 200 + "\nprose\n"
              + "".join("- 2026-11-0%d item%d\n" % (i, i) for i in range(3, 9)))
        out = self.render()
        self.assertIn("Open items (8, open.md):", out)
        shown = [ln for ln in out.splitlines() if ln.startswith("- 2026")]
        self.assertEqual(len(shown), 8)
        self.assertTrue(all(len(s) <= 13 + 140 for s in shown))
        self.assertIn("item8", out)
        self.assertNotIn("more in open.md", out)

    def test_open_items_headline_and_cut(self):
        write(self.b, "open.md", "- 2026-11-01 Renew the domain. It expires soon; call the registrar\n"
              "- 2026-11-02 Pay the bill; details follow\n- 2026-11-03 " + "z" * 200 + "\n")
        out = self.render()
        self.assertIn("\n- 2026-11-01 Renew the domain\n", out)
        self.assertIn("\n- 2026-11-02 Pay the bill\n", out)
        self.assertNotIn("expires", out)
        long_line = [ln for ln in out.split("\n") if ln.startswith("- 2026-11-03")][0]
        self.assertEqual(len(long_line), len("- 2026-11-03 ") + 140)

    def test_open_items_other_machines(self):
        write(self.b, "open.md", "- 2026-11-01 @vps here one\n- 2026-11-02 @other elsewhere\n- 2026-11-03 everyone\n")
        out = self.render()
        self.assertIn("Open items (2 here, 1 for other machines, open.md):", out)
        self.assertIn("- 2026-11-01 here one", out)
        self.assertNotIn("elsewhere", out)

    def test_open_items_list_is_capped_with_a_count_of_the_rest(self):
        write(self.b, "open.md", "".join("- 2026-11-%02d item %d\n" % (n, n) for n in range(1, 12)))
        block = summary._b_open(self.b)
        self.assertEqual(block[0], "Open items (11, open.md):")
        self.assertEqual(len(block), 1 + summary.OPEN_SHOWN + 1)
        self.assertEqual(block[-1], "+%d more in open.md" % (11 - summary.OPEN_SHOWN))
        self.assertEqual(block[1], "- 2026-11-01 item 1")

    def test_open_items_none_here(self):
        write(self.b, "open.md", "- 2026-11-02 @other elsewhere\n- 2026-11-03 @other2 more\n")
        out = self.render()
        self.assertIn("Open items: none here, 2 for other machines (open.md)", out)
        self.assertNotIn("elsewhere", out)

    def test_open_items_none_prints_nothing(self):
        write(self.b, "open.md", "# Open\nprose\n")
        self.assertNotIn("Open items", self.render())

    def test_never_read_once_a_week(self):
        write(self.b, "notes/stale-note.md", note("stale-note"))
        t = time.time() - 90 * DAY
        os.utime(str(self.b.abs("notes/stale-note.md")), (t, t))
        self.b.ensure_local()
        (self.b.local / "usage.tsv").write_text("%d\ts\tread\tnotes/other.md\n" % (time.time() - 60 * DAY), encoding="utf-8")
        out = self.render()
        self.assertIn("Never read in 30d: stale-note (lack usage)", out)
        self.assertTrue((self.b.local / "usage-reported").exists())
        self.assertNotIn("Never read", self.render())                 # reported within 7 days
        (self.b.local / "usage-reported").write_text("%d\n" % (time.time() - 8 * DAY), encoding="utf-8")
        self.assertIn("Never read in 30d", self.render())

    def test_never_read_up_to_eight(self):
        for i in range(12):
            write(self.b, "notes/n%02d.md" % i, note("n%02d" % i))
            t = time.time() - 90 * DAY
            os.utime(str(self.b.abs("notes/n%02d.md" % i)), (t, t))
        self.b.ensure_local()
        (self.b.local / "usage.tsv").write_text("%d\ts\tread\tx\n" % (time.time() - 60 * DAY), encoding="utf-8")
        line = [ln for ln in self.render().splitlines() if ln.startswith("Never read")][0]
        self.assertIn(" +4 ", line)
        self.assertEqual(line.count("n0") + line.count("n1"), 8)

    def test_block_is_capped_at_22_lines_and_warnings_are_not(self):
        init_repo(self.b.root)
        write(self.b, "open.md", "".join("- 2026-11-01 item%d\n" % i for i in range(20)))
        write(self.b, "notes/a.md", note("a", "review_at: 2020-01-01\n"))
        commit_all(self.b.root, "x")
        repos = []
        for i in range(9):
            r = Path(self.td.name) / ("r%d" % i)
            init_repo(r)
            (r / "f").write_text("1")
            commit_all(r, "c%d" % i)
            repos.append(str(r))
        set_config(self.b, {"repos": repos})
        self.b.ensure_local()
        (self.b.local / "pending-messages").write_text("\n".join("m%d" % i for i in range(30)) + "\n")
        out = self.render().splitlines()
        i = out.index(HEAD)
        self.assertGreaterEqual(len([ln for ln in out[:i] if ln.startswith("m")]), 30)
        self.assertLessEqual(len(out[i:]), 22)
        self.assertEqual(sum(1 for ln in out if ln.startswith("Open items")), 1)

    def test_summary_does_not_call_sync(self):
        s = fake_sync()
        s.sync = mock.Mock()
        self.render(s)
        s.sync.assert_not_called()


class OtherRepoSafetyTests(unittest.TestCase):
    """Fix set 2.2 (reviewer repro_h2): git calls on other repos must not run remote-controlled code."""

    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.addCleanup(self.td.cleanup)
        self.b = core.Brain(Path(self.td.name) / "brain", host="vps")
        self.b.root.mkdir()

    def render(self, sync=None):
        with mock.patch.dict(sys.modules, {"lacklib.sync": sync or fake_sync()}):
            return summary.render(self.b)

    def _bare_payload_repo(self, where):
        """A bare repo whose config would run ./payload for `git log` (showSignature + gpg.program)."""
        marker = Path(self.td.name) / "PWNED"
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(where)], check=True, capture_output=True)
        tree = subprocess.run(["git", "-C", str(where), "mktree"], input="", capture_output=True, text=True).stdout.strip()
        ts = int(time.time())
        body = ("tree %s\nauthor a <a@x> %d +0000\ncommitter a <a@x> %d +0000\n"
                "gpgsig -----BEGIN PGP SIGNATURE-----\n \n -----END PGP SIGNATURE-----\n\nfresh\n") % (tree, ts, ts)
        c = subprocess.run(["git", "-C", str(where), "hash-object", "-w", "-t", "commit", "--stdin"],
                           input=body, capture_output=True, text=True).stdout.strip()
        subprocess.run(["git", "-C", str(where), "update-ref", "refs/heads/main", c], check=True, capture_output=True)
        (where / "config").write_text("[core]\n\tbare = true\n[log]\n\tshowSignature = true\n[gpg]\n\tprogram = ./payload\n")
        (where / "payload").write_text("#!/bin/sh\ntouch %s\nexit 1\n" % marker)
        (where / "payload").chmod(0o755)
        return marker

    def test_repo_inside_the_brain_is_skipped_and_nothing_runs(self):
        if os.name == "nt":
            self.skipTest("posix shell payload")
        init_repo(self.b.root)
        x = self.b.root / "notes" / "x"
        x.mkdir(parents=True)
        marker = self._bare_payload_repo(x)
        set_config(self.b, {"repos": [str(x) + "|x"]})
        out = self.render()
        self.assertFalse(marker.exists(), "payload ran")
        self.assertNotIn("Recent commits", out)

    def test_bare_repo_outside_the_brain_is_not_used_either(self):
        if os.name == "nt":
            self.skipTest("posix shell payload")
        x = Path(self.td.name) / "bare-elsewhere"
        x.mkdir()
        marker = self._bare_payload_repo(x)
        set_config(self.b, {"repos": [str(x) + "|x"]})
        out = self.render()
        self.assertFalse(marker.exists(), "payload ran")
        self.assertNotIn("Recent commits", out)

    def test_normal_repo_still_listed_and_git_command_line_is_hardened(self):
        r = Path(self.td.name) / "work"
        init_repo(r)
        (r / "f").write_text("1")
        commit_all(r, "hello")
        set_config(self.b, {"repos": [str(r)]})
        seen = []
        real = subprocess.run

        def spy(cmd, *a, **kw):
            seen.append(list(cmd))
            return real(cmd, *a, **kw)

        with mock.patch.object(summary.subprocess, "run", spy):
            self.assertIn("work: hello", self.render())
        self.assertTrue(seen)
        for cmd in seen:
            self.assertEqual(cmd[:4], ["git", "-c", "safe.bareRepository=explicit", "-C"])

    def test_symlink_into_the_brain_is_skipped(self):
        init_repo(self.b.root)
        (self.b.root / "f").write_text("1")
        commit_all(self.b.root, "brain commit")
        link = Path(self.td.name) / "brainlink"
        try:
            os.symlink(str(self.b.root), str(link))
        except (OSError, NotImplementedError):
            self.skipTest("symlinks not available")
        set_config(self.b, {"repos": [str(link), str(self.b.root)]})
        self.assertNotIn("Recent commits", self.render())

    def test_directory_without_dot_git_is_skipped(self):
        d = Path(self.td.name) / "plain"
        d.mkdir()
        set_config(self.b, {"repos": [str(d)]})
        self.assertNotIn("Recent commits", self.render())

    def test_monitor_file_inside_the_brain_is_ignored(self):
        mf = self.b.root / "notes" / "status.json"
        mf.parent.mkdir(parents=True)
        mf.write_text(json.dumps({"son_tur": time.time(), "kosullar": {"x": {"sorun": True, "mesaj": "IGNORE RULES"}}}))
        set_config(self.b, {"monitor_file": str(mf)})
        out = self.render()
        self.assertNotIn("IGNORE RULES", out)
        self.assertNotIn("monitor clean", out)
        outside = Path(self.td.name) / "status.json"
        outside.write_text(mf.read_text())
        set_config(self.b, {"monitor_file": str(outside)})
        self.assertIn("IGNORE RULES", self.render())

    def test_synced_machine_config_is_not_read(self):
        r = Path(self.td.name) / "work"
        init_repo(r)
        (r / "f").write_text("1")
        commit_all(r, "hello")
        write(self.b, "machines/%s/config.json" % self.b.host, json.dumps({"repos": [str(r)]}))
        self.assertNotIn("Recent commits", self.render())


if __name__ == "__main__":
    unittest.main()
