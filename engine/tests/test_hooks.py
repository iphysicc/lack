import json
import contextlib
import os
import re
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


def fs(p):
    """A path with forward slashes, as a Git Bash worker types it (`C:/x/y` on Windows; unchanged on POSIX)."""
    return str(p).replace("\\", "/")


def sh(p):
    """A path as a Git Bash worker types it in a command: single-quoted, forward slashes (`'C:/x/y'`)."""
    assert "'" not in str(p), p
    return "'%s'" % fs(p)


def lf(p, text):
    """Write text with LF line ends on every platform (`write_text` writes CRLF on Windows; the engine's records and
    trace rows are LF)."""
    with open(p, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(text)


def mtime_only():
    """The engine's change time is the mtime alone (Windows: no inode change time; core._NT). A test built on real
    filesystem timestamps asserts the POSIX outcome on POSIX and, here, the documented accepted Windows limit: a write
    that preserved an old mtime and reached the brain only through a path the parse cannot resolve is not held."""
    return core._NT


def gb(p):
    """The native path a command's `/w/...` names: on Windows Git Bash maps a one-letter root to a drive (`W:\\...`),
    on POSIX it stays as typed."""
    if os.name == "nt":
        m = re.match(r"^/([A-Za-z])(/.*|)$", p)
        if m:
            p = "%s:%s" % (m.group(1).upper(), m.group(2) or "/")
    return os.path.normpath(p)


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
        p = mock.patch.object(hooks, "STATUS_RETRY_PAUSE", 0)   # the status retry's pause (tests below mock _status)
        p.start()
        self.addCleanup(p.stop)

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
        out = self.post("Bash", command="cd %s && git add -A" % sh(self.root), cwd="/")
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
        self.post("Bash", command="git -C %s add f" % sh(r), cwd="/")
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
                ev = core.Event(name="post-tool", tool="Bash", cwd=str(self.tmp), command="cd %s && git add -A" % sh(form))
                cands = hooks._bash_candidates(self.brain, ev)
                self.assertTrue(any(hooks._inside_brain(self.brain, c) for c in cands), cands)
                out = self.post("Bash", command="cd %s && git add -A" % sh(form), cwd=str(self.tmp))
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
        (self.root / "notes" / "bash-written.md").write_text("lesson\n", encoding="utf-8")   # what the cp wrote
        self.post("Bash", command="cp /x/lesson.md %s/notes/bash-written.md" % sh(self.root), cwd=str(self.tmp))
        self.assertIn("brain-bash", [k for _, k, _ in core.read_trace(self.brain, "s1")])
        self.end()
        self.assertFalse((self.root / ".local" / "debt.tsv").exists())

    def test_another_sessions_brain_write_does_not_clear_the_debt(self):
        # A concurrent edit by another session (a profile tweak) must not hide this session's missing lesson.
        for _ in range(3):
            core.trace(self.brain, "s1", "repo", "/x")
        self.good_note("profile")
        later = time.time() + 60
        os.utime(self.root / "notes" / "profile.md", (later, later))
        core.trace(self.brain, "other", "write", "notes/profile.md")
        self.end()
        self.assertTrue((self.root / ".local" / "debt.tsv").exists())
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


class WorkerNeverCommits(Base):
    """A worker session never syncs, commits or pushes the brain, and a brain file it wrote is never committed
    automatically by anyone afterwards; the summary names it until a lead session takes it over."""

    def mark(self, session="wk"):
        m = self.root / ".local" / "workers" / session
        m.parent.mkdir(parents=True, exist_ok=True)
        m.touch()
        return m

    def tracked(self):
        return subprocess.run(["git", "-C", str(self.root), "ls-files"], capture_output=True, text=True).stdout

    def age_trace(self, session, seconds):
        """Move every trace row of session back in time (whole seconds, as recorded)."""
        p = core._sessions_dir(self.brain) / (session + ".tsv")
        rows = [line.split("\t", 1) for line in p.read_text(encoding="utf-8").splitlines() if line]
        lf(p, "".join("%d\t%s\n" % (int(ts) - seconds, rest) for ts, rest in rows))

    def settle(self, rel):
        old = time.time() - core.SETTLE_SECONDS - 60
        os.utime(self.root / rel, (old, old))

    def age_registry(self, seconds=60):
        """Move every registered hold back in time (as if recorded well before the next status snapshot)."""
        for f in (self.root / ".local" / core.WORKER_HOLDS).glob("*.hold"):
            text = f.read_text(encoding="utf-8")
            ts = re.search(r"^ts=(\d+)$", text, re.M).group(1)
            lf(f, text.replace("ts=%s\n" % ts, "ts=%d\n" % (int(ts) - seconds)))

    def test_relative_shell_write_from_home_is_held(self):
        self.mark()
        hooks.handle(self.brain, self.ev("session-start", session="wk"))
        self.good_note("demo")
        home = self.root.parent
        rel = os.path.relpath(self.root / "notes" / "demo.md", home)
        self.post("Bash", command="echo x >> %s" % sh(rel), cwd=str(home), session="wk")
        self.assertIn("notes/demo.md", core.worker_writes(self.brain))

    def test_relative_path_outside_the_brain_is_not_a_brain_write(self):
        hooks.handle(self.brain, self.ev("session-start", session="lead"))
        self.post("Bash", command="echo x > web/site/a.txt", cwd=str(self.root.parent), session="lead")
        self.assertFalse(any(k == "brain-bash" for _, k, _ in core.read_trace(self.brain, "lead")))

    def test_an_ambiguous_claim_in_the_same_second_keeps_the_hold(self):
        self.mark()
        hooks.handle(self.brain, self.ev("session-start", session="wk"))
        self.good_note("delta")
        os.utime(self.root / "notes" / "delta.md", (101.8, 101.8))
        with mock.patch.object(core, "claims_by_others", return_value={"notes/delta.md": 101}), \
                mock.patch.object(core, "read_trace", return_value=[(100, "start", "")]):
            hooks._hold_worker_shell_writes(self.brain, "wk")
        self.assertIn("notes/delta.md", core.worker_writes(self.brain))

    def test_a_claim_clearly_after_the_change_releases_it(self):
        self.mark()
        self.good_note("delta")
        os.utime(self.root / "notes" / "delta.md", (101.8, 101.8))
        with mock.patch.object(core, "claims_by_others", return_value={"notes/delta.md": 104}), \
                mock.patch.object(core, "read_trace", return_value=[(100, "start", "")]), \
                mock.patch.object(core, "change_time", return_value=101.8):   # utime moved ctime to now
            hooks._hold_worker_shell_writes(self.brain, "wk")
        self.assertNotIn("notes/delta.md", core.worker_writes(self.brain))

    def test_a_stale_clean_snapshot_does_not_drop_a_newer_hold(self):
        from lacklib import sync as sync_mod
        self.good_note("eps")
        holds = core.worker_holds(self.brain)                        # read before the snapshot
        core.record_worker_write(self.brain, "wk", "notes/eps.md")   # registered after the snapshot was taken
        held = sync_mod._held_worker_writes(self.brain, [], holds, [])   # the snapshot saw nothing dirty
        self.assertEqual(held, set())
        self.assertIn("notes/eps.md", core.worker_writes(self.brain))
        sync_mod._held_worker_writes(self.brain, [], core.worker_holds(self.brain), [])
        self.assertNotIn("notes/eps.md", core.worker_writes(self.brain))

    def test_a_hold_registered_during_the_commit_stage_is_respected(self):
        from lacklib import sync as sync_mod
        self.good_note("zeta")
        self.settle("notes/zeta.md")
        real = sync_mod._held_worker_writes

        def late(brain, entries, holds, tks):            # a worker registers the file right after the snapshot
            out = real(brain, entries, holds, tks)
            core.record_worker_write(brain, "wk", "notes/zeta.md")
            return out
        with mock.patch.object(sync_mod, "_held_worker_writes", side_effect=late):
            sync.sync(self.brain, session="")
        self.assertNotIn("notes/zeta.md", self.tracked())

    def test_release_without_the_registry_lock_keeps_entries(self):
        core.record_worker_write(self.brain, "wk", "notes/eta.md")
        with self.brain.lock("worker-writes") as got:
            self.assertTrue(got)
            with mock.patch.object(core, "WORKER_LOCK_WAIT", 0.2):
                self.assertFalse(core.release_worker_writes(self.brain, ["notes/eta.md"]))
        self.assertIn("notes/eta.md", core.worker_writes(self.brain))

    def test_a_preserved_old_mtime_is_still_held(self):
        self.mark()
        hooks.handle(self.brain, self.ev("session-start", session="wk"))
        self.good_note("kappa")
        self.settle("notes/kappa.md")                        # cp -p keeps the source's old time
        self.post("Bash", command="cp -p /x/k.md %s/notes/kappa.md" % sh(self.root), cwd=str(self.tmp), session="wk")
        self.assertIn("notes/kappa.md", core.worker_writes(self.brain))

    def test_touch_with_an_old_date_is_held(self):
        self.mark()
        hooks.handle(self.brain, self.ev("session-start", session="wk"))
        self.good_note("kappa")
        self.settle("notes/kappa.md")
        self.post("Bash", command="touch -d '2 days ago' kappa.md", cwd=str(self.root / "notes"), session="wk")
        self.assertIn("notes/kappa.md", core.worker_writes(self.brain))

    def test_a_bare_destination_inside_the_brain_with_an_absolute_source(self):
        self.mark()
        hooks.handle(self.brain, self.ev("session-start", session="wk"))
        hooks.handle(self.brain, self.ev("session-start", session="lead"))
        self.good_note("lam")
        self.settle("notes/lam.md")
        self.post("Bash", command="cp -p /x/l.md lam.md", cwd=str(self.root / "notes"), session="wk")
        self.assertIn("notes/lam.md", core.worker_writes(self.brain))
        self.age_trace("wk", 5)                            # the worker's rows came well before the lead's write
        self.post("Bash", command="cp -p /x/l.md lam.md", cwd=str(self.root / "notes"), session="lead")
        rows = [(k, v) for _, k, v in core.read_trace(self.brain, "lead")]
        if mtime_only():       # Windows: cp -p left the old mtime, so no change evidence attributes it (it stays held)
            self.assertNotIn(("brain-bash", "notes/lam.md"), rows)
        else:                  # POSIX: the inode change time is fresh
            self.assertIn(("brain-bash", "notes/lam.md"), rows)

    def test_a_repeated_worker_write_refreshes_the_hold(self):
        core.record_worker_write(self.brain, "wk", "notes/mu.md")
        self.age_registry(600)
        old = core.worker_writes(self.brain)["notes/mu.md"][1]
        core.record_worker_write(self.brain, "wk", "notes/mu.md")
        self.assertGreaterEqual(core.worker_writes(self.brain)["notes/mu.md"][1], old + 590)
        records = [f for f in (self.root / ".local" / core.WORKER_HOLDS).glob("*.hold")
                   if "\npath=notes/mu.md\n" in f.read_text(encoding="utf-8")]
        self.assertEqual(len(records), 2)                    # a writer never deletes a record, its own kind included
        self.assertTrue(core.release_worker_writes(self.brain, ["notes/mu.md"]))
        self.assertNotIn("notes/mu.md", core.worker_writes(self.brain))

    def test_a_write_without_the_registry_lock_still_refreshes(self):
        core.record_worker_write(self.brain, "wk", "notes/nu.md")
        self.age_registry(600)
        old = core.worker_writes(self.brain)["notes/nu.md"][1]
        with self.brain.lock("worker-writes") as got:
            self.assertTrue(got)
            with mock.patch.object(core, "WORKER_LOCK_WAIT", 0.2):
                core.record_worker_write(self.brain, "wk", "notes/nu.md")
        self.assertGreaterEqual(core.worker_writes(self.brain)["notes/nu.md"][1], old + 590)
        first = {h.id for h in core.worker_holds(self.brain) if h.ts <= old}
        with mock.patch.object(core, "WORKER_LOCK_WAIT", 0.2):    # releasing the older record keeps the newer one
            self.assertTrue(core.release_worker_writes(self.brain, ["notes/nu.md"], ids=first))
        self.assertIn("notes/nu.md", core.worker_writes(self.brain))
        self.assertGreaterEqual(core.worker_writes(self.brain)["notes/nu.md"][1], old + 590)

    def test_a_record_written_during_a_release_is_never_lost(self):
        core.record_worker_write(self.brain, "wk", "notes/omi.md")
        core.record_worker_write(self.brain, "wk", "notes/pi.md")
        real = core._hold_files

        def interleaved(brain):                          # a worker records while the release is between read and delete
            out = real(brain)
            core.record_worker_write(brain, "wk2", "notes/omi.md")
            core.record_worker_write(brain, "wk2", "notes/rho.md")
            return out
        with mock.patch.object(core, "_hold_files", side_effect=interleaved):
            self.assertTrue(core.release_worker_writes(self.brain, ["notes/omi.md", "notes/pi.md", "notes/rho.md"]))
        held = core.worker_writes(self.brain)
        self.assertIn("notes/omi.md", held)              # recorded after the release read the registry
        self.assertEqual(held["notes/omi.md"][0], "wk2")
        self.assertIn("notes/rho.md", held)
        self.assertNotIn("notes/pi.md", held)            # read and settled by the release

    def test_records_need_no_lock_and_a_release_without_it_keeps_them(self):
        with self.brain.lock("worker-writes") as got:    # another process holds the registry lock throughout
            self.assertTrue(got)
            core.record_worker_write(self.brain, "wk", "notes/sig.md")
            with mock.patch.object(core, "WORKER_LOCK_WAIT", 0.2):
                self.assertFalse(core.release_worker_writes(self.brain, ["notes/sig.md"]))
        self.assertIn("notes/sig.md", core.worker_writes(self.brain))
        self.assertTrue(core.release_worker_writes(self.brain, ["notes/sig.md"]))
        self.assertNotIn("notes/sig.md", core.worker_writes(self.brain))

    def test_a_legacy_registry_is_honored_and_released_under_the_lock(self):
        reg = self.root / ".local" / core.WORKER_WRITES
        reg.parent.mkdir(parents=True, exist_ok=True)
        reg.write_text("%d\twk\tnotes/tau.md\n%d\twk\tnotes/ups.md\n" % (time.time(), time.time()), encoding="utf-8")
        self.assertIn("notes/tau.md", core.worker_writes(self.brain))
        self.assertTrue(core.release_worker_writes(self.brain, ["notes/tau.md"]))
        self.assertNotIn("notes/tau.md", core.worker_writes(self.brain))
        self.assertIn("notes/ups.md", core.worker_writes(self.brain))

    def test_two_writers_and_two_releases_interleaved_keep_both_holds(self):
        # A creates, B creates, B's release (of what it read before A and B) runs, A's release runs: neither writer
        # deletes a record, and each release removes only records it read itself, so both holds survive.
        before = {h.id for h in core.worker_holds(self.brain)}
        with mock.patch.object(core.time, "time", return_value=1700000000.0):    # both in the same second
            core.record_worker_write(self.brain, "wkA", "notes/same.md")
            core.record_worker_write(self.brain, "wkB", "notes/same.md")
        self.assertTrue(core.release_worker_writes(self.brain, ["notes/same.md"], ids=before))
        self.assertTrue(core.release_worker_writes(self.brain, ["notes/same.md"], ids=before))
        recs = [h for h in core.worker_holds(self.brain) if h.path == "notes/same.md"]
        self.assertEqual(sorted(h.session for h in recs), ["wkA", "wkB"])

    def test_an_unreadable_hold_record_stops_every_commit(self):
        from lacklib import sync as sync_mod, summary
        self.good_note("phi")
        self.settle("notes/phi.md")
        d = self.root / ".local" / core.WORKER_HOLDS
        d.mkdir(parents=True, exist_ok=True)
        (d / "0000-crashed.hold").write_text("", encoding="utf-8")       # a writer died before writing its line
        self.assertEqual(core.unknown_holds(core.worker_holds(self.brain)), ["0000-crashed.hold"])
        res = sync.sync(self.brain, session="")
        self.assertNotIn("notes/phi.md", self.tracked())
        self.assertTrue(any("cannot be trusted" in m for m in res.messages))
        self.assertEqual(sync_mod._held_now(self.brain, ["notes/phi.md"]), [])
        self.assertTrue(core.release_worker_writes(self.brain, ["notes/phi.md"]))
        self.assertTrue((d / "0000-crashed.hold").exists())               # never released automatically
        self.assertTrue(any("cannot be trusted" in line for line in summary._w_worker_writes(self.brain)))
        (d / "0000-crashed.hold").unlink()
        sync.sync(self.brain, session="")
        self.assertIn("notes/phi.md", self.tracked())

    def test_a_held_directory_covers_everything_beneath_it(self):
        from lacklib import sync as sync_mod
        self.good_note("chi")
        self.settle("notes/chi.md")
        core.record_worker_write(self.brain, "wk", "notes")             # what a failed status leaves: the directory
        sync.sync(self.brain, session="")
        self.assertNotIn("notes/chi.md", self.tracked())
        self.assertIn("notes", core.worker_writes(self.brain))          # still dirty beneath it: kept
        self.assertEqual(sync_mod._held_now(self.brain, ["notes/chi.md", "open.md"]), ["open.md"])

    def test_a_wrapped_copy_registers_its_destination(self):
        self.mark()
        hooks.handle(self.brain, self.ev("session-start", session="wk"))
        self.good_note("psi")
        dest = "%s/notes/psi.md" % sh(self.root)
        for cmd in ("env cp -p /x/p.md %s" % dest, "env -i A=1 cp /x/p.md %s" % dest,
                    "sudo -u root cp /x/p.md %s" % dest, "timeout 5 cp /x/p.md %s" % dest,
                    "nice -n 5 cp /x/p.md %s" % dest, "stdbuf -o0 tee %s" % dest, "nohup cp /x/p.md %s" % dest,
                    "command cp /x/p.md %s" % dest, "ls /x | xargs -I{} cp {} %s" % dest):
            with self.subTest(cmd=cmd):
                core.release_worker_writes(self.brain, ["notes/psi.md"])
                self.settle("notes/psi.md")
                with mock.patch.object(core, "read_trace", return_value=[(time.time(), "start", "")]):
                    self.post("Bash", command=cmd, cwd=str(self.tmp), session="wk")
                self.assertIn("notes/psi.md", core.worker_writes(self.brain))

    def test_a_failed_status_holds_a_directory_destination_recursively(self):
        from lacklib import sync as sync_mod
        self.mark()
        hooks.handle(self.brain, self.ev("session-start", session="wk"))
        self.good_note("omg")
        self.settle("notes/omg.md")
        with mock.patch.object(sync_mod, "_status", return_value=None):
            self.post("Bash", command="cp -p /x/omg.md %s/notes/" % sh(self.root), cwd=str(self.tmp), session="wk")
        self.assertIn("notes", core.worker_writes(self.brain))
        sync.sync(self.brain, session="")
        self.assertNotIn("notes/omg.md", self.tracked())

    def test_every_file_writer_registers_a_worker_destination(self):
        self.mark()
        hooks.handle(self.brain, self.ev("session-start", session="wk"))
        self.good_note("kappa")
        dest = "%s/notes/kappa.md" % sh(self.root)
        commands = ["rsync -t /x/k.md %s" % dest, "/bin/cp -p /x/k.md %s" % dest, "cp -p /x/k.md %s" % dest,
                    "truncate -s 0 %s" % dest, "dd if=/x/k.md of=%s" % dest, "install -m 644 /x/k.md %s" % dest,
                    "ln -sf /x/k.md %s" % dest, "echo x | tee %s" % dest, "sed -i 's/a/b/' %s" % dest,
                    "perl -i -pe 's/a/b/' %s" % dest, "echo x > %s" % dest, "mv /x/k.md %s" % dest]
        for cmd in commands:
            with self.subTest(cmd=cmd):
                core.release_worker_writes(self.brain, ["notes/kappa.md"])
                self.settle("notes/kappa.md")             # an old time: only the parsed destination can hold it
                with mock.patch.object(core, "read_trace", return_value=[(time.time(), "start", "")]):
                    self.post("Bash", command=cmd, cwd=str(self.tmp), session="wk")
                self.assertIn("notes/kappa.md", core.worker_writes(self.brain))

    def test_a_failed_status_keeps_the_parsed_destinations(self):
        from lacklib import sync as sync_mod
        self.mark()
        hooks.handle(self.brain, self.ev("session-start", session="wk"))
        self.good_note("lam2")
        with mock.patch.object(sync_mod, "_status", return_value=None):
            self.post("Bash", command="truncate -s 0 %s/notes/lam2.md" % sh(self.root), cwd=str(self.tmp), session="wk")
        self.assertIn("notes/lam2.md", core.worker_writes(self.brain))

    def test_an_unparsed_command_in_the_brain_holds_conservatively(self):
        self.mark()
        hooks.handle(self.brain, self.ev("session-start", session="wk"))
        self.good_note("mu2")                               # changed after the worker started
        self.post("Bash", command='mytool --out "$TARGET"', cwd=str(self.root / "notes"), session="wk")
        self.assertIn("notes/mu2.md", core.worker_writes(self.brain))

    def test_a_copy_source_is_never_a_memory_write(self):
        hooks.handle(self.brain, self.ev("session-start", session="lead"))
        self.good_note("demo2")                             # fresh, as if another session just changed it
        for cmd in ('cp %s/notes/demo2.md "$out"' % sh(self.root), 'rsync -a %s/notes/demo2.md "$out"' % sh(self.root),
                    'install -m 644 %s/notes/demo2.md "$out"' % sh(self.root)):
            with self.subTest(cmd=cmd):
                self.post("Bash", command=cmd, cwd=str(self.root.parent), session="lead")
                self.assertFalse(any(k == "brain-bash" for _, k, _ in core.read_trace(self.brain, "lead")))

    def test_copying_a_freshly_changed_note_out_is_not_a_memory_write(self):
        hooks.handle(self.brain, self.ev("session-start", session="lead"))
        self.good_note("xi")                                  # another session changed it a moment ago
        out = self.root.parent / "copy-out"
        out.mkdir(exist_ok=True)
        self.post("Bash", command="cp %s/notes/xi.md %s/" % (sh(self.root), sh(out)), cwd=str(self.root.parent),
                  session="lead")
        self.assertFalse(any(k == "brain-bash" for _, k, _ in core.read_trace(self.brain, "lead")))

    def test_home_expands_only_as_a_whole_name(self):
        ev = self.ev("post-tool", session="lead")
        ev.command, ev.cwd = "touch $HOME_REPO/x.md ${HOME}/y.md", str(self.tmp)
        cands = hooks._bash_candidates(self.brain, ev)
        self.assertFalse(any("_REPO" in c for c in cands))
        self.assertEqual(hooks._HOME_VAR_RE.sub("H", "$HOME_REPO $HOME/a ${HOME}/b $HOMEx"), "$HOME_REPO H/a H/b $HOMEx")

    def test_destinations_from_the_parsed_command(self):
        ev = self.ev("post-tool", session="lead")
        cases = [
            ("cp -p /x/a.md b.md", "/w/notes", ["/w/notes/b.md"], True),
            ("cp /w/notes/a.md /tmp/", "/w", ["/tmp"], True),
            ("echo hi > notes/x.md 2>/dev/null", "/w", ["/w/notes/x.md", "/dev/null"], True),
            ("cd /w && sed -i 's/a/b/' notes/x.md", "/", ["/w/notes/x.md"], True),
            ("rsync -t a b/", "/w", ["/w/b"], True),
            ("mv -t /x a b", "/w", ["/w/a", "/w/b", "/x"], True),
            ("perl -pi -e 's/x/y/' f", "/w", ["/w/f"], True),
            ("git -C /w checkout -- notes/a.md", "/", ["/w/notes/a.md"], True),
            ("python3 x.py", "/w", [], False),
            ("echo $X > notes/$N.md", "/w", [], False),
        ]
        for cmd, cwd, dests, complete in cases:
            ev.command, ev.cwd = cmd, cwd
            got = hooks._bash_destinations(ev)
            self.assertEqual((sorted(map(os.path.normpath, got[0])), got[1]),
                             (sorted(map(gb, dests)), complete), cmd)

    def test_worker_marker_and_copy_out_are_not_memory_writes(self):
        hooks.handle(self.brain, self.ev("session-start", session="lead"))
        self.good_note("theta")
        self.settle("notes/theta.md")
        out = self.root.parent / "copy-out"
        out.mkdir(exist_ok=True)
        self.post("Bash", command="mkdir -p %s/.local/workers && touch %s/.local/workers/wk-1"
                  % (sh(self.root), sh(self.root)), cwd=str(self.root.parent), session="lead")
        self.post("Bash", command="cp %s/notes/theta.md %s/" % (sh(self.root), sh(out)), cwd=str(self.root.parent),
                  session="lead")
        self.assertFalse(any(k == "brain-bash" for _, k, _ in core.read_trace(self.brain, "lead")))
        (out / "theta.md").write_text((self.root / "notes" / "theta.md").read_text(encoding="utf-8"), encoding="utf-8")
        (self.root / "notes" / "iota.md").write_text((out / "theta.md").read_text(encoding="utf-8"), encoding="utf-8")
        self.post("Bash", command="cp %s/theta.md %s/notes/iota.md" % (sh(out), sh(self.root)), cwd=str(self.root.parent),
                  session="lead")
        self.assertTrue(any(k == "brain-bash" for _, k, _ in core.read_trace(self.brain, "lead")))

    def test_worker_session_start_and_stop_do_not_sync(self):
        self.mark()
        with mock.patch("lacklib.sync.sync", side_effect=AssertionError("worker synced")):
            start = hooks.handle(self.brain, self.ev("session-start", session="wk"))
            stop = hooks.handle(self.brain, self.ev("stop", session="wk"))
        self.assertNotIn("failed", start.context)
        self.assertEqual(stop, hooks.HookOutput())

    def test_env_worker_does_not_sync_either(self):
        with mock.patch.dict(os.environ, {"LACK_WORKER": "1"}), \
                mock.patch("lacklib.sync.sync", side_effect=AssertionError("worker synced")):
            hooks.handle(self.brain, self.ev("stop", session="wk"))

    def test_a_lead_session_syncs_as_before(self):
        from lacklib.sync import SyncResult
        with mock.patch("lacklib.sync.sync", return_value=SyncResult()) as m:
            hooks.handle(self.brain, self.ev("stop", session="lead"))
        self.assertTrue(m.called)

    def test_worker_write_is_held_from_every_commit(self):
        marker = self.mark()
        self.good_note("alpha")
        self.write_ev("notes/alpha.md", session="wk")
        self.assertIn("notes/alpha.md", core.worker_writes(self.brain))
        hooks.handle(self.brain, self.ev("stop", session="wk"))
        self.assertNotIn("notes/alpha.md", self.tracked())
        # The worker ends; its trace is gone and the file has settled: still nobody commits it.
        hooks.handle(self.brain, self.ev("session-end", session="wk"))
        self.assertFalse(marker.exists())
        self.settle("notes/alpha.md")
        hooks.handle(self.brain, self.ev("stop", session="lead"))
        sync.sync(self.brain, session="")
        self.assertNotIn("notes/alpha.md", self.tracked())
        self.assertIn("notes/alpha.md (worker wk)", hooks.handle(
            self.brain, self.ev("session-start", session="lead2")).context)

    def test_a_lead_write_takes_the_file_over(self):
        self.mark()
        self.good_note("alpha")
        self.write_ev("notes/alpha.md", session="wk")
        hooks.handle(self.brain, self.ev("session-end", session="wk"))
        self.write_ev("notes/alpha.md", session="lead")
        self.assertEqual(core.worker_writes(self.brain), {})
        hooks.handle(self.brain, self.ev("stop", session="lead"))
        self.assertIn("notes/alpha.md", self.tracked())

    def test_other_files_still_commit_and_resolved_entries_are_forgotten(self):
        self.mark()
        self.good_note("alpha")
        self.good_note("beta")
        self.write_ev("notes/alpha.md", session="wk")
        self.write_ev("notes/beta.md", session="lead")
        hooks.handle(self.brain, self.ev("stop", session="lead"))
        self.assertIn("notes/beta.md", self.tracked())
        self.assertNotIn("notes/alpha.md", self.tracked())
        git(self.root, "add", "notes/alpha.md")              # the lead commits it by hand
        git(self.root, "commit", "-q", "-m", "reviewed")
        self.age_registry()
        sync.sync(self.brain, session="lead")
        self.assertEqual(core.worker_writes(self.brain), {})

    def test_worker_shell_write_into_the_brain_is_held(self):
        self.mark()
        hooks.handle(self.brain, self.ev("session-start", session="wk"))
        self.good_note("gamma")
        self.post("Bash", command="cp /x/g.md %s/notes/gamma.md" % sh(self.root), cwd=str(self.tmp), session="wk")
        self.assertIn("notes/gamma.md", core.worker_writes(self.brain))
        self.settle("notes/gamma.md")
        os.utime(self.root / "notes" / "gamma.md")             # written now, after the worker started
        hooks.handle(self.brain, self.ev("session-end", session="wk"))
        self.settle("notes/gamma.md")
        sync.sync(self.brain, session="")
        self.assertNotIn("notes/gamma.md", self.tracked())

    def test_worker_shell_write_leaves_another_sessions_newer_write_alone(self):
        self.mark()
        hooks.handle(self.brain, self.ev("session-start", session="wk"))
        self.good_note("delta")
        core.trace(self.brain, "lead", "write", "notes/delta.md")
        later = time.time() + 5
        with open(self.root / ".local" / "sessions" / "lead.tsv", "w", encoding="utf-8") as f:
            f.write("%d\twrite\tnotes/delta.md\n" % later)
        self.post("Bash", command="touch %s/notes/other.md" % sh(self.root), cwd=str(self.tmp), session="wk")
        self.assertNotIn("notes/delta.md", core.worker_writes(self.brain))

    # -- round 5: records are atomic and well formed; anything untrusted holds every path; none means no holds -----
    def write_raw(self, name, text, sub=core.WORKER_HOLDS):
        d = self.root / ".local" / sub
        d.mkdir(parents=True, exist_ok=True)
        lf(d / name, text)
        return d / name

    def assert_global_hold(self, rel):
        from lacklib import sync as sync_mod
        self.assertEqual(sync_mod._held_now(self.brain, [rel]), [])
        res = sync.sync(self.brain, session="")
        self.assertNotIn(rel, self.tracked())
        self.assertTrue(any("cannot be trusted" in m for m in res.messages), res.messages)

    def test_an_absent_registry_holds_nothing(self):
        from lacklib import sync as sync_mod
        shutil.rmtree(self.root / ".local" / core.WORKER_HOLDS, ignore_errors=True)
        shutil.rmtree(self.root / ".local" / core.WORKER_TAKEOVERS, ignore_errors=True)
        self.assertEqual((core.worker_holds(self.brain), core.takeovers(self.brain)), ([], []))
        self.assertEqual(sync_mod._held_now(self.brain, ["notes/a.md"]), ["notes/a.md"])

    def test_an_unlistable_registry_directory_holds_everything(self):
        self.good_note("rfa")
        self.settle("notes/rfa.md")
        d = self.root / ".local" / core.WORKER_HOLDS
        d.mkdir(parents=True, exist_ok=True)
        real = os.listdir

        def denied(p="."):
            if Path(p) == d:
                raise PermissionError(13, "denied", str(p))
            return real(p)
        with mock.patch.object(core.os, "listdir", side_effect=denied):
            self.assertEqual(core.unknown_holds(core.worker_holds(self.brain)), ["<unreadable directory %s>" % d.name])
            self.assertFalse(core.take_over(self.brain, "lead", "notes/rfa.md"))
            self.assert_global_hold("notes/rfa.md")

    def test_a_partial_hold_record_holds_everything(self):
        self.good_note("rfb")
        self.settle("notes/rfb.md")
        f = self.write_raw("0001-a.hold", "lack-hold 1\nts=%d\nsession=wk\npath=notes/other.md\n" % time.time())
        self.assertEqual(core.unknown_holds(core.worker_holds(self.brain)), [f.name])
        self.assert_global_hold("notes/rfb.md")
        lf(f, f.read_text(encoding="utf-8") + "end\n")                             # complete now: an ordinary hold
        self.assertEqual(core.unknown_holds(core.worker_holds(self.brain)), [])
        self.assertIn("notes/other.md", core.worker_writes(self.brain))

    def test_a_huge_timestamp_is_untrusted_without_an_exception(self):
        self.good_note("rfc")
        self.settle("notes/rfc.md")
        self.write_raw("0002-a.hold", "lack-hold 1\nts=%s\nsession=wk\npath=notes/x.md\nend\n" % ("9" * 5000))
        self.write_raw("0003-a.hold", "9" * 5000 + "\twk\tnotes/x.md\n")             # the legacy form too
        self.assertEqual(len(core.unknown_holds(core.worker_holds(self.brain))), 2)
        self.assert_global_hold("notes/rfc.md")

    def test_a_leftover_temporary_record_holds_everything(self):
        self.good_note("rfd")
        self.settle("notes/rfd.md")
        f = self.write_raw(".tmp-0004-a.hold", "lack-hold 1\n")                     # a writer died before its rename
        self.assertEqual(core.unknown_holds(core.worker_holds(self.brain)), [f.name])
        self.assert_global_hold("notes/rfd.md")

    def test_a_legacy_registry_with_a_bad_line_holds_everything_and_is_never_rewritten(self):
        self.good_note("rfe")
        self.settle("notes/rfe.md")
        reg = self.root / ".local" / core.WORKER_WRITES
        reg.parent.mkdir(parents=True, exist_ok=True)
        body = "%d\twk\tnotes/tau.md\ngarbage\n" % time.time()
        reg.write_text(body, encoding="utf-8")
        self.assertEqual(core.unknown_holds(core.worker_holds(self.brain)), ["legacy:" + core.WORKER_WRITES])
        self.assertTrue(core.release_worker_writes(self.brain, ["notes/tau.md"]))
        self.assertEqual(reg.read_text(encoding="utf-8"), body)
        self.assert_global_hold("notes/rfe.md")

    def test_an_untrusted_takeover_record_holds_everything(self):
        self.good_note("rff")
        self.settle("notes/rff.md")
        self.write_raw("0005-a.takeover", "lack-hold 1\nts=1\nsession=l\npath=notes/a.md\nsha256=nothex\nreleased=\n"
                       "end\n", sub=core.WORKER_TAKEOVERS)
        core.record_worker_write(self.brain, "wk", "notes/rff.md")
        self.assertFalse(core.take_over(self.brain, "lead", "notes/rff.md"))
        self.assert_global_hold("notes/rff.md")

    def test_a_record_is_written_complete_under_a_unique_name(self):
        core.record_worker_write(self.brain, "wk", "notes/rfg.md")
        files = list((self.root / ".local" / core.WORKER_HOLDS).iterdir())
        self.assertEqual(len(files), 1)
        self.assertRegex(files[0].name, r"^\d{19}-[0-9a-f]{32}\.hold$")
        self.assertEqual(files[0].read_text(encoding="utf-8").splitlines()[0], "lack-hold 1")
        self.assertTrue(files[0].read_text(encoding="utf-8").endswith("\nend\n"))

    # -- round 5: a takeover records the hold ids it saw and the content hash; sync verifies what it committed -----
    def test_a_takeover_releases_only_the_holds_it_saw(self):
        self.good_note("rfh")
        core.record_worker_write(self.brain, "wk", "notes/rfh.md")
        real = core._release_ids

        def late(brain, ids, rels):                      # a worker records again between the snapshot and the release
            core.record_worker_write(brain, "wk2", "notes/rfh.md")
            return real(brain, ids, rels)
        with mock.patch.object(core, "_release_ids", side_effect=late):
            self.assertTrue(core.take_over(self.brain, "lead", "notes/rfh.md"))
        self.assertEqual(core.worker_writes(self.brain)["notes/rfh.md"][0], "wk2")
        tk = core.takeovers(self.brain)
        self.assertEqual([(t.path, t.sha256) for t in tk],
                         [("notes/rfh.md", core.file_sha256(self.brain, "notes/rfh.md"))])

    def test_a_worker_write_after_a_takeover_keeps_the_file_held(self):
        from lacklib import summary
        self.mark()
        self.good_note("rfi")
        self.write_ev("notes/rfi.md", session="wk")
        self.write_ev("notes/rfi.md", session="lead")         # the takeover: hold released, content hash recorded
        self.assertEqual(core.worker_writes(self.brain), {})
        self.assertEqual([t.path for t in core.takeovers(self.brain)], ["notes/rfi.md"])
        with open(self.root / "notes" / "rfi.md", "a", encoding="utf-8") as f:
            f.write("late worker line\n")                     # a write no hook saw
        self.settle("notes/rfi.md")
        res = sync.sync(self.brain, session="")
        self.assertNotIn("notes/rfi.md", self.tracked())
        self.assertTrue(any("took it over" in m for m in res.messages), res.messages)
        self.assertTrue(any("notes/rfi.md" in line for line in summary._w_worker_writes(self.brain)))
        self.write_ev("notes/rfi.md", session="lead")         # a new file-tool write takes the new content over
        hooks.handle(self.brain, self.ev("stop", session="lead"))
        self.assertIn("notes/rfi.md", self.tracked())
        self.assertEqual(core.takeovers(self.brain), [])       # settled once committed with the recorded content

    def test_a_write_between_the_scan_and_the_commit_is_an_accepted_limit(self):
        """Round 7 lead decision: no post-commit verification. A write landing between the pre-commit checks and
        `git commit` reaches the commit as it is, and sync rewrites no ref (the documented accepted limit)."""
        from lacklib import sync as sync_mod
        git(self.root, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "base")
        self.good_note("rfj")
        self.settle("notes/rfj.md")
        real, done = sync_mod._read_text, []

        def scan_then_write(brain, rel):
            text = real(brain, rel)
            if rel == "notes/rfj.md" and not done:
                done.append(rel)
                with open(brain.abs(rel), "a", encoding="utf-8") as f:
                    f.write("written after the scan\n")
            return text
        with mock.patch.object(sync_mod, "_read_text", side_effect=scan_then_write):
            res = sync.sync(self.brain, session="")
        self.assertEqual(done, ["notes/rfj.md"])
        self.assertEqual(res.committed, ["notes/rfj.md"])
        shown = subprocess.run(["git", "-C", str(self.root), "show", "HEAD:notes/rfj.md"], capture_output=True,
                               text=True).stdout
        self.assertIn("written after the scan", shown)

    # -- round 5: destinations behind env -S, find -exec and xargs; incomplete parses hold named brain paths -------
    def test_round5_destinations_are_parsed(self):
        ev = self.ev("post-tool", session="wk")
        ev.cwd = "/w"
        for cmd, want in (("env -S 'cp -p a /w/n/x.md'", "/w/n/x.md"),
                          ("find . -name a -exec cp -p {} /w/n/y.md \\;", "/w/n/y.md"),
                          ("ls | xargs cp -pt /w/n", "/w/n"), ("ls | xargs cp -t/w/n", "/w/n"),
                          ("ls | xargs mv -t /w/n", "/w/n"), ("ls | xargs mv --target-directory=/w/n", "/w/n"),
                          ("ls | xargs -I{} cp {} /w/n/z.md", "/w/n/z.md"),
                          ("mytool --out /w/n/q.md", "/w/n/q.md")):
            ev.command = cmd
            dests, _complete, _sources, possible = hooks._bash_parse_all(ev)
            self.assertIn(gb(want), [os.path.normpath(p) for p in dests + possible], cmd)

    def test_round5_destinations_are_held_whatever_their_time(self):
        from lacklib import sync as sync_mod
        self.mark()
        hooks.handle(self.brain, self.ev("session-start", session="wk"))
        self.good_note("rfk")
        dest, notes = "%s/notes/rfk.md" % sh(self.root), "%s/notes" % sh(self.root)
        for cmd in ("env -S \"cp -p /x/k.md %s\"" % dest, "find /x -name k.md -exec cp -p {} %s \\;" % dest,
                    "ls /x/k.md | xargs cp -pt %s" % notes, "ls /x/k.md | xargs mv -t %s" % notes,
                    "ls /x/k.md | xargs -I{} cp -p {} %s" % dest, "mytool --out %s" % dest):
            with self.subTest(cmd=cmd):
                core.release_worker_writes(self.brain, list(core.worker_writes(self.brain)))
                self.settle("notes/rfk.md")             # an old time: only the parsed destination can hold it
                with mock.patch.object(core, "read_trace", return_value=[(time.time(), "start", "")]):
                    self.post("Bash", command=cmd, cwd=str(self.tmp), session="wk")
                self.assertEqual(sync_mod._held_now(self.brain, ["notes/rfk.md"]), [])

    # -- round 6: record validation, directory takeover, destinations across subshells and variables ---------------
    def test_round6_malformed_records_are_global_holds(self):
        self.good_note("rga")
        self.settle("notes/rga.md")
        for i, (ts, path) in enumerate((("²", "notes/rga.md"), ("1", "./notes/rga.md"), ("1", "notes/../x.md"),
                                        ("1", "notes\\rga.md"), ("1", "notes//rga.md"), ("1", "/notes/rga.md"),
                                        ("1", "notes/rga.md/"), ("1", ""), ("1" * 21, "notes/rga.md"))):
            with self.subTest(ts=ts, path=path):
                shutil.rmtree(self.root / ".local" / core.WORKER_HOLDS, ignore_errors=True)
                f = self.write_raw("%04d-r6.hold" % i, "lack-hold 1\nts=%s\nsession=wk\npath=%s\nend\n" % (ts, path))
                self.assertEqual(core.unknown_holds(core.worker_holds(self.brain)), [f.name])
                self.assert_global_hold("notes/rga.md")

    def test_round6_a_recorded_path_is_canonical(self):
        core.record_worker_write(self.brain, "wk", "./notes//rgb.md")
        self.assertEqual(list(core.worker_writes(self.brain)), ["notes/rgb.md"])

    def test_round6_a_takeover_beneath_a_held_directory_resolves_it_per_file(self):
        from lacklib import summary
        from lacklib import sync as sync_mod
        for n in ("rgc", "rgd", "rge"):
            self.good_note(n)
            self.settle("notes/%s.md" % n)
        core.record_worker_write(self.brain, "wk", "notes")       # e.g. a worker's `cp -r x notes`
        self.assertTrue(core.take_over(self.brain, "lead", "notes/rgc.md"))
        self.assertEqual(sorted(core.worker_writes(self.brain)), ["notes/rgd.md", "notes/rge.md"])
        self.assertEqual({s for s, _ts in core.worker_writes(self.brain).values()}, {"wk"})
        self.assertEqual([(t.path, t.sha256) for t in core.takeovers(self.brain)],
                         [("notes/rgc.md", core.file_sha256(self.brain, "notes/rgc.md"))])
        self.assertEqual(sync_mod._held_now(self.brain, ["notes/rgc.md", "notes/rgd.md", "notes/rge.md"]),
                         ["notes/rgc.md"])
        text = " ".join(summary._w_worker_writes(self.brain))
        self.assertIn("takes over only that file", text)
        self.assertIn("releases the directory record", text)

    def test_round6_a_directory_stays_held_when_git_cannot_list_it(self):
        self.good_note("rgf")
        core.record_worker_write(self.brain, "wk", "notes")
        with mock.patch.object(core.Brain, "git", return_value=(128, "", "boom")):
            self.assertFalse(core.take_over(self.brain, "lead", "notes/rgf.md"))
        self.assertEqual(list(core.worker_writes(self.brain)), ["notes"])
        self.assertEqual(core.takeovers(self.brain), [])

    def test_round6_destinations_cross_subshells_and_literal_variables(self):
        ev = self.ev("post-tool", session="wk")
        ev.cwd = "/w/n"
        for cmd, want in (("(cd /tmp && ls); cp -p /tmp/a.md demo.md", "/w/n/demo.md"),
                          ("(cd /tmp; ls) && cp -p /tmp/a.md demo.md", "/w/n/demo.md"),
                          ("D=/w/n; cp -p /tmp/a.md \"$D/demo.md\"", "/w/n/demo.md"),
                          ("D=/w/n; cp -p /tmp/a.md ${D}/demo.md", "/w/n/demo.md"),
                          ("cd /tmp && (cd /w/n && cp -p a.md b.md)", "/w/n/b.md")):
            ev.command = cmd
            dests, _complete, _sources, possible = hooks._bash_parse_all(ev)
            self.assertIn(gb(want), [os.path.normpath(p) for p in dests + possible], cmd)

    def test_round6_an_unresolved_destination_holds_the_named_brain_paths(self):
        ev = self.ev("post-tool", session="wk")
        ev.cwd = "/x"
        ev.command = "cd /w/n && cp -p a.md \"$OUT\""
        dests, complete, _sources, possible = hooks._bash_parse_all(ev)
        self.assertFalse(complete)
        self.assertIn(gb("/w/n"), [os.path.normpath(p) for p in dests + possible])

    # -- round 7: takeover digests, drive-qualified paths, Windows case folding, incomplete listings ----------------
    def test_round7_an_unreadable_file_is_never_taken_over(self):
        self.good_note("rha")
        core.record_worker_write(self.brain, "wk", "notes/rha.md")
        with mock.patch.object(core, "file_sha256", return_value="unreadable"):
            self.assertFalse(core.take_over(self.brain, "lead", "notes/rha.md"))
        self.assertEqual(list(core.worker_writes(self.brain)), ["notes/rha.md"])
        self.assertEqual(core.takeovers(self.brain), [])

    def test_round7_unreadable_never_matches(self):
        from lacklib import sync as sync_mod
        self.good_note("rhb")
        self.write_raw("0001-x.takeover", "lack-hold 1\nts=1\nsession=lead\npath=notes/rhb.md\nsha256=unreadable\n"
                       "released=\nend\n", sub=core.WORKER_TAKEOVERS)
        with mock.patch.object(core, "file_sha256", return_value="unreadable"):
            self.assertEqual(sync_mod._held_now(self.brain, ["notes/rhb.md"]), [])
        t = core.takeovers(self.brain)[0]
        self.assertTrue(core.takeover_changed(self.brain, t))

    def test_round7_drive_qualified_and_unc_paths_are_untrusted(self):
        for path in ("C:/notes/demo.md", "C:notes/demo.md", "c:", "//server/share/x.md", "notes/a:b.md"):
            with self.subTest(path=path):
                self.assertFalse(core._canonical_rel(path))
        self.assertTrue(core._canonical_rel("."))
        self.assertTrue(core._canonical_rel("notes/demo.md"))

    def test_round7_takeover_folds_case_on_windows(self):
        for n in ("rhc", "rhd"):
            self.good_note(n)
        core.record_worker_write(self.brain, "wk", "Notes")
        with mock.patch.object(core, "_NT", True):
            self.assertTrue(core.take_over(self.brain, "lead", "notes/rhc.md"))
        self.assertEqual(sorted(core.worker_writes(self.brain)), ["notes/rhd.md"])

    def test_round7_an_incomplete_listing_keeps_the_directory(self):
        self.good_note("rhe")
        self.good_note("rhf")
        core.record_worker_write(self.brain, "wk", "notes")
        real = core.Brain.git

        def warn(brain, *args, **kw):
            rc, out, err = real(brain, *args, **kw)
            return (rc, out, "warning: could not open directory 'notes/x/': Permission denied") \
                if args[:1] == ("status",) else (rc, out, err)
        with mock.patch.object(core.Brain, "git", warn):
            self.assertFalse(core.take_over(self.brain, "lead", "notes/rhe.md"))
            sync.sync(self.brain, session="")
        self.assertEqual(list(core.worker_writes(self.brain)), ["notes"])
        self.assertNotIn("notes/rhf.md", self.tracked())

    def test_round7_a_brain_root_destination_is_held_when_status_fails(self):
        from lacklib import sync as sync_mod
        self.mark()
        self.good_note("rhg")
        with mock.patch.object(sync_mod, "_status", return_value=None):
            hooks._hold_worker_shell_writes(self.brain, "wk", [str(self.root)])
        self.assertEqual(list(core.worker_writes(self.brain)), ["."])
        self.assertEqual(sync_mod._held_now(self.brain, ["notes/rhg.md"]), [])

    def test_round7_line_ending_notices_do_not_make_a_listing_incomplete(self):
        self.good_note("rhh")
        real = core.Brain.git
        for err, ok in (("warning: in the working copy of 'notes/rhh.md', LF will be replaced by CRLF the next time "
                         "Git touches it\n", True),
                        ("warning: LF will be replaced by CRLF in notes/rhh.md.\nThe file will have its original line "
                         "endings in your working directory\n", True),
                        ("warning: could not open directory 'x/': Permission denied\n", False),
                        ("error: bad ref\n", False)):
            with self.subTest(err=err):
                def fake(brain, *args, err=err, **kw):
                    rc, out, e = real(brain, *args, **kw)
                    return (rc, out, err) if args[:1] == ("status",) else (rc, out, e)
                with mock.patch.object(core.Brain, "git", fake):
                    self.assertEqual(core.git_status(self.brain) is not None, ok)

    def test_round7_destinations_across_comments_cd_options_scopes_and_home(self):
        ev = self.ev("post-tool", session="wk")
        home = os.path.expanduser("~")
        for cmd, cwd, want in (("ls # inspect\ncp -p /tmp/demo.md demo.md", "/w/n", "/w/n/demo.md"),
                               ("echo 'a # b'; cp -p a b.md", "/w/n", "/w/n/b.md"),
                               ("echo a#b; cp -p a c.md", "/w/n", "/w/n/c.md"),
                               ("cp -p a \\\nd.md", "/w/n", "/w/n/d.md"),
                               ("cd -- /w/n && cp -p /tmp/demo.md demo.md", "/x", "/w/n/demo.md"),
                               ("cd -P /w/n && cp -p /tmp/demo.md e.md", "/x", "/w/n/e.md"),
                               ("D=/w/n; (D=/tmp); cp -p a \"$D/f.md\"", "/x", "/w/n/f.md"),
                               ("cp -p a \"${HOME}/lack/notes/g.md\"", "/x", home + "/lack/notes/g.md"),
                               ("cp -p a $HOME/lack/notes/h.md", "/x", home + "/lack/notes/h.md")):
            with self.subTest(cmd=cmd):
                ev.command, ev.cwd = cmd, cwd
                dests, _complete, _sources, possible = hooks._bash_parse_all(ev)
                self.assertIn(gb(want), [os.path.normpath(p) for p in dests + possible])

    def test_round7_an_unresolved_destination_holds_its_literal_prefix(self):
        ev = self.ev("post-tool", session="wk")
        home = os.path.expanduser("~")
        for cmd in ("cp -p /tmp/demo.md \"$HOME/lack/notes/$file\"", "cp -p /tmp/demo.md ~/lack/notes/*.md",
                    "D=/tmp; (D=$X; cp -p a \"$HOME/lack/notes/$D\")"):
            with self.subTest(cmd=cmd):
                ev.command, ev.cwd = cmd, "/x"
                dests, complete, _sources, possible = hooks._bash_parse_all(ev)
                self.assertFalse(complete)
                self.assertIn(os.path.normpath(home + "/lack/notes"), [os.path.normpath(p) for p in possible])

    # -- round 8: declared variables, opaque commands, separators, Windows folding at registration ------------------
    def _held_after(self, name, command, cwd):
        """A worker runs command; the note keeps an old time (cp -p), so only a named directory can hold it."""
        self.mark()
        hooks.handle(self.brain, self.ev("session-start", session="wk"))
        self.good_note(name)
        self.settle("notes/%s.md" % name)
        self.post("Bash", command=command, cwd=cwd, session="wk")
        return "notes/%s.md" % name in core.worker_writes(self.brain) or "notes" in core.worker_writes(self.brain)

    def test_round8_declared_literal_variables_are_remembered(self):
        notes = str(self.root / "notes")
        for i, kw in enumerate(("export", "declare", "readonly", "typeset", "local", "export -n", "declare -x")):
            with self.subTest(kw=kw):
                name = "r8d%d" % i
                self.assertTrue(self._held_after(
                    name, "%s D=%s; cp -p /tmp/a.md \"$D/%s.md\"" % (kw, sh(notes), name), str(self.tmp)))

    def test_round8_a_non_literal_declaration_forgets_the_name(self):
        ev = self.ev("post-tool", session="wk")
        ev.cwd = "/x"
        ev.command = "D=/w/n; export D=\"$OTHER\"; cp -p /tmp/a.md \"$D/demo.md\""
        dests, complete, _sources, possible = hooks._bash_parse_all(ev)
        self.assertFalse(complete)
        self.assertNotIn(gb("/w/n/demo.md"), [os.path.normpath(p) for p in dests])

    def test_round8_opaque_or_unresolved_commands_hold_their_directory(self):
        notes = str(self.root / "notes")
        for i, (cmd, cwd) in enumerate((("cd %s; cp -p /tmp/a.md \"$(basename /tmp/a.md)\"" % sh(notes), str(self.tmp)),
                                        ("cd %s; bash -c 'cp -p /tmp/a.md demo.md'" % sh(notes), str(self.tmp)),
                                        ("cp -p /tmp/a.md \"$(basename /tmp/a.md)\"", notes),
                                        ("bash -c 'cp -p /tmp/a.md demo.md'", notes))):
            with self.subTest(cmd=cmd, cwd=cwd):
                name = "r8o%d" % i
                self.assertTrue(self._held_after(name, cmd, cwd))
                ev = self.ev("post-tool", session="wk")
                ev.command, ev.cwd = cmd, cwd
                _d, complete, _s, possible = hooks._bash_parse_all(ev)
                self.assertFalse(complete)
                self.assertIn(os.path.normpath(notes), [os.path.normpath(p) for p in possible])

    def test_round8_loose_paths_drop_shell_separators(self):
        ev = self.ev("post-tool", session="wk")
        got = hooks._loose_paths("cd /w/n; (cp a /w/m)&& x>/w/o|y</w/p", ev)
        for want in ("/w/n", "/w/m", "/w/o", "/w/p"):
            self.assertIn(gb(want), got)
        self.assertFalse(any(c in p for p in got for c in ";&|()<>"))

    def test_round8_registration_folds_case_on_windows(self):
        from lacklib import sync as sync_mod
        self.mark()
        self.good_note("r8w")
        self.settle("notes/r8w.md")
        listing = [("??", ["Notes/R8w.md"])]
        with mock.patch.object(core, "_NT", True), mock.patch.object(sync_mod, "_status", return_value=listing), \
                mock.patch.object(core, "read_trace", return_value=[(time.time(), "start", "")]):
            hooks._hold_worker_shell_writes(self.brain, "wk", [str(self.root / "notes" / "r8w.md")])
            hooks._hold_worker_shell_writes(self.brain, "wk", [str(self.root / "NOTES")])
        self.assertIn("Notes/R8w.md", core.worker_writes(self.brain))

    def test_round8_a_folded_claim_releases_a_later_change(self):
        from lacklib import sync as sync_mod
        self.mark()
        self.good_note("r8c")
        os.utime(self.root / "notes" / "r8c.md", (101.8, 101.8))
        with mock.patch.object(core, "_NT", True), \
                mock.patch.object(sync_mod, "_status", return_value=[("??", ["notes/r8c.md"])]), \
                mock.patch.object(core, "claims_by_others", return_value={"Notes/R8C.md": 104}), \
                mock.patch.object(core, "read_trace", return_value=[(100, "start", "")]):
            hooks._hold_worker_shell_writes(self.brain, "wk")
        self.assertNotIn("notes/r8c.md", core.worker_writes(self.brain))

    # -- round 9: change-time evidence, the broader worker trigger, read-only git, memory-write evidence ------------
    def _old_mtime_note(self, name):
        """A note as cp -p leaves it: an old mtime, a fresh inode change time."""
        self.good_note(name)
        self.settle("notes/%s.md" % name)
        return "notes/%s.md" % name

    def test_round9_change_time_holds_a_write_named_only_through_a_variable(self):
        self.mark()
        hooks.handle(self.brain, self.ev("session-start", session="wk"))
        rel = self._old_mtime_note("r9a")
        if not mtime_only():
            self.assertGreater(core.change_time(str(self.root / rel)), time.time() - 60)   # ctime is now
        cmd = 'D="$(echo %s/notes)"; cp -p /tmp/a.md "$D/r9a.md"' % sh(self.root)
        ev = self.ev("post-tool", session="wk")
        ev.command, ev.cwd = cmd, str(self.tmp)
        self.assertFalse(any(rel in p for p in hooks._bash_parse_all(ev)[0]))   # the parse cannot see it
        # Since round 22 the loose scan keeps quoted words whole, so the quoted brain root inside "$(echo ...)" is a
        # possible destination: the write is held on Windows too, without any change-time evidence.
        guessed = {self.brain.rel(p) for p in hooks._bash_parse_all(ev)[3]}
        self.assertIn(".", guessed)
        if not mtime_only():
            # POSIX: the inode change time alone still holds it (no quoted-word guess, no brain path guessed)
            with mock.patch.object(hooks, "_loose_quoted", lambda _text: iter(())):
                self.assertFalse({self.brain.rel(p) for p in hooks._bash_parse_all(ev)[3]} - {None})
                self.post("Bash", command=cmd, cwd=str(self.tmp), session="wk")
            self.assertIn(rel, core.worker_writes(self.brain))
            core.release_worker_writes(self.brain, list(core.worker_writes(self.brain)))
            self.assertNotIn(rel, core.worker_writes(self.brain))
        self.post("Bash", command=cmd, cwd=str(self.tmp), session="wk")
        self.assertIn(rel, core.worker_writes(self.brain))   # both platforms

    def test_round9_commands_run_inside_the_brain_always_scan(self):
        notes = str(self.root / "notes")
        # (command, held on Windows too): a resolved destination or a held directory holds whatever the time; the
        # cd into a missing directory leaves only time evidence (the accepted Windows limit)
        for i, (cmd, everywhere) in enumerate((("cd /tmp; cd -; cp -p /tmp/a.md r9b%d.md", True),
                                               ("cd /missing-dir; cp -p /tmp/a.md r9b%d.md", False),
                                               ("cp -p /tmp/a.md \"$OUT\"/r9b%d.md", True))):
            with self.subTest(cmd=cmd):
                self.mark()
                hooks.handle(self.brain, self.ev("session-start", session="wk"))
                rel = self._old_mtime_note("r9b%d" % i)
                self.post("Bash", command=cmd % i, cwd=notes, session="wk")
                if everywhere or not mtime_only():
                    self.assertIn(rel, core.worker_writes(self.brain))
                else:
                    self.assertNotIn(rel, core.worker_writes(self.brain))

    def test_round9_bare_export_and_cd_dash_keep_known_values(self):
        ev = self.ev("post-tool", session="wk")
        for cmd, cwd, want in (("D=/w/n; export D; cp -p /tmp/a.md \"$D/demo.md\"", "/x", "/w/n/demo.md"),
                               ("D=/w/n; declare -x D; cp -p a \"$D/b.md\"", "/x", "/w/n/b.md"),
                               ("cd /tmp; cd -; cp -p /tmp/a.md demo.md", "/w/n", "/w/n/demo.md"),
                               ("cd /w/n; cd /tmp; cd -; cp -p a c.md", "/x", "/w/n/c.md"),
                               ("cd /w/n; (cd /tmp; cd /y); cd -; cp -p a d.md", "/x", "/x/d.md")):
            with self.subTest(cmd=cmd):
                ev.command, ev.cwd = cmd, cwd
                dests = hooks._bash_parse_all(ev)[0]
                self.assertIn(gb(want), [os.path.normpath(p) for p in dests])
        ev.command, ev.cwd = "cd -; cp -p a e.md", "/w/n"            # OLDPWD unknown at the start
        dests, complete, _s, _p = hooks._bash_parse_all(ev)
        self.assertFalse(complete)
        self.assertEqual(dests, [])

    def test_round9_read_only_git_is_not_opaque(self):
        ev = self.ev("post-tool", session="wk")
        for cmd in ("git --no-optional-locks status --short", "git --no-pager diff", "git -P log -1",
                    "git -c core.pager=cat --literal-pathspecs show HEAD", "git --git-dir=.git ls-files",
                    "git -C . --work-tree . rev-parse HEAD", "git --namespace x for-each-ref", "git reflog",
                    "git cat-file -p HEAD", "git describe", "git shortlog -s", "git ls-tree HEAD", "git blame a.md"):
            with self.subTest(cmd=cmd):
                ev.command, ev.cwd = cmd, str(self.root)
                self.assertEqual(hooks._bash_parse_all(ev), ([], True, [], []))
        for cmd in ("git --frobnicate status", "git reflog expire --all", "git reflog delete HEAD@{1}",
                    "git --no-pager stash"):
            with self.subTest(cmd=cmd):
                ev.command, ev.cwd = cmd, str(self.root)
                self.assertFalse(hooks._bash_parse_all(ev)[1])
        ev.command, ev.cwd = "git --no-pager diff --output=notes/x.md", str(self.root)
        self.assertEqual(hooks._bash_parse_all(ev)[0], [str(self.root / "notes" / "x.md")])
        ev.command = "git --work-tree=/w checkout -- a.md"
        self.assertEqual(hooks._bash_parse_all(ev)[0], [gb("/w/a.md")])

    def test_round9_read_only_git_in_the_brain_root_holds_nothing(self):
        self.mark()
        hooks.handle(self.brain, self.ev("session-start", session="wk"))
        older, claimed = self._old_mtime_note("r9old"), self._old_mtime_note("r9claim")
        start = min(ts for ts, _, _ in core.read_trace(self.brain, "wk"))
        times = {older: start - 3600, claimed: start + 5}

        def change_time(path):
            return times.get(self.brain.rel(path), start - 3600)
        for cmd in ("git --no-optional-locks status --short", "git --no-pager diff"):
            with self.subTest(cmd=cmd), mock.patch.object(core, "change_time", side_effect=change_time), \
                    mock.patch.object(core, "claims_by_others", return_value={claimed: int(start) + 60}):
                self.post("Bash", command=cmd, cwd=str(self.root), session="wk")
                self.assertEqual(dict(core.worker_writes(self.brain)), {})

    def test_round9_read_only_commands_are_no_memory_write(self):
        hooks.handle(self.brain, self.ev("session-start", session="lead"))
        self.good_note("r9m")                               # fresh and dirty, written by someone else
        for cmd in ("git --no-optional-locks status --short", "python3 -B -c 'print(2)'", "mytool --out \"$X\"",
                    "ls -la"):
            with self.subTest(cmd=cmd):
                self.post("Bash", command=cmd, cwd=str(self.root / "notes"), session="lead")
                self.assertFalse(any(k == "brain-bash" for _, k, _ in core.read_trace(self.brain, "lead")))

    def test_round9_memory_write_needs_a_dirty_destination(self):
        from lacklib import sync as sync_mod
        hooks.handle(self.brain, self.ev("session-start", session="lead"))
        notes = self.root / "notes"
        notes.mkdir(exist_ok=True)
        self.post("Bash", command="rm -f %s/notes/never-existed.md" % sh(self.root), cwd=str(self.tmp), session="lead")
        self.assertFalse(any(k == "brain-bash" for _, k, _ in core.read_trace(self.brain, "lead")))
        (notes / "r9w.md").write_text("x\n", encoding="utf-8")
        with mock.patch.object(sync_mod, "_status", return_value=None):          # no listing: no evidence
            self.post("Bash", command="cp /x/a.md %s/notes/r9w.md" % sh(self.root), cwd=str(self.tmp), session="lead")
        self.assertFalse(any(k == "brain-bash" for _, k, _ in core.read_trace(self.brain, "lead")))
        self.post("Bash", command="cp /x/a.md %s/notes/" % sh(self.root), cwd=str(self.tmp), session="lead")
        self.assertFalse(any(k == "brain-bash" for _, k, _ in core.read_trace(self.brain, "lead")))   # a.md, not r9w
        self.post("Bash", command="cp /x/r9w.md %s/notes/" % sh(self.root), cwd=str(self.tmp), session="lead")
        self.assertIn(("brain-bash", "notes/r9w.md"), [(k, v) for _, k, v in core.read_trace(self.brain, "lead")])

    def test_round9_change_time_is_mtime_on_windows(self):
        rel = self._old_mtime_note("r9n")
        p = str(self.root / rel)
        st = os.lstat(p)
        with mock.patch.object(core, "_NT", True):
            self.assertEqual(core.change_time(p), st.st_mtime)
        with mock.patch.object(core, "_NT", False):
            self.assertEqual(core.change_time(p), max(st.st_mtime, st.st_ctime))

    # -- round 10: only commands that may write scan; another session's recorded content is released ---------------
    def _lead_wrote(self, name, text="lead text\n"):
        hooks.handle(self.brain, self.ev("session-start", session="lead"))
        self.write("notes/%s.md" % name, text)
        self.write_ev("notes/%s.md" % name, session="lead")
        return "notes/%s.md" % name

    def _worker_live(self):
        self.mark()
        hooks.handle(self.brain, self.ev("session-start", session="wk"))

    def test_round10_a_lead_write_records_its_content(self):
        rel = self._lead_wrote("r10s")
        rows = [v for _, k, v in core.read_trace(self.brain, "lead") if k == "sha"]
        self.assertEqual(rows, ["%s %s" % (core.file_sha256(self.brain, rel), rel)])
        self.assertEqual(core.file_sha256(self.brain, rel), core.attributed_shas(self.brain, "wk")[rel])
        self.assertNotIn(rel, core.attributed_shas(self.brain, "lead"))

    def test_round10_worker_reads_hold_nothing(self):
        self._worker_live()
        self._lead_wrote("r10a")
        for cmd, cwd in (("git --no-optional-locks status --short", self.root), ("git --no-pager diff", self.root),
                         ("git -C %s log -1 --oneline" % sh(self.root), self.tmp), ("cat %s/notes/r10a.md" % sh(self.root),
                                                                                 self.tmp),
                         ("grep -rn lead %s/notes" % sh(self.root), self.tmp), ("ls", self.root / "notes")):
            with self.subTest(cmd=cmd):
                self.post("Bash", command=cmd, cwd=str(cwd), session="wk")
                self.assertEqual(dict(core.worker_writes(self.brain)), {})

    def test_round10_a_worker_copy_holds_only_its_own_file(self):
        self._worker_live()
        lead = self._lead_wrote("r10b")
        mine = self._old_mtime_note("r10bw")                  # what cp -p left behind
        self.post("Bash", command="cp -p /x/w.md %s" % sh(self.root / mine), cwd=str(self.tmp), session="wk")
        held = core.worker_writes(self.brain)
        self.assertIn(mine, held)
        self.assertNotIn(lead, held)

    def test_round10_a_worker_copy_over_the_lead_file_is_held(self):
        self._worker_live()
        lead = self._lead_wrote("r10c")
        (self.root / lead).write_text("worker text\n", encoding="utf-8")
        self.post("Bash", command="cp -p /x/w.md %s" % sh(self.root / lead), cwd=str(self.tmp), session="wk")
        self.assertIn(lead, core.worker_writes(self.brain))

    def test_round10_changed_content_under_an_unresolved_destination_is_held(self):
        self._worker_live()
        lead = self._lead_wrote("r10d")
        (self.root / lead).write_text("worker text\n", encoding="utf-8")
        self.post("Bash", command='mytool --out "$X"', cwd=str(self.root / "notes"), session="wk")
        self.assertIn(lead, core.worker_writes(self.brain))

    def test_round10_identical_content_is_not_held(self):
        self._worker_live()
        lead = self._lead_wrote("r10e")
        (self.root / lead).write_text("lead text\n", encoding="utf-8")    # rewritten, same bytes
        self.post("Bash", command='mytool --out "$X"', cwd=str(self.root / "notes"), session="wk")
        self.assertNotIn(lead, core.worker_writes(self.brain))

    def test_round10_named_or_unreadable_files_stay_held(self):
        self._worker_live()
        lead = self._lead_wrote("r10f")
        self.post("Bash", command="touch %s" % sh(self.root / lead), cwd=str(self.tmp), session="wk")
        self.assertIn(lead, core.worker_writes(self.brain))          # named by the command: held whatever its content
        core.release_worker_writes(self.brain, [lead])
        with mock.patch.object(core, "file_sha256", return_value="unreadable"):
            self.post("Bash", command='mytool --out "$X"', cwd=str(self.root / "notes"), session="wk")
        self.assertIn(lead, core.worker_writes(self.brain))

    def test_round10_shell_memory_writes_record_their_content(self):
        hooks.handle(self.brain, self.ev("session-start", session="lead"))
        (self.root / "notes").mkdir(exist_ok=True)
        (self.root / "notes" / "r10g.md").write_text("x\n", encoding="utf-8")
        self.post("Bash", command="printf 'x\\n' > %s/notes/r10g.md" % sh(self.root), cwd=str(self.tmp), session="lead")
        rows = [v for _, k, v in core.read_trace(self.brain, "lead") if k == "sha"]
        self.assertEqual(rows, ["%s notes/r10g.md" % core.file_sha256(self.brain, "notes/r10g.md")])

    def test_round10_sha_rows_are_ignored_elsewhere(self):
        hooks.handle(self.brain, self.ev("session-start", session="lead"))
        core.trace(self.brain, "lead", "sha", "%s notes/x.md" % ("a" * 64))
        self.assertEqual(core.claims_by_others(self.brain, "wk"), {})
        self.assertEqual(core.owned_files(self.brain, "lead"), set())
        self.assertEqual(core.claimed_by_others(self.brain, "wk"), set())
        self.assertEqual(sync._choose(self.brain, "lead", [])[0], [])

    def test_round10_folded_sha_match_on_windows(self):
        self._worker_live()
        lead = self._lead_wrote("r10h")
        listing = [("??", ["Notes/R10h.md"])]
        from lacklib import sync as sync_mod
        with mock.patch.object(core, "_NT", True), mock.patch.object(sync_mod, "_status", return_value=listing), \
                mock.patch.object(core, "file_sha256", return_value=core.file_sha256(self.brain, lead)):
            hooks._hold_worker_shell_writes(self.brain, "wk")
        self.assertEqual(dict(core.worker_writes(self.brain)), {})

    # -- round 11: writers out of the read-only set, no listing, superseded content, file-specific evidence --------
    def _rows(self, session, *rows):
        """Append trace rows with explicit whole-second times (ts, kind, value)."""
        with open(core._sessions_dir(self.brain) / (session + ".tsv"), "a", encoding="utf-8", newline="\n") as f:
            for ts, kind, val in rows:
                f.write("%d\t%s\t%s\n" % (ts, kind, val))

    def test_round11_write_capable_programs_are_not_reads(self):
        for cmd in ("sort -o r11a.md r11a.md", "uniq /tmp/x r11a.md", "tree -o r11a.md", "file -C -m r11a.md",
                    "less -o r11a.md /tmp/x", "lack note r11a"):
            with self.subTest(cmd=cmd):
                self._worker_live()
                self.good_note("r11a")                         # changed after the worker started
                self.post("Bash", command=cmd, cwd=str(self.root / "notes"), session="wk")
                self.assertIn("notes/r11a.md", core.worker_writes(self.brain))
                core.release_worker_writes(self.brain, list(core.worker_writes(self.brain)))
        ev = self.ev("post-tool", session="wk")
        ev.command, ev.cwd = "sort -o out.md in.md", "/w"
        self.assertFalse(hooks._bash_parse_all(ev)[1])

    def test_round11_a_required_scan_without_a_listing_holds_the_brain(self):
        from lacklib import sync as sync_mod
        self._worker_live()
        with mock.patch.object(sync_mod, "_status", return_value=None):
            self.post("Bash", command="cd /missing-dir; cp -p /tmp/a.md demo.md", cwd=str(self.root / "notes"),
                      session="wk")
        self.assertEqual(list(core.worker_writes(self.brain)), ["."])

    def test_round11_newest_evidence_only_attributes(self):
        sha_x, sha_y = "a" * 64, "b" * 64
        for name, rows_a, rows_b, want in (
                ("newest sha", [(100, "sha", sha_x + " notes/p.md")], [], sha_x),
                ("superseded by another session", [(100, "sha", sha_x + " notes/p.md")],
                 [(101, "sha", sha_y + " notes/p.md")], sha_y),
                ("same second disagrees", [(100, "sha", sha_x + " notes/p.md")],
                 [(100, "sha", sha_y + " notes/p.md")], None),
                ("same second agrees", [(100, "sha", sha_x + " notes/p.md")],
                 [(100, "sha", sha_x + " notes/p.md")], sha_x),
                ("invalidated", [(100, "sha", sha_x + " notes/p.md")], [(101, "unsha", "notes/p.md")], None),
                ("a newer write without content", [(100, "sha", sha_x + " notes/p.md")],
                 [(101, "write", "notes/p.md")], None),
                ("directory invalidated", [(100, "sha", sha_x + " notes/p.md")], [(100, "unsha", "notes")], None),
                ("older directory invalidation", [(101, "sha", sha_x + " notes/p.md")], [(100, "unsha", "notes")],
                 sha_x)):
            with self.subTest(name=name):
                for s in ("ra", "rb", "wk"):
                    (core._sessions_dir(self.brain) / (s + ".tsv")).unlink(missing_ok=True)
                self._rows("ra", *rows_a)
                self._rows("rb", *rows_b)
                self._rows("wk", (90, "start", ""))
                self.assertEqual(core.attributed_shas(self.brain, "wk").get("notes/p.md"), want)
        self._rows("wk", (102, "sha", sha_x + " notes/p.md"))      # the worker's own newest row never attributes
        self.assertNotIn("notes/p.md", core.attributed_shas(self.brain, "wk"))

    def test_round11_a_shell_deletion_invalidates_earlier_content(self):
        self._worker_live()
        lead = self._lead_wrote("r11d")
        text = (self.root / lead).read_text(encoding="utf-8")
        subprocess.run(["git", "-C", str(self.root), "add", lead], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(self.root), "commit", "-qm", "r11d"], check=True, capture_output=True)
        (self.root / lead).write_text("lead edit\n", encoding="utf-8")
        self.write_ev(lead, session="lead")
        (self.root / lead).unlink()
        self.post("Bash", command="rm %s" % sh(self.root / lead), cwd=str(self.tmp), session="lead")
        self.assertIn(("gone", lead), [(k, v) for _, k, v in core.read_trace(self.brain, "lead")])
        (self.root / lead).write_text("lead edit\n", encoding="utf-8")          # an opaque restore by the worker
        self.post("Bash", command='mytool --out "$X"', cwd=str(self.root / "notes"), session="wk")
        self.assertIn(lead, core.worker_writes(self.brain))
        self.assertTrue(text)

    def test_round11_directory_destinations_are_no_evidence(self):
        hooks.handle(self.brain, self.ev("session-start", session="lead"))
        self.good_note("r11e")                                          # another session's dirty file
        self.post("Bash", command="mkdir -p %s/notes" % sh(self.root), cwd=str(self.tmp), session="lead")
        self.post("Bash", command="cp /x/b.md %s/notes/" % sh(self.root), cwd=str(self.tmp), session="lead")
        rows = [(k, v) for _, k, v in core.read_trace(self.brain, "lead")]
        self.assertFalse(any(k == "brain-bash" for k, _ in rows))
        self.assertFalse(any(k == "sha" and v.endswith("notes/r11e.md") for k, v in rows))
        notes = str(self.root / "notes")
        self.assertEqual(hooks._file_dests([(notes, ["/x/b.md", "/x/dir/"])]),
                         [str(self.root / "notes" / "b.md"), str(self.root / "notes" / "dir")])
        self.assertEqual(hooks._file_dests([(notes, [])]), [])
        self.assertEqual(hooks._file_dests([(notes, None)]), [])

    def test_round11_a_lead_mkdir_keeps_a_worker_hold(self):
        self._worker_live()
        mine = self._old_mtime_note("r11f")
        core.record_worker_write(self.brain, "wk", mine)
        self.post("Bash", command="mkdir -p %s/notes" % sh(self.root), cwd=str(self.tmp), session="lead")
        self.assertIn(mine, core.worker_writes(self.brain))
        self.assertNotIn(mine, core.attributed_shas(self.brain, "wk"))

    def test_round12_a_missing_listing_holds_the_brain_whatever_was_named(self):
        from lacklib import sync as sync_mod
        self._worker_live()
        self.good_note("source")
        cmd = "sort -u --output=$HOME/brain/notes/demo.md ~/brain/notes/source.md"
        with mock.patch.object(hooks, "_home", return_value=str(self.root.parent)):
            with mock.patch.object(sync_mod, "_status", return_value=None):
                self.good_note("demo")
                self.post("Bash", command=cmd, cwd=str(self.tmp), session="wk")
        self.assertIn(".", core.worker_writes(self.brain))
        self.settle("notes/demo.md")                    # settled: only the hold can keep them out of a sync
        self.settle("notes/source.md")
        sync.sync(self.brain, session="")                               # a valid listing now: nothing committed
        self.assertNotIn("notes/demo.md", self.tracked())
        self.assertNotIn("notes/source.md", self.tracked())
        # the second registration on its own: no hold left, then a scan naming one file without a listing
        core.release_worker_writes(self.brain, list(core.worker_writes(self.brain)))
        self.assertEqual(list(core.worker_writes(self.brain)), [])
        with mock.patch.object(sync_mod, "_status", return_value=None):
            hooks._hold_worker_shell_writes(self.brain, "wk", [str(self.root / "notes" / "demo.md")])
        self.assertEqual(sorted(core.worker_writes(self.brain)), [".", "notes/demo.md"])
        core.release_worker_writes(self.brain, list(core.worker_writes(self.brain)))
        sync.sync(self.brain, session="")                               # control: without a hold they commit
        self.assertIn("notes/demo.md", self.tracked())

    def test_round12_sources_pair_with_destinations_per_simple_command(self):
        hooks.handle(self.brain, self.ev("session-start", session="lead"))
        self.good_note("demo")                                          # another session's dirty file
        b = self.tmp / "b.md"
        b.write_text("b\n", encoding="utf-8")
        notes = self.root / "notes"
        for cmd in ("cp %s/demo.md %s/ && cp %s %s/" % (sh(notes), sh(self.tmp), sh(b), sh(notes)),
                    "cp %s/demo.md %s/; cp %s %s/" % (sh(notes), sh(self.tmp), sh(b), sh(notes)),
                    "(cp %s/demo.md %s/) | cp %s %s/" % (sh(notes), sh(self.tmp), sh(b), sh(notes))):
            with self.subTest(cmd=cmd):
                self.post("Bash", command=cmd, cwd=str(self.tmp), session="lead")
                rows = [(k, v) for _, k, v in core.read_trace(self.brain, "lead")]
                self.assertNotIn(("brain-bash", "notes/demo.md"), rows)
                self.assertFalse(any(k in ("sha", "unsha") and v.endswith("notes/demo.md") for k, v in rows))
        ev = self.ev("post-tool", session="lead")
        for cmd, want in (("cp %s/demo.md /tmp/ && cp %s %s/" % (sh(notes), sh(b), sh(notes)), [str(notes / "b.md")]),
                          ('cp "$x" %s/' % sh(notes), []),                     # an unresolved source pairs nothing
                          ("cp %s %s/" % (sh(b), sh(notes)), [str(notes / "b.md")]),
                          ("cp -t %s %s" % (sh(notes), sh(b)), [str(notes / "b.md")]),
                          ('env -C "$d" cp %s %s/' % (sh(b), sh(notes)), []),       # an opaque wrapper attributes nothing
                          ("mkdir -p %s && cp %s /tmp/" % (sh(notes), sh(b)), []),
                          ("echo x > %s/a.md" % sh(notes), [str(notes / "a.md")])):
            with self.subTest(cmd=cmd):
                ev.command, ev.cwd = cmd, str(self.tmp)
                got = [d for d in hooks._file_dests(hooks._bash_parse_full(ev)[4]) if d.startswith(str(self.root))]
                self.assertEqual(got, want)

    def test_round12_rg_preprocessors_are_opaque(self):
        ev = self.ev("post-tool", session="wk")
        ev.cwd = "/w"
        for cmd in ("rg --pre ./fix.sh x", "rg --pre=./fix.sh x", "rg --pre-glob '*.md' --pre sh x",
                    "rg --pre-glob=*.md x"):
            with self.subTest(cmd=cmd):
                ev.command = cmd
                self.assertFalse(hooks._bash_parse_all(ev)[1])
        ev.command = "rg -n pre x"
        self.assertEqual(hooks._bash_parse_all(ev), ([], True, [], []))
        self._worker_live()
        self.good_note("r12p")                                          # changed after the worker started
        self.post("Bash", command="rg --pre ./fix.sh demo", cwd=str(self.root / "notes"), session="wk")
        self.assertIn("notes/r12p.md", core.worker_writes(self.brain))


    def test_round13_only_understood_unconditional_writers_attribute(self):
        hooks.handle(self.brain, self.ev("session-start", session="lead"))
        self.good_note("demo")                                          # another session's dirty file
        src = self.tmp / "src"
        (src / "notes").mkdir(parents=True)
        (src / "demo.md").write_text("other\n", encoding="utf-8")
        (src / "notes" / "demo.md").write_text("other\n", encoding="utf-8")
        notes = self.root / "notes"
        for cmd in ("rsync --dry-run %s %s/" % (sh(src / "demo.md"), sh(notes)),
                    "rsync -an %s %s/" % (sh(src / "demo.md"), sh(notes)),
                    "rsync -a --exclude demo.md %s/notes/ %s/" % (sh(src), sh(notes)),
                    "cp -n %s %s/" % (sh(src / "demo.md"), sh(notes)), "cp --no-clobber %s %s/" % (sh(src / "demo.md"), sh(notes)),
                    "cp -u %s %s/" % (sh(src / "demo.md"), sh(notes)), "cp -i %s %s/" % (sh(src / "demo.md"), sh(notes)),
                    "cp --backup %s %s/" % (sh(src / "demo.md"), sh(notes)), "cp -l %s %s/" % (sh(src / "demo.md"), sh(notes)),
                    "cp --attributes-only %s %s/" % (sh(src / "demo.md"), sh(notes)),
                    "cp --parents %s %s/" % (sh(src / "demo.md"), sh(notes)), "mv -n %s %s/" % (sh(src / "x.md"), sh(notes)),
                    "install -C %s %s/" % (sh(src / "demo.md"), sh(notes)), "dd if=/dev/null of=%s/demo.md" % sh(notes),
                    "scp %s %s/" % (sh(src / "demo.md"), sh(notes)), "ln -sf %s %s/demo.md" % (sh(src / "demo.md"), sh(notes)),
                    "touch %s/demo.md" % sh(notes), "truncate -s 5 %s/demo.md" % sh(notes), "sed %s/demo.md" % sh(notes),
                    "perl -pe 1 %s/demo.md" % sh(notes), "tee --frob %s/demo.md" % sh(notes)):
            with self.subTest(cmd=cmd):
                self.post("Bash", command=cmd, cwd=str(self.tmp), session="lead")
                rows = [(k, v) for _, k, v in core.read_trace(self.brain, "lead")]
                self.assertNotIn(("brain-bash", "notes/demo.md"), rows)
                self.assertFalse(any(k == "sha" and v.endswith("notes/demo.md") for k, v in rows))
        ev = self.ev("post-tool", session="lead")
        f = str(notes / "demo.md")
        for cmd, attributes in (("cp %s %s/" % (sh(src / "demo.md"), sh(notes)), True),
                                ("cp -pf --preserve=mode %s %s/" % (sh(src / "demo.md"), sh(notes)), True),
                                ("cp -t %s %s" % (sh(notes), sh(src / "demo.md")), True),
                                ("mv -f %s %s/" % (sh(src / "demo.md"), sh(notes)), True),
                                ("install -m 644 %s %s/" % (sh(src / "demo.md"), sh(notes)), True),
                                ("echo x > %s" % sh(f), True), ("echo x >> %s" % sh(f), True), ("echo x >| %s" % sh(f), True),
                                ("echo x | tee -a %s" % sh(f), True), ("sed -i 's/a/b/' %s" % sh(f), True),
                                ("sed -i.bak -e s/a/b/ %s" % sh(f), True), ("perl -pi -e 's/a/b/' %s" % sh(f), True),
                                ("perl -i -pe 1 %s" % sh(f), True),
                                ("rsync -a %s %s/" % (sh(src / "demo.md"), sh(notes)), False),
                                ("cp -n %s %s/" % (sh(src / "demo.md"), sh(notes)), False),
                                ("cp -fn %s %s/" % (sh(src / "demo.md"), sh(notes)), False),
                                ("cp --sparse=always %s %s/" % (sh(src / "demo.md"), sh(notes)), False),
                                ("tar -xf /tmp/a.tar -C %s" % sh(notes), False),
                                ("touch %s" % sh(f), False), ("truncate -s 5 %s" % sh(f), False),
                                ("truncate -s 0 %s" % sh(f), False)):           # parsed only: the file is not empty
            with self.subTest(cmd=cmd):
                ev.command, ev.cwd = cmd, str(self.tmp)
                got = [d for d in hooks._file_dests(hooks._bash_parse_full(ev)[4]) if d.startswith(str(self.root))]
                self.assertEqual(got, [f] if attributes else [])
        empty = notes / "r13-empty.md"
        empty.write_text("", encoding="utf-8")                          # what touch creates: attributable
        for cmd, attributes in (("touch %s" % sh(empty), True), ("truncate -s 0 %s" % sh(empty), True),
                                ("truncate --size=0 -c %s" % sh(empty), True), ("truncate -s 4 %s" % sh(empty), False)):
            with self.subTest(cmd=cmd):
                ev.command = cmd
                self.assertEqual(hooks._file_dests(hooks._bash_parse_full(ev)[4]), [str(empty)] if attributes else [])

    def test_round13_a_lead_dry_run_keeps_a_worker_hold(self):
        self._worker_live()
        src = self.tmp / "src"
        src.mkdir()
        (src / "r13w.md").write_text("w\n", encoding="utf-8")
        mine = self._old_mtime_note("r13w")
        core.record_worker_write(self.brain, "wk", mine)
        hooks.handle(self.brain, self.ev("session-start", session="lead"))
        self.post("Bash", command="rsync --dry-run %s %s/notes/" % (sh(src / "r13w.md"), sh(self.root)), cwd=str(self.tmp),
                  session="lead")
        self.assertFalse(any(k == "sha" and v.endswith(mine) for _, k, v in core.read_trace(self.brain, "lead")))
        self.assertNotIn(mine, core.attributed_shas(self.brain, "wk"))
        self.post("Bash", command="rsync --dry-run %s %s/notes/" % (sh(src / "r13w.md"), sh(self.root)), cwd=str(self.tmp),
                  session="wk")                                         # the worker's own scan keeps it held
        self.assertIn(mine, core.worker_writes(self.brain))

    def _other_wrote(self, name, text="other text\n", age=5):
        """Another live session wrote notes/<name>.md through a file tool <age> seconds ago (its trace rows aged)."""
        hooks.handle(self.brain, self.ev("session-start", session="other"))
        rel = "notes/%s.md" % name
        self.write(rel, text)
        self.write_ev(rel, session="other")
        self.age_trace("other", age)
        return rel

    def _lead_rows(self, rel):
        return [(k, v) for _, k, v in core.read_trace(self.brain, "lead")
                if k in ("brain-bash", "sha") and v.split(" ")[-1] == rel]

    def test_round14_attribution_needs_change_evidence(self):
        from lacklib import sync as sync_mod
        hooks.handle(self.brain, self.ev("session-start", session="lead"))
        f = self.root / "notes"
        # baseline: an allowlisted append that really ran, after another session's older evidence: attributed
        rel = self._other_wrote("r14a")
        with open(self.root / rel, "a", encoding="utf-8") as fh:
            fh.write("more\n")
        self.post("Bash", command="printf 'more\\n' >> %s/r14a.md" % sh(f), cwd=str(self.tmp), session="lead")
        self.assertIn(("brain-bash", rel), self._lead_rows(rel))
        self.assertIn(rel, core.attributed_shas(self.brain, "wk"))
        # 1. not an allowlisted writer
        rel = self._other_wrote("r14b")
        self.post("Bash", command="dd if=/dev/null of=%s/r14b.md" % sh(f), cwd=str(self.tmp), session="lead")
        self.assertEqual(self._lead_rows(rel), [])
        # 2. not dirty in the validated status
        rel = self._other_wrote("r14c")
        with mock.patch.object(sync_mod, "_status", return_value=[]):
            self.post("Bash", command="echo x >> %s/r14c.md" % sh(f), cwd=str(self.tmp), session="lead")
        self.assertEqual(self._lead_rows(rel), [])
        # 3. changed outside the window before the hook
        rel = self._other_wrote("r14d", age=120)
        with mock.patch.object(core, "change_time", return_value=time.time() - hooks.ATTRIBUTION_WINDOW - 5):
            self.post("Bash", command="echo x >> %s/r14d.md" % sh(f), cwd=str(self.tmp), session="lead")
        self.assertEqual(self._lead_rows(rel), [])
        # 4. not strictly newer than another session's evidence row: the same second, then the row's own second
        rel = self._other_wrote("r14e", age=0)
        self.post("Bash", command="echo x >> %s/r14e.md" % sh(f), cwd=str(self.tmp), session="lead")
        self.assertEqual(self._lead_rows(rel), [])
        rel = self._other_wrote("r14f", age=3)
        row = max(ts for ts, k, v in core.read_trace(self.brain, "other") if v.endswith(rel))
        with mock.patch.object(core, "change_time", return_value=row + 0.9):
            self.post("Bash", command="echo x >> %s/r14f.md" % sh(f), cwd=str(self.tmp), session="lead")
        self.assertEqual(self._lead_rows(rel), [])
        with mock.patch.object(core, "change_time", return_value=row + 1.0):
            self.post("Bash", command="echo x >> %s/r14f.md" % sh(f), cwd=str(self.tmp), session="lead")
        self.assertIn(("brain-bash", rel), self._lead_rows(rel))
        self.assertEqual(hooks.ATTRIBUTION_WINDOW, 30)

    def test_round14_quoted_and_escaped_operators_are_words(self):
        ev = self.ev("post-tool", session="lead")
        ev.cwd = "/w"
        for cmd in ("rg -n '>' /w/a.md", "grep -n '>>' /w/a.md", "grep '>|' /w/a.md", 'grep "a>b" /w/a.md',
                    "grep 'a|b' /w/a.md", "echo a\\>b /w/a.md", "echo \\>\\> /w/a.md", "grep '<' /w/a.md",
                    "grep '(' /w/a.md", 'grep "\\>" /w/a.md'):
            with self.subTest(cmd=cmd):
                ev.command = cmd
                self.assertEqual(hooks._bash_parse_full(ev)[0], [])
        for cmd, want in (("echo x > /w/o.md", ["/w/o.md"]), ("echo '>' >> /w/o.md", ["/w/o.md"]),
                          ("grep '|' /w/a.md | tee /w/t.md", ["/w/t.md"]), ("echo \"a;b\" > /w/o.md", ["/w/o.md"])):
            with self.subTest(cmd=cmd):
                ev.command = cmd
                self.assertEqual(hooks._bash_parse_full(ev)[0], [gb(w) for w in want])
        # the shell agrees: the quoted pattern creates no file
        if os.name != "nt":
            d = self.tmp / "q"
            d.mkdir()
            subprocess.run(["bash", "-c", "echo hi | grep -n '>' ; echo hi | grep '>>' ; true"], cwd=str(d),
                           capture_output=True)
            self.assertEqual(sorted(os.listdir(d)), [])

    def test_round14_review_commands_attribute_nothing(self):
        hooks.handle(self.brain, self.ev("session-start", session="lead"))
        rel = self._other_wrote("demo", text="pattern\n")
        sha = core.file_sha256(self.brain, rel)
        f = self.root / rel
        row = max(ts for ts, k, v in core.read_trace(self.brain, "other") if v.endswith(rel))
        # the quoted searches: the file's change time stays fresh, so only the parse can refuse them; the
        # conditional writes: the file kept the change time of the other session's write (its row's second)
        for cmd, changed in (("rg -n '>' %s" % sh(f), None), ("grep -n '>>' %s" % sh(f), None),
                             ("grep -q pattern %s || echo pattern >> %s" % (sh(f), sh(f)), row + 0.5),
                             ("test -e %s || cp /tmp/demo.md %s/" % (sh(f), sh(f.parent)), row + 0.5)):
            with self.subTest(cmd=cmd):
                subprocess.run(["bash", "-c", cmd], capture_output=True)       # really run: nothing changes
                self.assertEqual(core.file_sha256(self.brain, rel), sha)
                with mock.patch.object(core, "change_time", return_value=changed) if changed else \
                        contextlib.nullcontext():
                    self.post("Bash", command=cmd, cwd=str(self.tmp), session="lead")
                self.assertEqual(self._lead_rows(rel), [])
                self.assertEqual(core.attributed_shas(self.brain, "wk").get(rel), sha)   # still the writer's
        # as a worker, the two quoted searches are reads: nothing is held
        self._worker_live()
        for cmd in ("rg -n '>' %s" % sh(f), "grep -n '>>' %s" % sh(f)):
            with self.subTest(worker=cmd):
                self.post("Bash", command=cmd, cwd=str(self.tmp), session="wk")
                self.assertNotIn(rel, core.worker_writes(self.brain))

    def test_round14_a_worker_dry_run_holds_a_named_directory_accepted_limit(self):
        # the other direction of test_round13_a_lead_dry_run_keeps_a_worker_hold: a destination the worker names
        # holds its dirty files whatever their content, even a lead's unheld file and a dry run that copies nothing
        rel = self._other_wrote("r14l")
        self._worker_live()
        self.assertNotIn(rel, core.worker_writes(self.brain))
        self.post("Bash", command="rsync --dry-run /tmp/x.md %s/notes/" % sh(self.root), cwd=str(self.tmp), session="wk")
        self.assertIn(rel, core.worker_writes(self.brain))

    def test_round15_here_strings_and_quoted_markers_keep_the_rest_of_the_command(self):
        from lacklib import sync as sync_mod
        dest = str(self.root / "notes" / "demo.md")
        for cmd in ('grep -q "pattern" <<< "pattern" &&\ncp -p /tmp/a.md %s' % sh(dest),
                    "rg -n '<<<<<<< HEAD' /tmp/a.md || true\ncp -p /tmp/a.md %s" % sh(dest)):
            with self.subTest(cmd=cmd):
                core.release_worker_writes(self.brain, list(core.worker_writes(self.brain)))
                self._worker_live()
                rel = self._old_mtime_note("demo")                       # as cp -p leaves it, settled
                ev = self.ev("post-tool", session="wk")
                ev.command, ev.cwd = cmd, str(self.tmp)
                self.assertEqual(hooks._bash_parse_all(ev)[:2], ([dest], True))
                self.assertTrue(hooks.bash_writes(cmd))
                with mock.patch.object(core, "change_time", return_value=time.time() - 86400):   # only the parse
                    self.post("Bash", command=cmd, cwd=str(self.tmp), session="wk")
                self.assertIn(rel, core.worker_writes(self.brain))
                self.assertNotIn(rel, sync_mod._held_now(self.brain, [rel]))
                sync.sync(self.brain, session="")
                self.assertNotIn(rel, self.tracked())

    def test_round15_heredoc_forms(self):
        ev = self.ev("post-tool", session="wk")
        ev.cwd = "/w"
        for cmd, dests, complete in (
                ("cat <<'EOF' > /w/notes/x.md\nrm -rf /w/body\ncp /x /w/body2\nEOF\necho done > /w/after",
                 ["/w/notes/x.md", "/w/after"], True),               # the body is data, the destination stays
                ('cat <<"EOF" >/w/a\n> /w/body\nEOF', ["/w/a"], True),
                ("cat <<-EOF > /w/a\n\trm /w/body\n\tEOF\ncp /x /w/c", ["/w/a", "/w/c"], True),
                ("cat <<A <<B > /w/a\nrm /w/x\nA\nrm /w/y\nB\ntouch /w/c", ["/w/a", "/w/c"], True),
                ("echo '<<x' > /w/q\ntouch /w/r", ["/w/q", "/w/r"], True),
                ('echo "<<x" \\<<y > /w/q\ntouch /w/r', ["/w/q", "/w/r"], True),
                ("cat <<< '<<EOF' > /w/q\ntouch /w/r", ["/w/q", "/w/r"], True),
                ("# a comment <<EOF\ntouch /w/r", ["/w/r"], True),
                ("cat <<EOF > /w/u\nnever ends\ncp /x /w/v", ["/w/u", "/w/v"], False),   # unterminated: kept
                ("cp /tmp/in '/w/x-2>y.md'", ["/w/x-2>y.md"], True),                       # quoted digit stays
                ("cp /tmp/in /w/y.md 2>/w/err", ["/w/err", "/w/y.md"], True)):
            with self.subTest(cmd=cmd):
                ev.command = cmd
                got, ok = hooks._bash_parse_all(ev)[:2]
                self.assertEqual((sorted(got), ok), (sorted(map(gb, dests)), complete))
        self.assertEqual(hooks._strip_heredocs_full("cat <<EOF\nbody\n"), ("cat <<EOF\nbody\n", False, False))
        self.assertEqual(hooks._strip_heredocs("cat <<EOF\nbody\nEOF\nnext"), "cat <<EOF\n\nnext")

    def test_round15_an_unterminated_heredoc_reaches_the_hold_scan(self):
        self._worker_live()
        self.good_note("r15u")                                          # changed after the worker started
        self.post("Bash", command="cat <<EOF\nno end\nmytool", cwd=str(self.root / "notes"), session="wk")
        self.assertIn("notes/r15u.md", core.worker_writes(self.brain))

    def test_round15_a_future_change_time_is_refused(self):
        hooks.handle(self.brain, self.ev("session-start", session="lead"))
        self.good_note("r15f")
        with mock.patch.object(core, "change_time", return_value=time.time() + 0.5):
            self.post("Bash", command="echo x >> %s/notes/r15f.md" % sh(self.root), cwd=str(self.tmp), session="lead")
        self.assertEqual(self._lead_rows("notes/r15f.md"), [])

    R16_CASES = (
        "cat <<RUN\nHow to restore: `cp -p /tmp/a.md {d}`\nRUN",
        'echo "Restored: $(cp -v /tmp/a.md {d})"',
        'echo "Restored: `cp -v /tmp/a.md {d}`"',
        "echo Restored: `cp -v /tmp/a.md {d}`",
        'x="$(cp -v /tmp/a.md {d})"',
        "cat <<RUN\nHow: $(cp -p /tmp/a.md {d})\nRUN",
        "echo \\$'x\\' \"$(cp -v /tmp/a.md {d})\"",               # \$' opens a plain quote: the cp runs
    )

    def _parse(self, cmd, cwd="/w"):
        ev = self.ev("post-tool", session="wk")
        ev.command, ev.cwd = cmd, cwd
        return hooks._bash_parse_full(ev)

    def test_round16_hidden_substitutions_make_the_parse_incomplete(self):
        d = "/w/notes/demo.md"
        for cmd in self.R16_CASES:
            with self.subTest(cmd=cmd):
                self.assertFalse(self._parse(cmd.format(d=d))[1])
                self.assertTrue(hooks._strip_heredocs_full(cmd.format(d=d))[2])
        for cmd in ("cat <<'RUN'\nHow to restore: `cp -p /tmp/a.md {d}`\nRUN",
                    'cat <<"RUN"\nHow: $(cp -p /tmp/a.md {d})\nRUN', "cat <<\\RUN\n`cp /tmp/a.md {d}`\nRUN",
                    "cat <<R'U'N\n`cp /tmp/a.md {d}`\nRUN",
                    "echo 'Restored: $(cp -v /tmp/a.md {d})'",
                    "cat <<RUN\nHow: \\$(cp -p /tmp/a.md {d}) and \\`x\\`\nRUN",
                    'echo "escaped \\$(cp /tmp/a.md {d}) \\`x\\`"', "# `cp /tmp/a.md {d}`\ntrue",
                    'echo "plain text {d}"'):
            with self.subTest(control=cmd):
                dests, complete = self._parse(cmd.format(d=d))[:2]
                self.assertEqual((dests, complete), ([], True))
        self.assertEqual(self._parse("echo Restored: $(cp -v /tmp/a.md %s)" % d)[:2], ([gb(d)], True))
        self.assertTrue(hooks._strip_heredocs_full('echo "$((1+2))"')[2])      # $(( is flagged like $(
        # $'...' is literal to the scanner (a backslash escapes inside it); shlex itself cannot read it (incomplete)
        self.assertFalse(hooks._strip_heredocs_full("echo $'a\\' `cp /tmp/a.md %s`'" % d)[2])

    def test_round16_hidden_substitution_writes_are_held_through_sync(self):
        from lacklib import sync as sync_mod
        d = sh(self.root / "notes" / "demo.md")
        for status_ok in (True, False):
            for k in (0, 1, 3):                                       # reproductions 1, 2 and 4
                cmd = self.R16_CASES[k].format(d=d)
                with self.subTest(cmd=cmd, status=status_ok):
                    core.release_worker_writes(self.brain, list(core.worker_writes(self.brain)))
                    self._worker_live()
                    rel = self._old_mtime_note("demo")                 # as cp -p left it: old mtime, new ctime
                    if status_ok:
                        self.post("Bash", command=cmd, cwd=str(self.tmp), session="wk")
                        self.assertIn(rel, core.worker_writes(self.brain))
                    else:
                        with mock.patch.object(sync_mod, "_status", return_value=None):
                            self.post("Bash", command=cmd, cwd=str(self.tmp), session="wk")
                        self.assertIn(".", core.worker_writes(self.brain))
                    self.assertEqual(sync_mod._held_now(self.brain, [rel]), [])
                    sync.sync(self.brain, session="")
                    self.assertNotIn(rel, self.tracked())

    def test_round16_a_quoted_heredoc_runs_no_hold_scan(self):
        self._worker_live()
        rel = self._old_mtime_note("r16c")                              # unrelated, changed after the worker start
        cmd = "cat <<'RUN'\nHow to restore: `cp -p /tmp/a.md %s/notes/demo.md`\nRUN" % sh(self.root)
        with mock.patch.object(hooks, "_hold_worker_shell_writes") as scan:
            self.post("Bash", command=cmd, cwd=str(self.tmp), session="wk")
        scan.assert_not_called()
        self.post("Bash", command=cmd, cwd=str(self.tmp), session="wk")
        self.assertNotIn(rel, core.worker_writes(self.brain))

    def test_round16_heredoc_terminators_match_exactly(self):
        d = "/w/notes/demo.md"
        self.assertEqual(self._parse("cat <<'RUN'\n  RUN\ncp /tmp/a.md %s\nRUN" % d)[:2], ([], True))
        self.assertEqual(self._parse("cat <<-RUN\n\tbody\n\t\tRUN\ncp /tmp/a.md %s" % d)[:2], ([gb(d)], True))
        # <<- strips only tabs: a space-indented line does not end it (unterminated: kept, incomplete)
        self.assertEqual(self._parse("cat <<-RUN\nbody\n  RUN\ncp /tmp/a.md %s" % d)[:2], ([gb(d)], False))
        # a trailing space does not terminate either
        self.assertEqual(self._parse("cat <<RUN\nbody\nRUN \ncp /tmp/a.md %s" % d)[:2], ([gb(d)], False))
        self.assertEqual(self._parse("cat <<RUN\nbody\nRUN\ncp /tmp/a.md %s" % d)[:2], ([gb(d)], True))

    def test_round16b_many_unterminated_openers_stay_linear_and_kept(self):
        for k in (2000, 5000):
            text = "".join("cat <<Z%d ; echo\n" % j for j in range(k))
            start = time.time()
            stripped, complete, hidden = hooks._strip_heredocs_full(text)
            self.assertEqual((stripped, complete, hidden), (text, False, False))   # nothing dropped, uncertain
            self.assertFalse(self._parse(text)[1])
            self.assertLess(time.time() - start, 5)
        # a quoted C++ heredoc whose terminator has a trailing space: every `cout << endl;` line is an opener
        text = "cat <<'EOF'\n" + "  cout << endl;\n" * 3000 + "EOF \ncp /tmp/a.md /w/notes/demo.md\n"
        dests, complete = self._parse(text)[:2]
        self.assertEqual((dests, complete), ([gb("/w/notes/demo.md")], False))
        # an expanding unterminated body is still checked for a substitution (once)
        self.assertTrue(hooks._strip_heredocs_full("cat <<A\n`x`\ncat <<B\nmore\n")[2])

    def test_round16b_a_parse_crash_still_runs_the_hold_scan(self):
        self._worker_live()
        self.good_note("r16x")                                          # changed after the worker started
        with mock.patch.object(hooks, "_bash_parse_full", side_effect=RecursionError("deep")):
            self.post("Bash", command="echo hi", cwd=str(self.root / "notes"), session="wk")
        self.assertIn("notes/r16x.md", core.worker_writes(self.brain))

    def test_round16b_an_escaped_dollar_opens_a_plain_single_quote(self):
        d = "/w/notes/demo.md"
        cmd = "echo \\$'x\\' \"$(cp /tmp/a.md %s)\"" % d          # 'x\' is a plain quote: bash runs the cp
        self.assertTrue(hooks._strip_heredocs_full(cmd)[2])
        self.assertFalse(self._parse(cmd)[1])
        self.assertFalse(hooks._strip_heredocs_full("echo $'x\\' \"$(cp /tmp/a.md %s)\"'" % d)[2])   # ANSI-C

    def _r17_cases(self):
        """(cwd, command) pairs naming the brain only relatively, in text the parse cannot see."""
        top = self.root.parent                                   # the brain's parent, as $HOME is for ~/lack
        web = top / "web"
        web.mkdir(exist_ok=True)
        return [
            (top, "cat <<RUN\nHow to restore: `cp -p /tmp/a.md brain/notes/demo.md`\nRUN"),
            (top, "bash <<'RUN'\ncp -p /tmp/a.md brain/notes/demo.md\nRUN"),
            (top, "python3 <<'PY'\nfrom pathlib import Path\nPath('brain/notes/demo.md').write_text('x')\nPY"),
            (web, "bash <<'RUN'\ncp -p /tmp/a.md ../brain/notes/demo.md\nRUN"),
            (top, "cd ~/web && bash <<'RUN'\ncp -p /tmp/a.md ../brain/notes/demo.md\nRUN"),
        ]

    def test_round17_relative_brain_paths_in_unseen_text_run_the_hold_scan(self):
        from lacklib import sync as sync_mod
        with mock.patch.object(hooks, "_home", return_value=str(self.root.parent)):
            for status_ok in (True, False):
                for cwd, cmd in self._r17_cases():
                    with self.subTest(cmd=cmd, cwd=str(cwd), status=status_ok):
                        core.release_worker_writes(self.brain, list(core.worker_writes(self.brain)))
                        self._worker_live()
                        rel = self._old_mtime_note("demo")             # as cp -p left it: old mtime, new ctime
                        if status_ok:
                            self.post("Bash", command=cmd, cwd=str(cwd), session="wk")
                            if mtime_only():     # Windows: only time evidence could name it (the accepted limit)
                                self.assertNotIn(rel, core.worker_writes(self.brain))
                                continue
                            self.assertIn(rel, core.worker_writes(self.brain))
                        else:
                            with mock.patch.object(sync_mod, "_status", return_value=None):
                                self.post("Bash", command=cmd, cwd=str(cwd), session="wk")
                            self.assertIn(".", core.worker_writes(self.brain))
                        self.assertEqual(sync_mod._held_now(self.brain, [rel]), [])
                        sync.sync(self.brain, session="")
                        self.assertNotIn(rel, self.tracked())

    def test_round17_relative_controls_run_no_hold_scan(self):
        top = self.root.parent
        self._worker_live()
        rel = self._old_mtime_note("r17c")                              # would be held by any scan
        for cmd in ("cat <<'RUN'\nHow to restore: cp -p /tmp/a.md brain/notes/demo.md\nRUN",
                    "grep -rn x brain/notes"):
            with self.subTest(cmd=cmd):
                with mock.patch.object(hooks, "_hold_worker_shell_writes") as scan:
                    self.post("Bash", command=cmd, cwd=str(top), session="wk")
                scan.assert_not_called()
        self.assertNotIn(rel, core.worker_writes(self.brain))
        # an unknown program is opaque: its program word resolves to the brain directory as a possible destination
        # (the unchanged round-9 path), so `brain recall notes` from the parent scans; the engine's own CLI
        # (`lack recall`) is a known read since round 18 (test_round18_lack_read_only_subcommands_run_no_scan)
        with mock.patch.object(hooks, "_hold_worker_shell_writes") as scan:
            self.post("Bash", command="brain recall notes", cwd=str(top), session="wk")
        scan.assert_called_once()
        self.assertEqual(scan.call_args[0][3], [str(self.root)])

    def test_round17_a_scanner_failure_still_registers_the_hold(self):
        self._worker_live()
        self.good_note("r17s")                                          # changed after the worker started
        with mock.patch.object(hooks, "_strip_heredocs_full", side_effect=RuntimeError("scanner")):
            self.post("Bash", command="echo hi", cwd=str(self.root / "notes"), session="wk")
        self.assertIn("notes/r17s.md", core.worker_writes(self.brain))

    # -- round 18: every possibly-writing worker command runs the hold scan; evidence alone decides -----------------
    def _r18_cases(self):
        """(cwd, command, held on Windows too) from the brain's parent (as $HOME is for ~/lack) whose brain spelling
        the round-17 text trigger missed: option values, a cd chain, an opaque spelling and Windows separators. Only
        the last names a brain directory the parse can guess; the others leave time evidence alone (on Windows, with
        the old mtime cp -p keeps, the accepted limit)."""
        top = self.root.parent
        (top / "web" / "project").mkdir(parents=True, exist_ok=True)
        return [
            (top, "sort --output=brain/notes/demo.md /tmp/a.md", False),
            (top, "bash <<'RUN'\ncp -p --target-directory=brain/notes /tmp/demo.md\nRUN", False),
            (top, "sort -obrain/notes/demo.md /tmp/a.md", False),
            (top, "cd web && cd project && bash <<'RUN'\ncp -p /tmp/a.md ../../brain/notes/demo.md\nRUN", False),
            (top, "python3 <<'PY'\nimport shutil\nshutil.copy('/tmp/a.md', 'brain\\\\notes\\\\demo.md')\nPY", False),
            (top, "d=brain; e=notes; cp -p /tmp/a.md \"$d/$(echo $e)/demo.md\"", True),
        ]

    def test_round18_worker_write_reproductions_are_held_and_left_out_of_selection(self):
        from lacklib import sync as sync_mod
        with mock.patch.object(hooks, "_home", return_value=str(self.root.parent)):
            for status_ok in (True, False):
                for cwd, cmd, everywhere in self._r18_cases():
                    with self.subTest(cmd=cmd, status=status_ok):
                        core.release_worker_writes(self.brain, list(core.worker_writes(self.brain)))
                        self._worker_live()
                        rel = self._old_mtime_note("demo")             # as cp -p left it: old mtime, new ctime
                        if status_ok:
                            self.post("Bash", command=cmd, cwd=str(cwd), session="wk")
                            if mtime_only() and not everywhere:        # Windows: the accepted limit
                                self.assertNotIn(rel, core.worker_writes(self.brain))
                                continue
                            self.assertIn(rel, core.worker_writes(self.brain))
                        else:
                            with mock.patch.object(sync_mod, "_status", return_value=None):
                                self.post("Bash", command=cmd, cwd=str(cwd), session="wk")
                            self.assertIn(".", core.worker_writes(self.brain))
                        self.assertEqual(sync_mod._held_now(self.brain, [rel]), [])
                        sync.sync(self.brain, session="")
                        self.assertNotIn(rel, self.tracked())

    def test_round18_the_scan_runs_wherever_a_possibly_writing_worker_command_runs(self):
        self._worker_live()
        web = self.root.parent / "web"
        web.mkdir(exist_ok=True)
        for cwd, cmd in ((web, "touch x"), (self.tmp, "make build"), (self.root / "notes", "make")):
            with self.subTest(cmd=cmd):
                with mock.patch.object(hooks, "_hold_worker_shell_writes") as scan:
                    self.post("Bash", command=cmd, cwd=str(cwd), session="wk")
                scan.assert_called_once()
        with mock.patch.object(hooks, "_hold_worker_shell_writes") as scan:   # a complete read: no scan
            self.post("Bash", command="grep -rn x notes", cwd=str(self.root), session="wk")
            self.post("Bash", command="touch x", cwd=str(web), session="lead")  # not a worker: no scan
        scan.assert_not_called()

    def test_round18_a_lead_file_tool_write_is_not_held(self):
        self._worker_live()
        rel = self._lead_wrote("r18a")
        web = self.root.parent / "web"
        web.mkdir(exist_ok=True)
        self.post("Bash", command="touch x", cwd=str(web), session="wk")
        self.assertNotIn(rel, core.worker_writes(self.brain))

    def test_round18_a_lead_allowlisted_shell_write_is_not_held(self):
        hooks.handle(self.brain, self.ev("session-start", session="lead"))
        self.good_note("r18b")
        self.write_ev("notes/r18b.md", session="lead")
        self.age_trace("lead", 5)
        self._worker_live()
        p = self.root / "notes" / "r18b.md"
        p.write_text(p.read_text(encoding="utf-8").replace("d", "e", 1), encoding="utf-8")   # what sed -i did
        self.post("Bash", command="sed -i 's/d/e/' %s" % sh(p), cwd=str(self.tmp), session="lead")
        self.assertIn(("brain-bash", "notes/r18b.md"), self._lead_rows("notes/r18b.md"))
        web = self.root.parent / "web"
        web.mkdir(exist_ok=True)
        self.post("Bash", command="touch x", cwd=str(web), session="wk")
        self.assertNotIn("notes/r18b.md", core.worker_writes(self.brain))

    def test_round18_a_file_settled_before_the_worker_started_is_not_held(self):
        self.good_note("r18c")
        rel = "notes/r18c.md"
        self._worker_live()
        old = time.time() - 3600
        real = core.change_time
        web = self.root.parent / "web"
        web.mkdir(exist_ok=True)
        with mock.patch.object(core, "change_time", side_effect=lambda p: old if str(p).endswith("r18c.md")
                               else real(p)):
            self.post("Bash", command="touch x", cwd=str(web), session="wk")
        self.assertNotIn(rel, core.worker_writes(self.brain))

    def test_round18_lack_read_only_subcommands_run_no_scan(self):
        top = self.root.parent
        self._worker_live()
        rel = self._old_mtime_note("r18d")                              # would be held by any scan
        for cmd in ("lack recall notes", "lack decisions bash-guard", "lack recall --test", "lack check --fast",
                    "~/lack/engine/lack recall worker holds"):
            with self.subTest(cmd=cmd):
                self.assertEqual(self._parse(cmd, str(top))[:2], ([], True))
                with mock.patch.object(hooks, "_hold_worker_shell_writes") as scan:
                    self.post("Bash", command=cmd, cwd=str(top), session="wk")
                scan.assert_not_called()
        for cmd in ("lack recall notes", "lack decisions bash-guard"):
            self.post("Bash", command=cmd, cwd=str(top), session="wk")
        self.assertNotIn(rel, core.worker_writes(self.brain))
        # writing and unknown subcommands, redirects and hidden substitutions are parsed as before
        for cmd in ("lack sync", "lack index", "lack approve remote abc", "lack", "lack --help",
                    "lack recall x > %s/notes/r18d.md" % sh(self.root), "lack recall \"$(cp /tmp/a.md notes/x.md)\""):
            with self.subTest(writer=cmd):
                with mock.patch.object(hooks, "_hold_worker_shell_writes") as scan:
                    self.post("Bash", command=cmd, cwd=str(top), session="wk")
                scan.assert_called_once()

    def test_round18_the_documented_consequence_a_lead_opaque_shell_write_is_held_until_taken_over(self):
        from lacklib import sync as sync_mod
        hooks.handle(self.brain, self.ev("session-start", session="lead"))
        self._worker_live()
        rel = "notes/r18e.md"
        self.write(rel, note_text("r18e"))                               # what the lead's python3 -c wrote
        self.post("Bash", command="python3 -c \"open('%s/%s','w').write('x')\"" % (fs(self.root), rel),
                  cwd=str(self.tmp), session="lead")
        web = self.root.parent / "web"
        web.mkdir(exist_ok=True)
        self.post("Bash", command="touch x", cwd=str(web), session="wk")
        self.assertIn(rel, core.worker_writes(self.brain))
        self.assertEqual(sync_mod._held_now(self.brain, [rel]), [])
        self.write_ev(rel, session="lead")                              # the lead takes it over with a file tool
        self.assertEqual(sync_mod._held_now(self.brain, [rel]), [rel])

    def test_round18_status_is_retried_once_before_the_whole_brain_hold(self):
        from lacklib import sync as sync_mod
        self._worker_live()
        real = sync_mod._status
        calls = []

        def flaky(brain, **_kw):
            calls.append(1)
            return None if len(calls) == 1 else real(brain)
        web = self.root.parent / "web"
        web.mkdir(exist_ok=True)
        with mock.patch.object(sync_mod, "_status", side_effect=flaky), \
                mock.patch.object(hooks, "STATUS_RETRY_PAUSE", 0.05), mock.patch.object(hooks, "_retry_sleep") as nap:
            self.post("Bash", command="touch x", cwd=str(web), session="wk")
        nap.assert_called_once_with(0.05)              # the retry pause's own seam: subprocess polling cannot reach it
        self.assertNotIn(".", core.worker_writes(self.brain))
        calls.clear()
        with mock.patch.object(sync_mod, "_status", return_value=None) as st:
            self.post("Bash", command="touch x", cwd=str(web), session="wk")
        self.assertEqual(st.call_count, 2)
        self.assertIn(".", core.worker_writes(self.brain))


    def test_round18_a_held_unchanged_file_gets_no_new_record_per_command(self):
        self._worker_live()
        rel = self._old_mtime_note("r18r")
        web = self.root.parent / "web"
        web.mkdir(exist_ok=True)

        def records():
            return [h for h in core.worker_holds(self.brain) if h.path == rel]
        real, now = core.change_time, time.time()

        def changed_at(t):                                              # POSIX semantics on both hosts
            return contextlib.ExitStack() if t is None else mock.patch.object(
                core, "change_time", side_effect=lambda p: t if str(p).endswith("r18r.md") else real(p))
        with mock.patch.object(core, "_NT", False):
            with changed_at(now):                                       # what the inode change time says
                self.post("Bash", command="touch x", cwd=str(web), session="wk")
            self.assertEqual(len(records()), 1)
            with changed_at(now - 120):                                 # the change came well before the record
                for _ in range(3):
                    self.post("Bash", command="touch x", cwd=str(web), session="wk")
            self.assertEqual(len(records()), 1)
            (self.root / rel).write_text("changed again\n", encoding="utf-8")   # a later change: a new record
            with changed_at(time.time() + 1):
                self.post("Bash", command="touch x", cwd=str(web), session="wk")
        self.assertEqual(len(records()), 2)
        self.assertIn(rel, core.worker_writes(self.brain))

    # -- round 19: deletions, takeovers, Windows dedupe, session-less workers, the status budget -------------------
    def _committed(self, *names):
        for n in names:
            self.good_note(n)
        git(self.root, "add", "--", "notes")
        git(self.root, "commit", "-qm", "notes")
        return ["notes/%s.md" % n for n in names]

    def _web(self):
        web = self.root.parent / "web"
        web.mkdir(exist_ok=True)
        return web

    def _records(self, rel):
        return [h for h in core.worker_holds(self.brain) if h.path == rel]

    def test_round19_a_taken_over_deletion_is_not_held_again(self):
        from lacklib import sync as sync_mod
        (rel,) = self._committed("r19a")
        self._worker_live()
        os.remove(self.root / rel)
        self.post("Bash", command="rm %s" % sh(self.root / rel), cwd=str(self.tmp), session="wk")
        self.assertIn(rel, core.worker_writes(self.brain))
        hooks.handle(self.brain, self.ev("session-start", session="lead"))
        self.assertTrue(core.take_over(self.brain, "lead", rel))     # records "absent"
        self.assertEqual(sync_mod._held_now(self.brain, [rel]), [rel])
        for _ in range(5):
            self.post("Bash", command="touch x", cwd=str(self._web()), session="wk")
        self.assertEqual(self._records(rel), [])
        self.assertEqual(sync_mod._held_now(self.brain, [rel]), [rel])
        sync.sync(self.brain, session="")
        self.assertNotIn(rel, self.tracked())                          # the deletion was committed

    def test_round19_held_deletions_get_one_record_each(self):
        rels = self._committed(*["r19d%02d" % i for i in range(20)])
        self._worker_live()
        for rel in rels:
            os.remove(self.root / rel)                                  # unexplained: no evidence, no takeover
        time.sleep(2.1)                                                 # records land whole seconds after the unlinks
        web = self._web()
        with mock.patch.object(core, "_NT", False):    # POSIX semantics on both hosts; Windows: the test below
            for _ in range(40):
                self.post("Bash", command="touch x", cwd=str(web), session="wk")
        self.assertEqual(sum(len(self._records(r)) for r in rels), 20)
        self.assertTrue(all(r in core.worker_writes(self.brain) for r in rels))   # and each stays held

    def test_round19_on_windows_deletions_are_never_deduped(self):
        (rel,) = self._committed("r19w")
        self._worker_live()
        os.remove(self.root / rel)
        time.sleep(1.1)
        with mock.patch.object(core, "_NT", True):
            for _ in range(3):
                self.post("Bash", command="touch x", cwd=str(self._web()), session="wk")
        self.assertEqual(len(self._records(rel)), 3)

    def test_round19_a_rename_whose_sides_were_taken_over_is_selected_whole(self):
        from lacklib import sync as sync_mod
        (a,) = self._committed("r19ra")
        b = "notes/r19rb.md"
        self._worker_live()
        os.rename(self.root / a, self.root / b)
        self.post("Bash", command="mv %s %s" % (sh(self.root / a), sh(self.root / b)), cwd=str(self.tmp), session="wk")
        self.assertTrue({a, b} <= set(core.worker_writes(self.brain)))
        hooks.handle(self.brain, self.ev("session-start", session="lead"))
        self.write_ev(b, session="lead")                               # the new side, through a file tool
        self.assertTrue(core.take_over(self.brain, "lead", a))         # the deleted side
        self.post("Bash", command="touch x", cwd=str(self._web()), session="wk")
        self.assertEqual(sync_mod._held_now(self.brain, [a, b]), [a, b])
        res = sync.sync(self.brain, session="lead")                    # the lead's sync commits its takeovers
        self.assertTrue({a, b} <= set(res.committed), res)
        self.assertNotIn(a, self.tracked())
        self.assertIn(b, self.tracked())

    def test_round19_a_lead_rm_during_the_worker_is_not_held(self):
        rel, rel2 = self._committed("r19l", "r19m")
        self._worker_live()
        hooks.handle(self.brain, self.ev("session-start", session="lead"))
        os.remove(self.root / rel)
        self.post("Bash", command="rm %s" % sh(self.root / rel), cwd=str(self.tmp), session="lead")
        self.assertIn(rel, [v for _, k, v in core.read_trace(self.brain, "lead") if k == "gone"])
        self.post("Bash", command="touch x", cwd=str(self._web()), session="wk")
        self.assertNotIn(rel, core.worker_writes(self.brain))
        # newer evidence by this worker, or no evidence at all, keeps a deletion held
        os.remove(self.root / rel2)
        self.post("Bash", command="touch x", cwd=str(self._web()), session="wk")
        self.assertIn(rel2, core.worker_writes(self.brain))

    def test_round19_deletion_attribution_rules(self):
        # round 20: only "gone" (a confirmed absence) is deletion evidence; "unsha" (unreadable, or a legacy trace)
        # still ends earlier content evidence but attributes no deletion
        newest = {"notes/a.md": (10, {"lead": ("gone", "")}),
                  "notes/b.md": (10, {"lead": ("gone", ""), "wk": ("gone", "")}),
                  "notes/c.md": (10, {"lead": ("gone", ""), "x": ("sha", "f" * 64)}),
                  "notes/d.md": (12, {"lead": ("sha", "f" * 64)}),
                  "notes": (11, {"lead": ("gone", "")}),
                  "skills/e.md": (9, {"lead": ("sha", "f" * 64)}),
                  "skills": (8, {"lead": ("gone", "")})}
        ev = ("wk", newest)
        self.assertTrue(core.deletion_attributed(ev, "notes/a.md"))     # newer directory invalidation too
        self.assertTrue(core.deletion_attributed(ev, "notes/b.md"))     # the directory's (11) is newest
        self.assertTrue(core.deletion_attributed(ev, "notes/z/q.md"))   # beneath an invalidated directory
        self.assertFalse(core.deletion_attributed(ev, "notes/d.md"))    # a newer sha: not a deletion
        self.assertFalse(core.deletion_attributed(ev, "skills/e.md"))   # sha newer than the directory's unsha
        self.assertFalse(core.deletion_attributed(ev, "rules/x.md"))    # no evidence
        self.assertFalse(core.deletion_attributed(("lead", newest), "notes/a.md"))   # this session's own
        self.assertFalse(core.deletion_attributed(("wk", {"notes/b.md": newest["notes/b.md"]}), "notes/b.md"))
        self.assertFalse(core.deletion_attributed(("wk", {"notes/c.md": newest["notes/c.md"]}), "notes/c.md"))
        unsha = {"notes/u.md": (10, {"lead": ("unsha", "")}), "rules": (11, {"lead": ("unsha", "")}),
                 "notes/m.md": (10, {"lead": ("gone", ""), "x": ("unsha", "")}),
                 "skills": (12, {"lead": ("unsha", "")}), "skills/g.md": (11, {"lead": ("gone", "")})}
        self.assertFalse(core.deletion_attributed(("wk", unsha), "notes/u.md"))    # unreadable or legacy: held
        self.assertFalse(core.deletion_attributed(("wk", unsha), "rules/x.md"))    # an unsha directory: none either
        self.assertFalse(core.deletion_attributed(("wk", unsha), "notes/m.md"))    # gone and unsha disagree
        self.assertFalse(core.deletion_attributed(("wk", unsha), "skills/g.md"))   # a newer unsha above the gone

    # -- round 20: "gone" (a confirmed absence) is the only deletion evidence; "unsha" (unreadable) is none ----------
    def _lead_edit(self, name, unreadable):
        """A committed note; a live worker; the lead edits it through a file tool. With unreadable, reading the file
        back raises PermissionError (the write itself succeeded). Returns rel and the lead's evidence kinds for it."""
        (rel,) = self._committed(name)
        self._worker_live()
        hooks.handle(self.brain, self.ev("session-start", session="lead"))
        self.write(rel, note_text(name, desc="lead edit"))
        real_open = open

        def guarded(path, mode="r", *a, **kw):
            if unreadable and "b" in mode and str(path).endswith(name + ".md"):
                raise PermissionError(13, "Permission denied", str(path))
            return real_open(path, mode, *a, **kw)
        with mock.patch.object(core, "open", guarded, create=True):
            self.write_ev(rel, session="lead")
        kinds = [k for _, k, v in core.read_trace(self.brain, "lead") if v.split(" ")[-1] == rel]
        return rel, kinds

    def _worker_python_delete(self, rel):
        os.remove(self.root / rel)                                      # what the python3 -c below did
        self.post("Bash", command="python3 -c \"import os; os.remove('%s')\"" % fs(self.root / rel),
                  cwd=str(self._web()), session="wk")

    def test_round20_an_unreadable_read_back_is_no_lead_deletion(self):
        from lacklib import sync as sync_mod
        rel, kinds = self._lead_edit("r20u", unreadable=True)
        self.assertEqual(kinds[-2:], ["write", "unsha"])
        self._worker_python_delete(rel)
        self.assertIn(rel, core.worker_writes(self.brain))              # held: the deletion stays the worker's
        self.assertEqual(sync_mod._held_now(self.brain, [rel]), [])
        sync.sync(self.brain, session="lead")
        self.assertIn(rel, self.tracked())                              # and the lead's sync does not select it

    def test_round20_a_readable_read_back_keeps_a_lead_deletion_unheld(self):
        from lacklib import sync as sync_mod
        rel, kinds = self._lead_edit("r20r", unreadable=False)
        self.assertEqual(kinds[-2:], ["write", "sha"])
        os.remove(self.root / rel)
        self.post("Bash", command="rm %s" % sh(self.root / rel), cwd=str(self.tmp), session="lead")
        self.assertIn(("gone", rel), [(k, v) for _, k, v in core.read_trace(self.brain, "lead")])
        self.post("Bash", command="touch x", cwd=str(self._web()), session="wk")
        self.assertNotIn(rel, core.worker_writes(self.brain))           # the lead's confirmed deletion: not held
        self.assertEqual(sync_mod._held_now(self.brain, [rel]), [rel])
        sync.sync(self.brain, session="lead")
        self.assertNotIn(rel, self.tracked())

    def test_round20_a_worker_deletion_after_a_readable_lead_write_is_held(self):
        rel, kinds = self._lead_edit("r20w", unreadable=False)
        self.assertEqual(kinds[-2:], ["write", "sha"])
        self._worker_python_delete(rel)                                 # the lead's sha is no deletion evidence
        self.assertIn(rel, core.worker_writes(self.brain))

    def test_round20_a_legacy_unsha_trace_is_no_deletion_evidence(self):
        from lacklib import sync as sync_mod
        (rel,) = self._committed("r20l")
        self._worker_live()
        hooks.handle(self.brain, self.ev("session-start", session="lead"))
        core.trace(self.brain, "lead", "unsha", rel)                    # as rounds 11-19 recorded any absence
        os.remove(self.root / rel)
        self.post("Bash", command="touch x", cwd=str(self._web()), session="wk")
        self.assertIn(rel, core.worker_writes(self.brain))
        self.assertEqual(sync_mod._held_now(self.brain, [rel]), [])
        sync.sync(self.brain, session="lead")
        self.assertIn(rel, self.tracked())

    def test_round20_a_directory_gone_covers_the_paths_beneath_it(self):
        from lacklib import sync as sync_mod
        d = self.root / "notes" / "r20dir"
        d.mkdir(parents=True)
        for n in ("a", "b"):
            (d / ("%s.md" % n)).write_text(note_text(n), encoding="utf-8")
        git(self.root, "add", "--", "notes")
        git(self.root, "commit", "-qm", "dir")
        rels = ["notes/r20dir/a.md", "notes/r20dir/b.md"]
        self._worker_live()
        hooks.handle(self.brain, self.ev("session-start", session="lead"))
        shutil.rmtree(d)
        self.post("Bash", command="rm -r %s" % sh(d), cwd=str(self.tmp), session="lead")
        self.assertIn(("gone", "notes/r20dir"), [(k, v) for _, k, v in core.read_trace(self.brain, "lead")])
        self.post("Bash", command="touch x", cwd=str(self._web()), session="wk")
        held = core.worker_writes(self.brain)
        self.assertFalse(any(r in held for r in rels), held)
        self.assertEqual(sync_mod._held_now(self.brain, rels), rels)
        sync.sync(self.brain, session="lead")
        self.assertFalse(any(r in self.tracked() for r in rels))
        # the same directory as an unsha row (unreadable or legacy) attributes nothing: both stay held
        evidence = ("wk", {"notes/r20dir": (int(time.time()), {"lead": ("unsha", "")})})
        self.assertFalse(any(core.deletion_attributed(evidence, r) for r in rels))
        self.assertTrue(all(core.deletion_attributed(("wk", {"notes/r20dir": (1, {"lead": ("gone", "")})}), r)
                            for r in rels))

    def test_round19_a_takeover_outlives_the_lead_session(self):
        from lacklib import sync as sync_mod
        self._worker_live()
        rel = self._old_mtime_note("r19t")
        self.post("Bash", command="touch %s" % sh(self.root / rel), cwd=str(self.tmp), session="wk")
        self.assertIn(rel, core.worker_writes(self.brain))
        hooks.handle(self.brain, self.ev("session-start", session="lead"))
        self.write_ev(rel, session="lead")                             # takeover (and a sha row)
        (core._sessions_dir(self.brain) / "lead.tsv").unlink()        # the lead session is gone
        self.assertNotIn(rel, core.attributed_shas(self.brain, "wk"))
        for _ in range(3):
            self.post("Bash", command="touch x", cwd=str(self._web()), session="wk")
        self.assertNotIn(rel, core.worker_writes(self.brain))
        self.assertEqual(sync_mod._held_now(self.brain, [rel]), [rel])
        # a resolved destination the worker names is still held, and a changed takeover stays held
        self.post("Bash", command="touch %s" % sh(self.root / rel), cwd=str(self.tmp), session="wk")
        self.assertIn(rel, core.worker_writes(self.brain))

    def _resolved_rewrite_after_a_clean_snapshot(self, nt):
        """A worker hold R exists and sync has read it; the worker then copies a file with an old mtime to the same
        resolved destination; sync releases R by the ids it read. The new write must stay held."""
        from lacklib import sync as sync_mod
        (rel,) = self._committed("r19n")
        self._worker_live()
        core.record_worker_write(self.brain, "wk", rel)
        ids = {h.id for h in core.worker_holds(self.brain)}             # what sync read before its snapshot
        src = self.tmp / "r19n-src.md"
        src.write_text("worker text\n", encoding="utf-8")
        old = time.time() - 3600
        os.utime(src, (old, old))
        shutil.copy2(src, self.root / rel)
        real, fresh = core.change_time, time.time()             # POSIX: the copy's inode change time is now
        with mock.patch.object(core, "_NT", nt), mock.patch.object(
                core, "change_time",
                side_effect=lambda p: (old if nt else fresh) if str(p).endswith("r19n.md") else real(p)):
            self.post("Bash", command="cp -p %s %s" % (sh(src), sh(self.root / rel)), cwd=str(self.tmp), session="wk")
        self.assertEqual(len(self._records(rel)), 2)
        core.release_worker_writes(self.brain, [rel], ids=ids)
        self.assertIn(rel, core.worker_writes(self.brain))
        self.assertEqual(sync_mod._held_now(self.brain, [rel]), [])

    def test_round19_windows_never_dedupes_a_named_destination(self):
        self._resolved_rewrite_after_a_clean_snapshot(nt=True)

    def test_round19_posix_named_destination_after_a_clean_snapshot(self):
        self._resolved_rewrite_after_a_clean_snapshot(nt=False)

    def _time_evidence_scan(self, name, recorded):
        """Windows semantics on both hosts: a dirty note whose change time (mocked) is after the worker's start and,
        when recorded, at least 1 s before an existing hold record of it; the worker runs an unrelated command."""
        self._worker_live()
        self.age_trace("wk", 60)                                        # the worker started a minute ago
        rel = "notes/%s.md" % name
        self.good_note(name)
        changed = time.time() - 30                                      # after the start, before the record
        if recorded:
            core.record_worker_write(self.brain, "wk", rel)             # ts now: >= changed + 1
        real = core.change_time
        with mock.patch.object(core, "_NT", True), mock.patch.object(
                core, "change_time", side_effect=lambda p: changed if str(p).endswith(name + ".md") else real(p)):
            self.post("Bash", command="touch x", cwd=str(self._web()), session="wk")
        return rel

    def test_round19_on_windows_time_evidence_holds_are_still_deduped(self):
        rel = self._time_evidence_scan("r19v", recorded=True)
        self.assertEqual(len(self._records(rel)), 1)                    # reached hold(): deduped, no new record

    def test_round20_on_windows_time_evidence_without_a_record_is_held(self):
        rel = self._time_evidence_scan("r20v", recorded=False)          # control: the same scan holds it
        self.assertEqual(len(self._records(rel)), 1)
        self.assertIn(rel, core.worker_writes(self.brain))

    def test_round19_a_worker_without_a_session_id_is_held(self):
        from lacklib import sync as sync_mod
        self.good_note("base")
        git(self.root, "add", "--", "notes")
        git(self.root, "commit", "-qm", "base")
        src = self.tmp / "r19s.md"
        src.write_text(note_text("r19s"), encoding="utf-8")
        old = time.time() - 3600
        os.utime(src, (old, old))
        rel = "notes/r19s.md"
        shutil.copy2(src, self.root / rel)
        with mock.patch.dict(os.environ, {"LACK_WORKER": "1"}):
            self.post("Bash", command="cp -p %s %s" % (sh(src), sh(self.root / rel)), cwd=str(self.tmp), session="")
        self.assertEqual(core.worker_writes(self.brain).get(rel, ("", 0))[0], "?")
        self.assertEqual(sync_mod._held_now(self.brain, [rel]), [])
        sync.sync(self.brain, session="")
        self.assertNotIn(rel, self.tracked())

    def test_round20_status_retries_only_a_fast_failure(self):
        from lacklib import sync as sync_mod
        self._worker_live()
        web = self._web()
        calls = []

        def failing(brain, timeout=30, report=None):                    # an exit code or a diagnostic, at once
            calls.append(timeout)
            if report is not None:
                report["timed_out"] = False
            return None

        def stalled(brain, timeout=30, report=None):
            # git was killed at the timeout: reported explicitly, and returned at once, so the decision cannot
            # depend on the clock (round 22b: Windows' clock made a slept stall look shorter than the timeout)
            calls.append(timeout)
            if report is not None:
                report["timed_out"] = True
            return None
        tight = (mock.patch.object(hooks, "STATUS_FIRST_TIMEOUT", 0.2), mock.patch.object(hooks, "STATUS_BUDGET", 0.5),
                 mock.patch.object(hooks, "STATUS_RETRY_PAUSE", 0.05))
        # a fast failure: one retry within what is left of the budget, then the "." hold
        with contextlib.ExitStack() as stack:
            for c in tight:
                stack.enter_context(c)
            stack.enter_context(mock.patch.object(sync_mod, "_status", side_effect=failing))
            self.post("Bash", command="touch x", cwd=str(web), session="wk")
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0], 0.2)
        self.assertTrue(0.1 < calls[1] <= 0.5 - 0.05 + 0.01, calls)
        self.assertIn(".", core.worker_writes(self.brain))
        # a timeout: git is stalled, no retry, straight to the "." hold
        calls.clear()
        core.release_worker_writes(self.brain, ["."])
        with contextlib.ExitStack() as stack:
            for c in tight:
                stack.enter_context(c)
            stack.enter_context(mock.patch.object(sync_mod, "_status", side_effect=stalled))
            t0 = time.monotonic()
            self.post("Bash", command="touch x", cwd=str(web), session="wk")
            spent = time.monotonic() - t0
        self.assertEqual(calls, [0.2])
        self.assertLess(spent, 0.2 + 0.5)
        self.assertIn(".", core.worker_writes(self.brain))
        # a fast failure, then a listing: the retry's listing is used and nothing is held wholesale
        calls.clear()
        core.release_worker_writes(self.brain, ["."])
        answers = [None, []]
        with mock.patch.object(sync_mod, "_status", side_effect=lambda brain, timeout=30, report=None: answers.pop(0)):
            self.post("Bash", command="touch x", cwd=str(web), session="wk")
        self.assertEqual(answers, [])
        self.assertNotIn(".", core.worker_writes(self.brain))

    def test_round22b_a_git_timeout_is_reported_explicitly(self):
        import subprocess as sp
        from lacklib import sync as sync_mod

        class Stuck:                                                    # git that never answers before the timeout
            returncode = None

            def __init__(self, *_a, **_kw):
                self.n = 0

            def communicate(self, input=None, timeout=None):
                self.n += 1
                if self.n == 1:
                    raise sp.TimeoutExpired("git", timeout)
                return "", ""
        report = {}
        with mock.patch.object(sp, "Popen", Stuck), mock.patch.object(core, "_kill_tree") as kill:
            self.assertEqual(self.brain.git("status", timeout=0.01)[0], core.GIT_TIMEOUT_RC)
            self.assertIsNone(sync_mod._status(self.brain, timeout=0.01, report=report))
        self.assertTrue(kill.called)
        self.assertEqual(report, {"timed_out": True})
        # a failure without a timeout (not a repository) and a good listing both report no timeout
        bare = core.Brain(self.tmp / "home", host="testhost")
        report = {}
        self.assertIsNone(core.git_status(bare, report=report))
        self.assertEqual(report, {"timed_out": False})
        report = {}
        self.assertIsNotNone(sync_mod._status(self.brain, report=report))
        self.assertEqual(report, {"timed_out": False})
        self.assertIsNotNone(sync_mod._status(self.brain))                 # the old contract: no report needed

    def test_round22b_only_a_failure_without_a_timeout_is_retried(self):
        from lacklib import sync as sync_mod
        self._worker_live()
        web = self._web()
        for timed_out, want_calls in ((False, 2), (True, 1)):
            calls = []

            def status(brain, timeout=30, report=None):
                calls.append(timeout)
                if report is not None:
                    report["timed_out"] = timed_out
                return None
            core.release_worker_writes(self.brain, ["."])
            with mock.patch.object(sync_mod, "_status", side_effect=status):
                self.post("Bash", command="touch x", cwd=str(web), session="wk")
            self.assertEqual(len(calls), want_calls, timed_out)
            self.assertIn(".", core.worker_writes(self.brain))

    # ---------------------------------------------------------------- round 21

    @staticmethod
    def _win_os(semantics):
        """A stand-in `os` for hooks: name "nt", path ntpath, with ntpath.isabs as Python 3.12 or 3.13+ has it
        (3.13+: `/x`, `\\x` and `/c/...` are not absolute), whatever Python runs the test."""
        import ntpath
        import types

        def isabs_312(s):
            s = str(s).replace("/", "\\")
            return s.startswith("\\") or s[1:3] == ":\\"

        def isabs_313(s):
            s = str(s)[:3].replace("/", "\\")
            return s[1:3] == ":\\" or s.startswith("\\\\")

        path = types.SimpleNamespace(**{k: getattr(ntpath, k) for k in dir(ntpath) if not k.startswith("__")})
        path.isabs = {"3.12": isabs_312, "3.13": isabs_313}[semantics]
        fake = types.SimpleNamespace(**{k: getattr(os, k) for k in dir(os) if not k.startswith("__")})
        fake.name, fake.path, fake.sep = "nt", path, "\\"
        return fake

    def test_round21_the_windows_stand_in_has_both_isabs_semantics(self):
        self.assertTrue(self._win_os("3.12").path.isabs("/c/Users/name/lack"))
        self.assertFalse(self._win_os("3.13").path.isabs("/c/Users/name/lack"))
        self.assertFalse(self._win_os("3.13").path.isabs("\\x"))
        for sem in ("3.12", "3.13"):
            self.assertTrue(self._win_os(sem).path.isabs("C:/Users/name/lack"))
            self.assertTrue(self._win_os(sem).path.isabs("\\\\server\\share\\x"))
            self.assertFalse(self._win_os(sem).path.isabs("notes/a.md"))

    def test_round21_git_bash_paths_stay_absolute_on_python_313(self):
        for sem in ("3.12", "3.13"):
            with self.subTest(semantics=sem), mock.patch.object(hooks, "os", self._win_os(sem)):
                for p in ("/c/Users/name/lack/notes/a.md", "/x", "\\x", "C:/Users/name/lack", "C:\\Users\\name"):
                    self.assertTrue(hooks._is_abs(p), p)
                self.assertFalse(hooks._is_abs("notes/a.md"))
                ev = self.ev("post-tool", session="wk", cwd="C:\\Users\\name\\web",
                             file_path="/c/Users/name/lack/notes/a.md")
                self.assertEqual(hooks._event_path(ev), "/c/Users/name/lack/notes/a.md")   # as 3.12 always gave
                ev.file_path = "notes/a.md"
                self.assertEqual(hooks._event_path(ev), "C:\\Users\\name\\web\\notes/a.md")
                cmd = "cat <<RUN\n`cp -p /tmp/a.md /c/Users/name/lack/notes/demo.md`\nRUN"
                dests, complete, _s, possible, _p = self._parse(cmd, cwd="C:\\Users\\name\\web")
                self.assertFalse(complete)
                self.assertIn("C:\\Users\\name\\lack\\notes", possible)   # `demo.md\`` gives its directory

    def test_round21_loose_path_collection_is_linear(self):
        n = 9000
        body = "\n".join("/w/p/%d.md" % i for i in range(n))
        cmd = "cat <<RUN\n%s\n`cp -p /tmp/a.md /w/notes/x.md`\nRUN" % body
        best, possible = None, []
        for _ in range(3):
            t = time.perf_counter()
            _d, complete, _s, possible, _p = self._parse(cmd)
            took = time.perf_counter() - t
            best = took if best is None else min(best, took)
        self.assertFalse(complete)
        self.assertLess(best, 0.2)
        want = [gb("/w/p/%d.md" % i) for i in range(n)]
        wanted = set(want)
        got = [p for p in possible if p in wanted]
        self.assertEqual(got, want)                                   # every path once, in text order
        self.assertEqual(len(possible), len(set(possible)))
        self.assertIn(gb("/w/notes"), possible)                     # `x.md\`` gives its directory

    def test_round21_quoted_words_stay_whole_in_the_loose_scan(self):
        cmd = "cat <<RUN\nHow: `cp -p /tmp/a.md {d}`\nRUN"
        posix = "/w/Full Name/lack/notes/demo.md"
        for q in ("'%s'", '"%s"'):
            with self.subTest(quote=q):
                possible = self._parse(cmd.format(d=q % posix))[3]
                self.assertIn(gb(posix), possible)
        for sem in ("3.12", "3.13"):
            with mock.patch.object(hooks, "os", self._win_os(sem)):
                for d in ("'/c/Users/Full Name/lack/notes/demo.md'", "'C:/Users/Full Name/lack/notes/demo.md'",
                          '"/c/Users/Full Name/lack/notes/demo.md"'):
                    with self.subTest(semantics=sem, d=d):
                        possible = self._parse(cmd.format(d=d), cwd="C:\\Users\\name\\web")[3]
                        self.assertIn("C:\\Users\\Full Name\\lack\\notes\\demo.md", possible)
        # an apostrophe in prose pairs with nothing useful and adds no path
        self.assertNotIn("don", " ".join(self._parse("cat <<RUN\ndon't `cp x /w/a.md` it's\nRUN")[3]))

    def test_round21_a_quoted_destination_with_a_space_is_held_on_windows_timestamps(self):
        from lacklib import sync as sync_mod
        rel = "notes/Full Name/demo.md"
        self._worker_live()
        self.write(rel, note_text("demo"))
        self.settle(rel)                                              # cp -p: an old mtime, no time evidence on NT
        cmd = "cat <<RUN\nHow to restore: `cp -p /tmp/a.md %s`\nRUN" % sh(self.root / "notes" / "Full Name" / "demo.md")
        with mock.patch.object(core, "_NT", True):
            self.post("Bash", command=cmd, cwd=str(self.tmp), session="wk")
        self.assertIn(rel, core.worker_writes(self.brain))
        self.assertEqual(sync_mod._held_now(self.brain, [rel]), [])



    # ---------------------------------------------------------------- round 22

    R22_CASES = (
        'echo "Restore: $(cp -p /tmp/a.md \'{d}\')"',                          # a quoted path inside the other quote
        "cat <<RUN\nDon't forget: `cp -p /tmp/a.md '{d}'`\nRUN",            # a stray apostrophe before it
        "cat <<RUN\nSay 'run `cp -p /tmp/a.md \"{d}\"` now'\nRUN",         # double quotes inside single quotes
        "cat <<RUN\nIt's `cp -p /tmp/a.md \"{d}\"` and 'x' \"y\" '{d}'\nRUN",
    )

    def test_round22_quoted_paths_are_found_whatever_quotes_surround_them(self):
        posix = "/w/Full Name/lack/notes/demo.md"
        for cmd in self.R22_CASES:
            with self.subTest(cmd=cmd):
                dests, complete, _s, possible, _p = self._parse(cmd.format(d=posix))
                self.assertFalse(complete)
                self.assertIn(gb(posix), possible)
        for sem in ("3.12", "3.13"):
            with mock.patch.object(hooks, "os", self._win_os(sem)):
                for d in ("/c/Users/Full Name/lack/notes/demo.md", "C:/Users/Full Name/lack/notes/demo.md"):
                    for cmd in self.R22_CASES:
                        with self.subTest(semantics=sem, cmd=cmd, d=d):
                            possible = self._parse(cmd.format(d=d), cwd="C:\\Users\\name\\web")[3]
                            self.assertIn("C:\\Users\\Full Name\\lack\\notes\\demo.md", possible)

    def test_round22_the_quoted_scan_is_one_pass_per_quote_kind(self):
        got = list(hooks._loose_quoted("x 'a' \"b 'c' d\" 'e\ny \"f\""))
        # single quotes: every segment between two consecutive ones, both parities; then double quotes
        self.assertEqual(got, ["a", " \"b ", "c", " d\" ", "b 'c' d", "f"])

    def test_round22_quoted_destinations_are_held_on_windows_timestamps(self):
        from lacklib import sync as sync_mod
        rel = "notes/Full Name/demo.md"
        d = fs(self.root / "notes" / "Full Name" / "demo.md")
        assert "'" not in d and '"' not in d, d
        for cmd in self.R22_CASES:
            with self.subTest(cmd=cmd):
                core.release_worker_writes(self.brain, list(core.worker_writes(self.brain)))
                self._worker_live()
                self.write(rel, note_text("demo"))
                self.settle(rel)                                       # cp -p: an old mtime, no time evidence on NT
                with mock.patch.object(core, "_NT", True):
                    self.post("Bash", command=cmd.format(d=d), cwd=str(self.tmp), session="wk")
                self.assertIn(rel, core.worker_writes(self.brain))
                self.assertEqual(sync_mod._held_now(self.brain, [rel]), [])

class StatusRetryPause(unittest.TestCase):
    def test_round18_the_retry_pause_is_short(self):
        self.assertTrue(0 < hooks.STATUS_RETRY_PAUSE <= 0.3)

    def test_round19_the_status_budget_fits_every_adapter_deadline(self):
        # Codex waits 14 s for the post-tool engine, Claude's post-tool hook 15 s, Antigravity's 25 s. At most one
        # git call is killed (a timeout is never retried), and its cleanup differs per platform.
        self.assertLessEqual(hooks.STATUS_FIRST_TIMEOUT, hooks.STATUS_BUDGET)
        self.assertEqual(hooks.ADAPTER_POST_TOOL_DEADLINE, 14)
        self.assertEqual(hooks.status_worst_case("posix"), 4.0 + 2.0)      # budget + communicate
        self.assertEqual(hooks.status_worst_case("nt"), 4.0 + 5.0 + 2.0)   # budget + taskkill + communicate
        for platform in ("posix", "nt"):
            self.assertLess(hooks.status_worst_case(platform), hooks.ADAPTER_POST_TOOL_DEADLINE, platform)
        # the cleanup figures are core's own: taskkill's wait and the collecting communicate()
        src = Path(core.__file__).read_text(encoding="utf-8")
        self.assertIn('"/PID", str(proc.pid)], capture_output=True, timeout=5)', src)
        self.assertIn("proc.communicate(timeout=2)", src)
        self.assertEqual(hooks.STATUS_KILL_CLEANUP, {"posix": 2.0, "nt": 5.0 + 2.0})
        from lacklib import core as core_mod
        import inspect
        self.assertEqual(inspect.signature(core_mod.git_status).parameters["timeout"].default, 30)
