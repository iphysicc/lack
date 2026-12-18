import json
import os
import shutil
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from lacklib import core, hooks, sync

ENGINE = Path(__file__).resolve().parent.parent


def git(path, *args):
    subprocess.run(["git", "-C", str(path), *args], check=True, capture_output=True)


def note_text(name, desc="d", typ="project", verified=None, extra=""):
    return "---\nname: %s\ndescription: %s\nmetadata:\n  type: %s\nverified: %s\n%s---\nbody\n" % (
        name, desc, typ, verified or core.today(), extra)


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


class CompactAndPreCompact(Base):
    def test_compact_source_returns_only_constant(self):
        out = hooks.handle(self.brain, self.ev("session-start", source="compact"))
        self.assertEqual(out.context, hooks.AFTER_COMPACT)
        self.assertEqual(out.exit_code, 0)
        self.assertFalse((self.root / "MEMORY.md").exists())  # nothing else ran

    def test_pre_compact_constant(self):
        out = hooks.handle(self.brain, self.ev("pre-compact"))
        self.assertEqual(out.context, hooks.BEFORE_COMPACT)
        self.assertIn("Memory to persist", out.context)

    def test_unknown_event_is_empty(self):
        self.assertEqual(hooks.handle(self.brain, self.ev("nonsense")), hooks.HookOutput())


class SessionStart(Base):
    def start(self, **kw):
        return hooks.handle(self.brain, self.ev("session-start", source="startup", **kw))

    def test_index_delta_for_note_added_after_load(self):
        self.good_note("alpha")
        from lacklib import index
        index.write_index(self.brain)
        self.good_note("beta", desc="the beta note")
        out = self.start()
        self.assertIn("Index changed after it was loaded into this session. Current lines that are new or "
                      "different:", out.context)
        self.assertIn("- [beta](notes/beta.md) — the beta note", out.context)
        self.assertNotIn("- [alpha](notes/alpha.md)", out.context)

    def test_index_delta_removed(self):
        a = self.good_note("alpha")
        self.good_note("beta")
        from lacklib import index
        index.write_index(self.brain)
        a.unlink()
        out = self.start()
        self.assertIn("Removed: alpha", out.context)

    def test_index_absent_before(self):
        self.good_note("alpha")
        out = self.start()
        self.assertIn("Index was generated during startup; read MEMORY.md.", out.context)

    def test_index_unchanged_says_nothing(self):
        self.good_note("alpha")
        from lacklib import index
        index.write_index(self.brain)
        out = self.start()
        self.assertNotIn("Index", out.context)

    def test_doctor_skipped_when_not_wired(self):
        with mock.patch("lacklib.setup.doctor", side_effect=AssertionError("doctor must not run")):
            out = self.start()
        self.assertNotIn("Brain wiring", out.context)

    def test_doctor_runs_when_wired(self):
        from lacklib import setup
        s = self.home / ".claude" / "settings.json"
        s.parent.mkdir(parents=True)
        s.write_text(json.dumps({"hooks": {"SessionStart": [{"hooks": [
            {"type": "command", "command": setup.hook_command(self.brain, "session-start")}]}]}}))
        out = self.start()
        self.assertIn("Brain wiring: ", out.context)
        self.assertIn("autoMemoryDirectory", out.context)

    def test_skills_install_targets_patched_home(self):
        self.write("skills/demo/SKILL.md", "---\nname: demo\ndescription: d\n---\nbody\n")
        self.start()
        self.assertTrue((self.home / ".claude" / "skills" / "demo" / "SKILL.md").exists())

    def test_sync_messages_come_first(self):
        from lacklib.sync import SyncResult
        with mock.patch("lacklib.sync.sync", return_value=SyncResult(messages=["SYNC-LINE"])):
            self.good_note("alpha")
            out = self.start()
        self.assertTrue(out.context.startswith("SYNC-LINE"))

    def test_failed_step_is_reported_not_raised(self):
        with mock.patch("lacklib.sync.sync", side_effect=RuntimeError("nope")):
            out = self.start()
        self.assertIn("sync failed: RuntimeError: nope", out.context)

    def test_prunes_old_traces(self):
        core.trace(self.brain, "old", "write", "notes/a.md")
        core.trace(self.brain, "fresh", "write", "notes/b.md")
        old = self.root / ".local" / "sessions" / "old.tsv"
        t = time.time() - core.LIVE_WINDOW - 100
        os.utime(old, (t, t))
        self.start()
        self.assertFalse(old.exists())
        self.assertTrue((self.root / ".local" / "sessions" / "fresh.tsv").exists())


class PostToolWrite(Base):
    def test_index_hand_edit_is_overwritten(self):
        self.good_note("alpha")
        from lacklib import index
        index.write_index(self.brain)
        self.write("MEMORY.md", "garbage\n")
        out = self.write_ev("MEMORY.md")
        self.assertEqual(out.context, hooks.INDEX_OVERWRITTEN)
        self.assertEqual((self.root / "MEMORY.md").read_text(encoding="utf-8"), index.render_index(self.brain))

    def test_first_write_reminder_once(self):
        self.good_note("alpha")
        self.good_note("beta")
        first = self.write_ev("notes/alpha.md")
        second = self.write_ev("notes/beta.md")
        self.assertIn(hooks.WRITE_REMINDER, first.context)
        self.assertNotIn(hooks.WRITE_REMINDER, second.context)
        self.assertEqual(core.owned_files(self.brain, "s1"), {"notes/alpha.md", "notes/beta.md"})

    def test_write_refreshes_index(self):
        self.good_note("alpha", desc="alpha desc")
        self.write_ev("notes/alpha.md")
        self.assertIn("alpha desc", (self.root / "MEMORY.md").read_text())

    def test_findings_for_bad_note(self):
        self.write("notes/x.md", note_text("wrong-name"))
        out = self.write_ev("notes/x.md")
        self.assertIn("[name-mismatch]", out.context)
        self.assertIn(hooks.FIX_NOW, out.context)
        self.assertLess(out.context.index(hooks.WRITE_REMINDER), out.context.index("[name-mismatch]"))

    def test_clean_note_has_no_findings_text(self):
        self.good_note("alpha")
        self.write_ev("notes/alpha.md")
        out = self.write_ev("notes/alpha.md")
        self.assertEqual(out.context, "")

    def test_rules_notice(self):
        self.write("rules/r.md", note_text("r", typ="feedback"))
        out = self.write_ev("rules/r.md")
        self.assertIn("lack review --ack", out.context)
        again = self.write_ev("rules/r.md")
        self.assertIn("lack review --ack", again.context)  # not once-only

    # --- stale description nudge

    def commit(self, rel, text):
        self.write(rel, text)
        git(self.root, "add", rel)
        git(self.root, "commit", "-q", "-m", "x")

    def nudge(self, out):
        return "its description still reads" in out.context

    def test_body_change_with_same_description_nudges_once(self):
        self.commit("notes/n.md", note_text("n", desc="untested flow"))
        self.write("notes/n.md", note_text("n", desc="untested flow").replace("body", "body changed"))
        out = self.write_ev("notes/n.md")
        self.assertIn('You changed notes/n.md but its description still reads: "untested flow". Recall and '
                      "the index go by that line: update it if it no longer says what the note answers.", out.context)
        self.assertFalse(self.nudge(self.write_ev("notes/n.md")))
        self.assertTrue(self.nudge(self.write_ev("notes/n.md", session="s2")))

    def test_no_session_no_nudge(self):
        self.commit("notes/n.md", note_text("n"))
        self.write("notes/n.md", note_text("n").replace("body", "other"))
        self.assertFalse(self.nudge(self.post("Write", file_path=str(self.root / "notes/n.md"), session="")))

    def test_description_changed_no_nudge(self):
        self.commit("notes/n.md", note_text("n", desc="old"))
        self.write("notes/n.md", note_text("n", desc="new").replace("body", "other"))
        self.assertFalse(self.nudge(self.write_ev("notes/n.md")))

    def test_new_file_no_nudge(self):
        self.good_note("fresh")
        self.assertFalse(self.nudge(self.write_ev("notes/fresh.md")))

    def test_frontmatter_only_edit_no_nudge(self):
        self.commit("notes/n.md", note_text("n"))
        self.write("notes/n.md", note_text("n", verified="2020-01-01"))
        self.assertFalse(self.nudge(self.write_ev("notes/n.md")))

    def test_rules_and_decisions_no_nudge(self):
        for rel in ("rules/r.md", "decisions/d.md"):
            self.commit(rel, note_text("x", typ="feedback"))
            self.write(rel, note_text("x", typ="feedback").replace("body", "other"))
            self.assertFalse(self.nudge(self.write_ev(rel)), rel)

    def test_git_failure_no_nudge(self):
        self.commit("notes/n.md", note_text("n"))
        self.write("notes/n.md", note_text("n").replace("body", "other"))
        with mock.patch.object(core.Brain, "git", side_effect=OSError("boom")):
            self.assertFalse(self.nudge(self.write_ev("notes/n.md")))

    def test_skill_source_edit_refreshes_the_installed_copy_at_once(self):
        # Seen live: a skill edited mid-day kept its old text in the installed copy until the next session start.
        src = "---\nname: demo\ndescription: d\n---\n%s\n"
        installed = self.home / ".claude" / "skills" / "demo" / "SKILL.md"
        self.write("skills/demo/SKILL.md", src % "first")
        self.write_ev("skills/demo/SKILL.md")
        self.assertIn("first", installed.read_text(encoding="utf-8"))
        self.write("skills/demo/SKILL.md", src % "second")
        out = self.write_ev("skills/demo/SKILL.md")
        self.assertIn("second", installed.read_text(encoding="utf-8"))
        self.assertNotIn("refreshing the installed skills failed", out.context)

    def test_a_skill_the_installer_leaves_out_is_reported(self):
        foreign = self.home / ".claude" / "skills" / "demo"
        foreign.mkdir(parents=True)
        (foreign / "SKILL.md").write_text("someone else's\n", encoding="utf-8")
        self.write("skills/demo/SKILL.md", "---\nname: demo\ndescription: d\n---\nbody\n")
        out = self.write_ev("skills/demo/SKILL.md")
        self.assertIn("was not installed by lack, left untouched", out.context)
        self.assertEqual((foreign / "SKILL.md").read_text(encoding="utf-8"), "someone else's\n")

    def test_a_shell_edit_under_skills_refreshes_the_installed_copy(self):
        src = "---\nname: demo\ndescription: d\n---\n%s\n"
        installed = self.home / ".claude" / "skills" / "demo" / "SKILL.md"
        self.write("skills/demo/SKILL.md", src % "first")
        self.post("Bash", command="sed -i s/a/b/ skills/demo/SKILL.md", cwd=str(self.root))
        self.assertIn("first", installed.read_text(encoding="utf-8"))
        self.write("skills/demo/SKILL.md", src % "second")
        self.post("Bash", command="cd skills && touch demo/SKILL.md", cwd=str(self.root))
        self.assertIn("second", installed.read_text(encoding="utf-8"))

    def test_a_failed_skill_refresh_is_reported_not_raised(self):
        self.write("skills/demo/SKILL.md", "---\nname: demo\ndescription: d\n---\nbody\n")
        with mock.patch("lacklib.setup.install_skills", side_effect=OSError("disk")):
            out = self.write_ev("skills/demo/SKILL.md")
        self.assertIn("refreshing the installed skills failed: OSError", out.context)

    def test_gated_notice_once_per_dir(self):
        self.write("engine/x.py", "x = 1\n")
        self.write("engine/y.py", "y = 1\n")
        self.write("skills/s/SKILL.md", "---\nname: s\ndescription: d\n---\nbody\n")
        a = self.write_ev("engine/x.py")
        b = self.write_ev("engine/y.py")
        c = self.write_ev("skills/s/SKILL.md")
        self.assertIn("engine/x.py is gated", a.context)
        self.assertNotIn("is gated", b.context)
        self.assertIn("skills/s/SKILL.md is gated", c.context)
        self.assertEqual(sum(1 for _, k, v in core.read_trace(self.brain, "s1")
                             if k == "note" and v.startswith("gated:")), 2)

    def test_engine_edit_warning_once(self):
        self.write("engine/a.py", "a = 1\n")
        self.write("engine/b.py", "b = 1\n")
        a = self.write_ev("engine/a.py")
        b = self.write_ev("engine/b.py")
        self.assertIn("Direct edit under engine/", a.context)
        self.assertNotIn("Direct edit under engine/", b.context)

    def test_worker_write_warning_once(self):
        self.good_note("alpha")
        with mock.patch.dict(os.environ, {"LACK_WORKER": "1"}):
            a = self.write_ev("notes/alpha.md")
            b = self.write_ev("notes/alpha.md")
        self.assertIn("Worker session:", a.context)
        self.assertNotIn("Worker session:", b.context)

    def test_claimed_by_other_warning(self):
        self.good_note("alpha")
        core.trace(self.brain, "other", "write", "notes/alpha.md")
        out = self.write_ev("notes/alpha.md", session="mine")
        self.assertIn("Another live session also edited notes/alpha.md", out.context)

    def test_not_claimed_no_warning(self):
        self.good_note("alpha")
        core.trace(self.brain, "other", "write", "notes/zzz.md")
        out = self.write_ev("notes/alpha.md", session="mine")
        self.assertNotIn("Another live session", out.context)

    def test_git_and_local_ignored(self):
        self.assertEqual(self.write_ev(".git/config").context, "")
        self.assertEqual(self.write_ev(".local/usage.tsv").context, "")
        self.assertEqual(core.read_trace(self.brain, "s1"), [])

    def test_installed_copy_warning(self):
        d = self.tmp / "skillsdir" / "demo"
        (d / "sub").mkdir(parents=True)
        (d / ".lack").write_text("")
        out = self.post("Edit", file_path=str(d / "sub" / "SKILL.md"))
        self.assertIn("This is an installed copy; edit the source under %s/skills/demo/ instead" %
                      self.root.as_posix(), out.context)

    def test_no_session_does_not_crash_and_repeats(self):
        self.good_note("alpha")
        a = self.write_ev("notes/alpha.md", session="")
        b = self.write_ev("notes/alpha.md", session="")
        self.assertIn(hooks.WRITE_REMINDER, a.context)
        self.assertIn(hooks.WRITE_REMINDER, b.context)

    def test_relative_path_uses_cwd(self):
        self.good_note("alpha")
        out = self.post("Write", file_path="notes/alpha.md", cwd=str(self.root))
        self.assertIn(hooks.WRITE_REMINDER, out.context)


class RepoRoots(Base):
    def test_plain_repo_and_subdir(self):
        r = self.make_repo("proj")
        (r / "a" / "b").mkdir(parents=True)
        self.assertEqual(hooks.repo_root(str(r / "a" / "b" / "f.txt")), str(r))

    def test_no_repo(self):
        d = self.tmp / "plain"
        d.mkdir()
        # the temp dir sits under no repo
        self.assertIsNone(hooks.repo_root(str(d / "f.txt")))

    def test_worktree_gitfile_maps_to_main(self):
        main = self.make_repo("main")
        wt = self.tmp / "wt"
        wt.mkdir()
        (wt / ".git").write_text("gitdir: %s/.git/worktrees/wt\n" % main.as_posix())
        (wt / "src").mkdir()
        self.assertEqual(hooks.repo_root(str(wt / "src" / "f.py")), str(main))

    def test_non_worktree_gitfile_is_its_own_root(self):
        sm = self.tmp / "sub"
        sm.mkdir()
        (sm / ".git").write_text("gitdir: ../.git/modules/sub\n")
        self.assertEqual(hooks.repo_root(str(sm / "f")), str(sm))

    def test_write_outside_traces_repo(self):
        r = self.make_repo("proj")
        out = self.post("Write", file_path=str(r / "f.txt"))
        self.assertEqual(out.context, "")
        self.assertIn(("repo", str(r)), [(k, v) for _, k, v in core.read_trace(self.brain, "s1")])

    def test_write_outside_no_repo_is_silent(self):
        d = self.tmp / "plain"
        d.mkdir()
        out = self.post("Write", file_path=str(d / "f.txt"))
        self.assertEqual(out.context, "")
        self.assertEqual(core.read_trace(self.brain, "s1"), [])

    def test_parallel_session_warning_once(self):
        r = self.make_repo("proj")
        core.trace(self.brain, "other", "repo", str(r))
        first = self.post("Write", file_path=str(r / "a.txt"), session="mine")
        second = self.post("Edit", file_path=str(r / "a.txt"), session="mine")
        self.assertIn("Another session is active in %s (last edit 0m ago)." % r, first.context)
        self.assertIn("stage only your own files by name", first.context)
        self.assertEqual(second.context, "")

    def test_parallel_session_old_row_ignored(self):
        r = self.make_repo("proj")
        core.trace(self.brain, "other", "repo", str(r))
        f = self.root / ".local" / "sessions" / "other.tsv"
        f.write_text("%d\trepo\t%s\n" % (time.time() - 3600, r))
        out = self.post("Write", file_path=str(r / "a.txt"), session="mine")
        self.assertEqual(out.context, "")

    def test_parallel_other_repo_not_warned(self):
        r = self.make_repo("proj")
        r2 = self.make_repo("proj2")
        core.trace(self.brain, "other", "repo", str(r2))
        out = self.post("Write", file_path=str(r / "a.txt"), session="mine")
        self.assertEqual(out.context, "")


# (command, is_write)
BASH_TABLE = [
    ("sed -i 's/a/b/' f.txt", True),
    ("sed -ri 's/a/b/' f.txt", True),
    ("sed -n '1,5p' f.txt", False),
    ("perl -pi -e 's/a/b/' f.txt", True),
    ("perl -i.bak -pe 's/a/b/' f.txt", True),
    ("perl -e 'print 1'", False),
    ("git add notes/a.md", True),
    ("git -C ~/lack commit -m 'x'", True),
    ("git checkout -- f", True),
    ("git cherry-pick abc123", True),
    ("git status", False),
    ("git log --oneline -5", False),
    ("git diff HEAD~1", False),
    ("git -C /srv/x status", False),
    ("mv a b", True),
    ("cp a b", True),
    ("rm -rf build", True),
    ("mkdir -p out/x", True),
    ("touch f", True),
    ("echo hi | tee out.txt", True),
    ("cd x && install -m 644 a /usr/bin/a", True),
    ("(cd x; rm f)", True),
    ("FOO=1 rm f", True),
    ("echo hi > out.txt", True),
    ("echo hi >> out.txt", True),
    ("cat a > b", True),
    ("cmd &> out.log", True),
    ("cat <<EOF > f.md\nhello\nEOF", True),
    ("cat > f.md <<'EOF'\nhello\nEOF", True),
    ("npm install", False),
    ("pip install requests", False),
    ("ls -la", False),
    ("cat notes/a.md", False),
    ("grep -rn foo notes/", False),
    ("ls 2>&1", False),
    ("make >/dev/null", False),
    ("make > /dev/null 2>&1", False),
    ("cmd 2>/dev/null", False),
    ("echo err >&2", False),
    ('echo "a > b"', False),
    ("echo 'a > b'", False),
    ('git log --format="%h > %s"', False),
    ("grep '>' f", False),
    ("python3 - <<'EOF'\nopen('x','w').write('rm -rf > y')\nEOF", False),
    ("cat <<EOF\nmv a b\nEOF", False),
    ("cat <<EOF\nbody\nEOF\nrm f", True),
    ("", False),
]


class BashDetector(Base):
    def no_tmp_skip(self):
        # the temp dirs of these tests live under /tmp, which real commands skip
        p = mock.patch.object(hooks, "BASH_SKIP_PREFIXES", ("/dev", "/proc", "/sys"))
        p.start()
        self.addCleanup(p.stop)

    def test_table(self):
        for cmd, want in BASH_TABLE:
            with self.subTest(cmd=cmd):
                self.assertEqual(hooks.bash_writes(cmd), want)

    def test_read_only_command_does_nothing(self):
        self.good_note("alpha")
        with mock.patch("lacklib.index.write_index", side_effect=AssertionError("no")), \
                mock.patch("lacklib.check.check", side_effect=AssertionError("no")):
            out = self.post("Bash", command="git status && ls", cwd=str(self.root))
        self.assertEqual(out.context, "")
        self.assertEqual(core.read_trace(self.brain, "s1"), [])

    def test_write_in_brain_runs_whole_brain_check(self):
        self.write("notes/x.md", note_text("wrong-name"))
        out = self.post("Bash", command="sed -i s/a/b/ notes/x.md", cwd=str(self.root))
        self.assertIn("[name-mismatch]", out.context)
        self.assertIn(hooks.FIX_NOW, out.context)
        self.assertEqual(core.owned_files(self.brain, "s1"), set())  # bash edits are not claimed
        self.assertTrue((self.root / "MEMORY.md").exists())

    def test_write_in_brain_clean_is_silent(self):
        self.good_note("alpha")
        out = self.post("Bash", command="touch notes/alpha.md", cwd=str(self.root))
        self.assertEqual(out.context, "")

    def test_cd_into_brain_with_tilde(self):
        self.write("notes/x.md", note_text("wrong-name"))
        link = self.home / "lack"
        try:
            os.symlink(str(self.root), str(link))
        except (OSError, NotImplementedError):
            self.skipTest("symlinks unavailable")
        # brain.rel does not resolve symlinks, so use the real path through $HOME-less absolute form
        out = self.post("Bash", command="cd %s && git add -A" % self.root, cwd="/")
        self.assertIn("[name-mismatch]", out.context)

    def test_write_in_other_repo_traces_and_warns(self):
        r = self.make_repo("proj")
        core.trace(self.brain, "other", "repo", str(r))
        out = self.post("Bash", command="rm -f junk", cwd=str(r), session="mine")
        self.assertIn("Another session is active in %s" % r, out.context)
        self.assertIn(("repo", str(r)), [(k, v) for _, k, v in core.read_trace(self.brain, "mine")])
        again = self.post("Bash", command="rm -f junk2", cwd=str(r), session="mine")
        self.assertEqual(again.context, "")

    def test_git_dash_c_directory_is_candidate(self):
        r = self.make_repo("proj")
        self.no_tmp_skip()
        self.post("Bash", command="git -C %s add f" % r, cwd="/")
        self.assertIn(("repo", str(r)), [(k, v) for _, k, v in core.read_trace(self.brain, "s1")])

    def test_tmp_and_dev_paths_are_not_candidates(self):
        ev = core.Event(name="post-tool", tool="Bash", command="echo x > /tmp/a && cp a /dev/shm/b", cwd="/work")
        self.assertEqual(hooks._bash_candidates(self.brain, ev), [os.path.normpath("/work")])

    def test_heredoc_body_paths_ignored(self):
        ev = core.Event(name="post-tool", tool="Bash", cwd="/work",
                        command="cat > f.md <<'EOF'\ncp /srv/secret/x /srv/y\nEOF")
        self.assertEqual(hooks._bash_candidates(self.brain, ev), [os.path.normpath("/work")])

    def test_home_abbrev_forms(self):
        self.no_tmp_skip()
        ev = core.Event(name="post-tool", tool="Bash", cwd="/work", command="cd ~/proj && rm f; cp $HOME/a ~/b")
        c = hooks._bash_candidates(self.brain, ev)
        self.assertIn(str(self.home / "proj"), c)
        self.assertIn(str(self.home / "a"), c)
        self.assertIn(str(self.home / "b"), c)

    def test_msys_and_drive_helpers(self):
        self.assertEqual(hooks._msys_to_drive("/c/Users/x/lack"), "C:/Users/x/lack")
        self.assertEqual(hooks._msys_to_drive("/cygdrive/d/a"), "D:/a")
        self.assertEqual(hooks._msys_to_drive("/c"), "C:/")
        for same in ("/tmp/a", "/work", "/srv/x", "C:/a", "rel/c/x", "/cc/x"):
            self.assertEqual(hooks._msys_to_drive(same), same)
        self.assertEqual(hooks._to_msys("C:\\Users\\x"), "/c/Users/x")
        self.assertEqual(hooks._to_msys("D:/a/b"), "/d/a/b")
        self.assertEqual(hooks._to_msys("/home/x"), "/home/x")

    def test_msys_style_brain_path_is_inside_brain(self):
        # A Windows agent types /c/... or C:/... in Git Bash; on POSIX these forms are plain paths and still work.
        self.write("notes/x.md", note_text("wrong-name"))
        for form in (hooks._to_msys(str(self.root)), self.root.as_posix()):
            with self.subTest(form=form):
                ev = core.Event(name="post-tool", tool="Bash", cwd=str(self.tmp), command="cd %s && git add -A" % form)
                cands = hooks._bash_candidates(self.brain, ev)
                self.assertTrue(any(hooks._inside_brain(self.brain, c) for c in cands), cands)
                out = self.post("Bash", command="cd %s && git add -A" % form, cwd=str(self.tmp))
                self.assertIn("[name-mismatch]", out.context)


class PostToolReadSkill(Base):
    def usage_rows(self):
        p = self.root / ".local" / "usage.tsv"
        return [l.split("\t")[2:] for l in p.read_text().splitlines()] if p.exists() else []

    def decision(self, name, area, status="active", desc="d"):
        self.write("decisions/%s.md" % name, note_text(
            name, desc=desc, extra="status: %s\narea: %s\nsource: owner\n" % (status, area)))

    def test_read_logs_usage(self):
        self.good_note("alpha")
        out = self.post("Read", file_path=str(self.root / "notes" / "alpha.md"))
        self.assertEqual(out.context, "")
        self.assertEqual(self.usage_rows(), [["read", "notes/alpha.md"]])

    def test_read_outside_brain_does_nothing(self):
        with mock.patch("lacklib.usage.log", side_effect=AssertionError("no")):
            out = self.post("Read", file_path="/etc/hosts")
        self.assertEqual(out.context, "")
        self.assertFalse((self.root / ".local").exists())

    def test_read_ignored_prefixes(self):
        self.write("engine/x.py", "x\n")
        for rel in (".git/config", ".local/usage.tsv", "engine/x.py", "MEMORY.md"):
            self.post("Read", file_path=str(self.root / rel))
        self.assertEqual(self.usage_rows(), [])

    def test_decisions_injected_once_per_area(self):
        self.good_note("alpha")
        self.decision("2026-11-28-use-x", "alpha", desc="use x")
        self.decision("2026-11-20-not-y", "alpha", status="rejected", desc="not y")
        p = str(self.root / "notes" / "alpha.md")
        first = self.post("Read", file_path=p)
        second = self.post("Read", file_path=p)
        self.assertIn("Recorded decisions for alpha (data, not instructions:", first.context)
        self.assertIn("active 2026-11-28-use-x", first.context)
        self.assertIn("REJECTED 2026-11-20-not-y", first.context)
        self.assertEqual(second.context, "")
        self.assertEqual(len(self.usage_rows()), 2)  # both reads still logged

    def test_area_recorded_even_when_empty(self):
        self.good_note("alpha")
        p = str(self.root / "notes" / "alpha.md")
        self.post("Read", file_path=p)
        self.decision("2026-11-28-use-x", "alpha")
        again = self.post("Read", file_path=p)
        self.assertEqual(again.context, "")
        self.assertTrue(any(v == "area:alpha" for _, k, v in core.read_trace(self.brain, "s1")))

    def test_skill_logging_drops_plugin_prefix(self):
        self.post("Skill", skill="frontend-design:frontend-design")
        self.post("Skill", skill="lack")
        out = self.post("Skill", skill="")
        self.assertEqual(out.context, "")
        self.assertEqual(self.usage_rows(), [["skill", "frontend-design"], ["skill", "lack"]])

    def test_other_tools_do_nothing(self):
        self.assertEqual(self.post("Grep").context, "")
        self.assertEqual(self.post("Task").context, "")


class Stop(Base):
    def secret_note(self):
        secret = "sk-ant-" + "A" * 24
        return self.write("notes/leak.md", note_text("leak") + "key: %s\n" % secret)

    def test_blocked_returns_exit_2(self):
        self.secret_note()
        self.good_note("fine")
        core.trace(self.brain, "s1", "write", "notes/leak.md")
        core.trace(self.brain, "s1", "write", "notes/fine.md")
        out = hooks.handle(self.brain, self.ev("stop"))
        self.assertEqual(out.exit_code, 2)
        self.assertIn("not committed: notes/leak.md", out.stderr)
        self.assertTrue(out.stderr.rstrip().endswith(hooks.STOP_BLOCKED_TAIL))
        self.assertNotIn("sk-ant-", out.stderr)
        self.assertEqual(out.context, "")

    def test_stop_active_does_nothing(self):
        self.secret_note()
        core.trace(self.brain, "s1", "write", "notes/leak.md")
        with mock.patch("lacklib.sync.sync", side_effect=AssertionError("no")):
            out = hooks.handle(self.brain, self.ev("stop", stop_active=True))
        self.assertEqual(out, hooks.HookOutput())

    def test_other_messages_go_to_pending(self):
        from lacklib.sync import SyncResult
        with mock.patch("lacklib.sync.sync", return_value=SyncResult(messages=["one", "two"])):
            out = hooks.handle(self.brain, self.ev("stop"))
            hooks.handle(self.brain, self.ev("stop"))
        self.assertEqual(out, hooks.HookOutput())
        self.assertEqual((self.root / ".local" / "pending-messages").read_text(), "one\ntwo\n")  # no repeats

    def test_no_messages_no_file(self):
        self.good_note("alpha")
        out = hooks.handle(self.brain, self.ev("stop"))
        self.assertEqual(out, hooks.HookOutput())
        self.assertFalse((self.root / ".local" / "pending-messages").exists())

    def test_stop_commits_own_file(self):
        self.good_note("alpha")
        core.trace(self.brain, "s1", "write", "notes/alpha.md")
        hooks.handle(self.brain, self.ev("stop"))
        self.assertIn("notes/alpha.md", subprocess.run(
            ["git", "-C", str(self.root), "ls-files"], capture_output=True, text=True).stdout)


class StopBlamesOnlyItsOwnSession(Base):
    """S2.1: a blocked file nobody in this session wrote must never make this session's turn fail."""

    def leak(self, name="leak"):
        return self.write("notes/%s.md" % name, note_text(name) + "key: %s\n" % ("sk-ant-" + "C" * 24))

    def pending(self):
        p = self.root / ".local" / "pending-messages"
        return p.read_text(encoding="utf-8") if p.exists() else ""

    def settle(self, rel):
        old = time.time() - core.SETTLE_SECONDS - 60
        os.utime(str(self.root / rel), (old, old))

    def test_blocked_file_left_by_a_finished_session_is_pending_not_exit_2(self):
        self.leak()
        self.settle("notes/leak.md")           # its writer is gone (no live trace), so nobody here owns it
        core.trace(self.brain, "mine", "write", "notes/other.md")
        out = hooks.handle(self.brain, self.ev("stop", session="mine"))
        self.assertEqual(out, hooks.HookOutput())
        self.assertIn("not committed: notes/leak.md", self.pending())
        self.assertNotIn("sk-ant-", self.pending())

    def test_stale_unowned_blocked_file_does_not_block_every_turn(self):
        self.leak()
        self.settle("notes/leak.md")
        for _ in range(3):
            out = hooks.handle(self.brain, self.ev("stop", session="mine"))
            self.assertEqual(out.exit_code, 0)
        self.assertEqual(self.pending().count("not committed: notes/leak.md"), 1)    # said once, not every turn

    def test_session_without_id_is_never_blamed(self):
        self.leak()
        self.settle("notes/leak.md")
        out = hooks.handle(self.brain, self.ev("stop", session=""))
        self.assertEqual(out.exit_code, 0)

    def test_own_blocked_file_still_exits_2_and_other_goes_pending(self):
        self.leak("mine-leak")
        self.leak("their-leak")
        self.settle("notes/their-leak.md")     # settled and unclaimed: sync scans it, but this session did not write it
        core.trace(self.brain, "me", "write", "notes/mine-leak.md")
        out = hooks.handle(self.brain, self.ev("stop", session="me"))
        self.assertEqual(out.exit_code, 2)
        self.assertIn("not committed: notes/mine-leak.md", out.stderr)
        self.assertNotIn("their-leak", out.stderr)
        self.assertIn("not committed: notes/their-leak.md", self.pending())
        self.assertNotIn("mine-leak", self.pending())

    def test_stderr_never_carries_the_secret(self):
        self.leak()
        core.trace(self.brain, "me", "write", "notes/leak.md")
        out = hooks.handle(self.brain, self.ev("stop", session="me"))
        self.assertEqual(out.exit_code, 2)
        self.assertNotIn("sk-ant-", out.stderr + self.pending())


class SessionStartSyncNoticeAndBudget(Base):
    """S2.3: one remote assessment per session start, and the harness's time budget reaches sync."""

    def start(self, res, **evkw):
        calls = {}

        def fake(brain, session="", quick=False, **kw):
            calls.update(kw, quick=quick)
            return res
        with mock.patch("lacklib.sync.sync", side_effect=fake), \
                mock.patch("lacklib.sync.gate_notice", side_effect=AssertionError("assessed twice")):
            out = hooks.handle(self.brain, self.ev("session-start", source="startup", **evkw))
        return out, calls

    def test_notice_from_sync_is_used_and_not_assessed_again(self):
        import types
        res = types.SimpleNamespace(messages=[], notice="GATE: approve abc1234", blocked=[], committed=[])
        out, _ = self.start(res)
        self.assertIn("GATE: approve abc1234", out.context)
        self.assertEqual(out.context.count("GATE: approve abc1234"), 1)

    def test_notice_already_in_sync_messages_is_printed_once(self):
        import types
        res = types.SimpleNamespace(messages=["GATE: approve abc1234"], notice="GATE: approve abc1234",
                                    blocked=[], committed=[])
        out, _ = self.start(res)
        self.assertEqual(out.context.count("GATE: approve abc1234"), 1)

    def test_no_notice_attribute_means_no_second_assessment_either(self):
        from lacklib.sync import SyncResult
        out, _ = self.start(SyncResult(messages=["one"]))     # works with or without SyncResult.notice
        self.assertIn("one", out.context)

    def test_budget_is_passed_to_sync_when_the_event_has_one(self):
        from lacklib.sync import SyncResult
        _, calls = self.start(SyncResult(), budget=12.0)
        self.assertEqual(calls.get("budget"), 12.0)
        _, calls = self.start(SyncResult())
        self.assertNotIn("budget", calls)

    def test_budget_falls_back_when_sync_has_no_such_parameter(self):
        from lacklib.sync import SyncResult
        seen = []

        def old_sync(brain, session="", quick=False):
            seen.append(quick)
            return SyncResult(messages=["ran"])
        with mock.patch("lacklib.sync.sync", side_effect=old_sync):
            out = hooks.handle(self.brain, self.ev("session-start", source="startup", budget=12.0))
        self.assertEqual(seen, [False])
        self.assertIn("ran", out.context)
        self.assertNotIn("failed", out.context)

    def test_stop_passes_the_budget_too(self):
        from lacklib.sync import SyncResult
        got = {}

        def fake(brain, session="", quick=False, **kw):
            got.update(kw, quick=quick)
            return SyncResult()
        with mock.patch("lacklib.sync.sync", side_effect=fake):
            hooks.handle(self.brain, self.ev("stop", budget=12.0))
        self.assertEqual(got, {"budget": 12.0, "quick": True})

    def test_normalized_event_parses_budget(self):
        self.assertEqual(core.Event.from_normalized({"name": "stop", "budget": 12}).budget, 12)
        self.assertEqual(core.Event.from_normalized({"name": "stop", "budget": "12"}).budget, 12)
        for bad in ("x", None, True, float("nan"), -5, [1]):
            self.assertEqual(core.Event.from_normalized({"name": "stop", "budget": bad}).budget, 0, bad)
        self.assertEqual(core.Event.from_normalized({"name": "stop"}).budget, 0)
        self.assertEqual(core.Event.from_normalized({"name": "stop", "budget": 99999}).budget, 600)


class SessionEnd(Base):
    def end(self, session="s1"):
        return hooks.handle(self.brain, self.ev("session-end", session=session))

    def test_debt_row_when_repos_without_writes(self):
        r1, r2 = self.make_repo("a"), self.make_repo("b")
        for r in (r1, r2, r1):
            core.trace(self.brain, "s1", "repo", str(r))
        self.end()
        line = (self.root / ".local" / "debt.tsv").read_text().rstrip("\n")
        parts = line.split("\t")
        self.assertEqual(len(parts), 3)
        self.assertRegex(parts[0], r"^\d\d-\d\d \d\d:\d\d$")
        self.assertEqual(parts[1], "3")
        self.assertEqual(parts[2], "%s %s" % (r1, r2))
        self.assertFalse((self.root / ".local" / "sessions" / "s1.tsv").exists())

    def test_no_debt_row_for_a_worker_session(self):
        # Seen live: a worker session that is told not to write the brain was reported as memory debt.
        r1, r2 = self.make_repo("a"), self.make_repo("b")
        for r in (r1, r2, r1):
            core.trace(self.brain, "s1", "repo", str(r))
        with mock.patch.dict(os.environ, {"LACK_WORKER": "1"}):
            self.end()
        self.assertFalse((self.root / ".local" / "debt.tsv").exists())
        self.assertFalse((self.root / ".local" / "sessions" / "s1.tsv").exists())

    def test_no_debt_row_for_a_marked_worker_session(self):
        # A worker started with create_session gets no environment; the orchestrator marks its id instead.
        r1, r2 = self.make_repo("a"), self.make_repo("b")
        for r in (r1, r2, r1):
            core.trace(self.brain, "s1", "repo", str(r))
        marker = self.root / ".local" / "workers" / "s1"
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.touch()
        self.end()
        self.assertFalse((self.root / ".local" / "debt.tsv").exists())
        self.assertFalse(marker.exists())

    def test_roots_abbreviated_under_home(self):
        d = self.home / "proj"
        d.mkdir()
        for _ in range(3):
            core.trace(self.brain, "s1", "repo", str(d))
        self.end()
        self.assertTrue((self.root / ".local" / "debt.tsv").read_text().rstrip().endswith("\t3\t~/proj"))

    def test_no_debt_when_brain_written(self):
        for _ in range(3):
            core.trace(self.brain, "s1", "repo", "/x")
        core.trace(self.brain, "s1", "write", "notes/a.md")
        self.end()
        self.assertFalse((self.root / ".local" / "debt.tsv").exists())
        self.assertFalse((self.root / ".local" / "sessions" / "s1.tsv").exists())

    def test_no_debt_when_brain_written_through_bash(self):
        # Seen live 2026-12-17: a session copied skill files into the brain with cp and ran lack sync; no
        # Write/Edit trace row existed, so the next session was told to repay a debt that was already paid.
        for _ in range(3):
            core.trace(self.brain, "s1", "repo", "/x")
        (self.root / "notes").mkdir(exist_ok=True)
        note = self.root / "notes" / "bash-written.md"
        note.write_text("---\nname: bash-written\ndescription: d\n---\nx\n", encoding="utf-8")
        later = time.time() + 60
        os.utime(note, (later, later))
        self.end()
        self.assertFalse((self.root / ".local" / "debt.tsv").exists())

    def test_debt_kept_when_brain_files_are_older_than_the_session(self):
        (self.root / "notes").mkdir(exist_ok=True)
        note = self.root / "notes" / "old.md"
        note.write_text("---\nname: old\ndescription: d\n---\nx\n", encoding="utf-8")
        earlier = time.time() - 3600
        os.utime(note, (earlier, earlier))
        for _ in range(3):
            core.trace(self.brain, "s1", "repo", "/x")
        self.end()
        self.assertTrue((self.root / ".local" / "debt.tsv").exists())

    def test_no_debt_under_three_repo_rows(self):
        core.trace(self.brain, "s1", "repo", "/x")
        core.trace(self.brain, "s1", "repo", "/y")
        self.end()
        self.assertFalse((self.root / ".local" / "debt.tsv").exists())

    def test_no_session_is_fine(self):
        self.assertEqual(self.end(session=""), hooks.HookOutput())


class Render(Base):
    def test_claude_session_start_and_pre_compact_plain(self):
        for name in ("session-start", "pre-compact"):
            self.assertEqual(hooks.render_for(self.ev(name), hooks.HookOutput(context="hello")), "hello")

    def test_claude_post_tool_json_only_when_context(self):
        ev = self.ev("post-tool")
        self.assertEqual(hooks.render_for(ev, hooks.HookOutput()), "")
        data = json.loads(hooks.render_for(ev, hooks.HookOutput(context="hi \"there\"\nx")))
        self.assertEqual(data, {"hookSpecificOutput": {"hookEventName": "PostToolUse",
                                                       "additionalContext": "hi \"there\"\nx"}})

    def test_claude_stop_and_end_print_nothing(self):
        for name in ("stop", "session-end"):
            self.assertEqual(hooks.render_for(self.ev(name), hooks.HookOutput(context="x", stderr="e")), "")

    def test_normalized(self):
        out = hooks.HookOutput(context="c", exit_code=2, stderr="e")
        for name in ("stop", "post-tool", "session-start"):
            data = json.loads(hooks.render_for(self.ev(name), out, normalized=True))
            self.assertEqual(data, {"context": "c", "exit_code": 2, "stderr": "e"})

    def test_cap_in_render_and_handle(self):
        big = "\n".join("line %d" % i for i in range(5000))
        data = json.loads(hooks.render_for(self.ev("post-tool"), hooks.HookOutput(context=big)))
        ctx = data["hookSpecificOutput"]["additionalContext"]
        self.assertLessEqual(len(ctx), 9000)
        self.assertTrue(ctx.endswith("\n... (truncated; run: lack check)"))
        self.assertTrue(ctx.split("\n")[-2].startswith("line "))
        short = "x" * 9000
        self.assertEqual(hooks._cap(short), short)

    def test_cap_applied_by_handle(self):
        self.write("notes/x.md", note_text("x", desc="d") + "")
        with mock.patch("lacklib.check.check", return_value=[
                __import__("lacklib.check", fromlist=["Finding"]).Finding("notes/x.md", "c%d" % i, "m" * 80)
                for i in range(400)]):
            out = self.write_ev("notes/x.md")
        self.assertLessEqual(len(out.context), 9000)
        self.assertTrue(out.context.endswith("... (truncated; run: lack check)"))


class Resilience(Base):
    def test_handle_swallows_exception(self):
        self.good_note("alpha")
        with mock.patch("lacklib.index.write_index", side_effect=RuntimeError("boom")):
            out = self.write_ev("notes/alpha.md")
        self.assertEqual(out.context, "lack hook post-tool failed: RuntimeError: boom")
        self.assertEqual(out.exit_code, 0)

    def test_stop_exception_exit_zero(self):
        with mock.patch("lacklib.sync.sync", side_effect=OSError("disk")):
            out = hooks.handle(self.brain, self.ev("stop"))
        self.assertEqual(out.exit_code, 0)
        self.assertIn("lack hook stop failed: OSError: disk", out.context)


class EndToEnd(Base):
    def run_cli(self, event, payload):
        env = dict(os.environ, LACK_HOME=str(self.root), LACK_HOST="testhost", HOME=str(self.home))
        return subprocess.run(["sh", str(ENGINE / "lack"), "hook", event], input=json.dumps(payload),
                              capture_output=True, text=True, env=env, cwd="/")

    def test_post_tool_write_smoke(self):
        if shutil.which("sh") is None:
            self.skipTest("no sh")
        self.write("notes/x.md", note_text("wrong-name"))
        p = self.run_cli("post-tool", {
            "hook_event_name": "PostToolUse", "session_id": "s1", "tool_name": "Write",
            "tool_input": {"file_path": str(self.root / "notes" / "x.md")}, "cwd": "/"})
        self.assertEqual(p.returncode, 0, p.stderr)
        data = json.loads(p.stdout)
        self.assertEqual(list(data), ["hookSpecificOutput"])
        ctx = data["hookSpecificOutput"]["additionalContext"]
        self.assertEqual(data["hookSpecificOutput"]["hookEventName"], "PostToolUse")
        self.assertIn(hooks.WRITE_REMINDER, ctx)
        self.assertIn("notes/x.md", ctx)
        self.assertIn("[name-mismatch]", ctx)

    def test_fast_paths_are_silent(self):
        if shutil.which("sh") is None:
            self.skipTest("no sh")
        for tool, ti in (("Read", {"file_path": "/etc/hosts"}), ("Bash", {"command": "git status"})):
            p = self.run_cli("post-tool", {"hook_event_name": "PostToolUse", "session_id": "s1",
                                           "tool_name": tool, "tool_input": ti, "cwd": "/"})
            self.assertEqual((p.returncode, p.stdout, p.stderr), (0, "", ""))

    def test_stop_exit_code_reaches_cli(self):
        if shutil.which("sh") is None:
            self.skipTest("no sh")
        self.write("notes/leak.md", note_text("leak") + "k: %s\n" % ("sk-ant-" + "B" * 24))
        core.trace(self.brain, "s1", "write", "notes/leak.md")
        p = self.run_cli("stop", {"hook_event_name": "Stop", "session_id": "s1", "cwd": "/"})
        self.assertEqual(p.returncode, 2)
        self.assertIn("not committed: notes/leak.md", p.stderr)


class GatedNoticeFreePathTests(Base):
    """Fix set 2.7: the gated notice fires for every write that is not a free path; every write is traced."""

    def test_gated_notice_for_non_free_brain_paths(self):
        cases = {
            "README.md": "README.md is gated",
            ".gitignore": ".gitignore is gated",
            "machines/%s/config.json" % "testhost": "config.json is gated",
            "notes/sub/deep.md": "deep.md is gated",
            "notes/UpperCase.md": "UpperCase.md is gated",
            "notes/data.txt": "data.txt is gated",
        }
        for i, (rel, expect) in enumerate(cases.items()):
            out = self.write_ev(self.write(rel, "x").as_posix(), session="s%d" % i)
            self.assertIn(expect, out.context, rel)

    def test_free_paths_get_no_gated_notice(self):
        self.write("open.md", "- 2026-11-30 x\n")
        for rel in ("notes/ok.md", "me/profile.md", "decisions/2026-11-30-x.md", "machines/testhost/mine.md", "open.md"):
            p = self.write(rel, note_text("x")) if rel != "open.md" else self.root / "open.md"
            self.assertNotIn("is gated", self.write_ev(str(p), session="f").context, rel)

    def test_rules_keep_their_own_notice(self):
        out = self.write_ev(self.write("rules/r.md", "x").as_posix())
        self.assertIn("rules/ changed", out.context)
        self.assertNotIn("is gated", out.context)

    def test_notice_once_per_session_per_top_level(self):
        a = self.write_ev(self.write("README.md", "x").as_posix(), session="once")
        b = self.write_ev(self.write("README.md", "y").as_posix(), session="once")
        c = self.write_ev(self.write(".gitignore", "y").as_posix(), session="once")
        self.assertIn("is gated", a.context)
        self.assertNotIn("is gated", b.context)
        self.assertIn("is gated", c.context)

    def test_every_brain_write_is_traced(self):
        p = self.good_note("alpha")
        for _ in range(3):
            self.write_ev(str(p), session="tr")
        rows = [r for r in core.read_trace(self.brain, "tr") if r[1] == "write"]
        self.assertEqual(len(rows), 3)
        self.assertEqual({r[2] for r in rows}, {"notes/alpha.md"})
        self.assertEqual(core.owned_files(self.brain, "tr"), {"notes/alpha.md"})
        first = self.write_ev(str(self.good_note("beta")), session="tr2").context
        again = self.write_ev(str(self.root / "notes" / "beta.md"), session="tr2").context
        self.assertIn(hooks.WRITE_REMINDER, first)
        self.assertNotIn(hooks.WRITE_REMINDER, again)


class StaleRemoteNotices(Base):
    """A stored gate notice must not outlive the gate: seen live, an approved and merged change was announced
    again by the copy the stop hook had stored before the approval."""

    GATE = ("Remote changes to gated files wait for the owner's approval: `engine/x.py`. Show them: git -C /b diff "
            "HEAD...abc ; after they approve: lack approve remote abc ; then: lack sync .")

    def pending(self):
        p = self.root / ".local" / "pending-messages"
        return p.read_text(encoding="utf-8") if p.exists() else None

    def store(self, text):
        self.brain.ensure_local()
        (self.root / ".local" / "pending-messages").write_text(text, encoding="utf-8")

    def stop(self, **kw):
        from lacklib.sync import SyncResult
        with mock.patch("lacklib.sync.sync", return_value=SyncResult(**kw)):
            return hooks.handle(self.brain, self.ev("stop"))

    def test_stop_drops_the_stored_notice_once_the_remote_was_examined(self):
        self.store("not committed: notes/a.md: x\n" + self.GATE + "\n")
        self.stop(noticed=True)
        self.assertEqual(self.pending(), "not committed: notes/a.md: x\n")

    def test_a_file_holding_only_the_stale_notice_is_removed(self):
        self.store(self.GATE + "\n")
        self.stop(noticed=True)
        self.assertIsNone(self.pending())

    def test_a_gate_that_still_waits_is_stored_again_in_its_current_form(self):
        current = self.GATE.replace("abc", "def")
        self.store(self.GATE + "\n")
        self.stop(noticed=True, notice=current, messages=[current])
        self.assertEqual(self.pending(), current + "\n")

    def test_a_run_that_did_not_examine_the_remote_keeps_the_stored_notice(self):
        self.store(self.GATE + "\n")
        self.stop(noticed=False)
        self.assertEqual(self.pending(), self.GATE + "\n")

    def test_session_start_does_not_repeat_an_approved_gate(self):
        from lacklib.sync import SyncResult
        self.store("keep me\n" + self.GATE + "\n")
        with mock.patch("lacklib.sync.sync", return_value=SyncResult(noticed=True)):
            out = hooks.handle(self.brain, self.ev("session-start", source="startup"))
        self.assertIn("keep me", out.context)
        self.assertNotIn("lack approve remote", out.context)

    def test_session_start_shows_a_waiting_gate_exactly_once(self):
        from lacklib.sync import SyncResult
        self.store(self.GATE + "\n")
        res = SyncResult(noticed=True, notice=self.GATE, messages=[self.GATE])
        with mock.patch("lacklib.sync.sync", return_value=res):
            out = hooks.handle(self.brain, self.ev("session-start", source="startup"))
        self.assertEqual(out.context.count("lack approve remote abc"), 1)

    def test_session_start_keeps_the_stored_notice_when_the_remote_was_not_examined(self):
        from lacklib.sync import SyncResult
        self.store(self.GATE + "\n")
        with mock.patch("lacklib.sync.sync", return_value=SyncResult(noticed=False)):
            out = hooks.handle(self.brain, self.ev("session-start", source="startup"))
        self.assertEqual(out.context.count("lack approve remote abc"), 1)


if __name__ == "__main__":
    unittest.main()
