import os
import tempfile
import time
import unittest
from pathlib import Path

from lacklib import core, usage

DAY = 86400


def make_brain(td):
    return core.Brain(Path(td), host="vps")


def write_note(brain, rel, age_days=0):
    p = brain.abs(rel)
    p.parent.mkdir(parents=True, exist_ok=True)
    stem = Path(rel).stem
    p.write_text("---\nname: %s\ndescription: d\nmetadata:\n  type: project\n---\nbody\n" % stem, encoding="utf-8")
    t = time.time() - age_days * DAY
    os.utime(str(p), (t, t))


def write_rows(brain, rows):
    brain.ensure_local()
    with open(brain.local / "usage.tsv", "w", encoding="utf-8", newline="\n") as f:
        for epoch, kind, target in rows:
            f.write("%d\ts1\t%s\t%s\n" % (epoch, kind, target))


class UsageTests(unittest.TestCase):
    def test_log_appends_and_sanitizes(self):
        with tempfile.TemporaryDirectory() as td:
            b = make_brain(td)
            usage.log(b, "s1", "read", "notes/a.md")
            usage.log(b, "s1", "skill", "my\tskill\n")
            lines = (b.local / "usage.tsv").read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(lines), 2)
            self.assertEqual(lines[0].split("\t")[1:], ["s1", "read", "notes/a.md"])
            self.assertEqual(len(lines[1].split("\t")), 4)
            self.assertTrue((b.local / "usage-since").exists())

    def test_log_never_raises(self):
        with tempfile.TemporaryDirectory() as td:
            b = make_brain(td)
            (b.root / ".local").write_text("file, not a dir", encoding="utf-8")
            usage.log(b, "s", "read", "x")      # must not raise

    def test_counts_window(self):
        with tempfile.TemporaryDirectory() as td:
            b = make_brain(td)
            now = int(time.time())
            write_rows(b, [(now - 40 * DAY, "read", "notes/a.md"), (now - 2 * DAY, "read", "notes/a.md"),
                           (now - 1 * DAY, "read", "notes/a.md"), (now, "skill", "deploy")])
            c = usage.counts(b, 30)
            self.assertEqual(c[("read", "notes/a.md")], 2)
            self.assertEqual(c[("skill", "deploy")], 1)
            self.assertEqual(usage.counts(b, 60)[("read", "notes/a.md")], 3)

    def test_trim(self):
        with tempfile.TemporaryDirectory() as td:
            b = make_brain(td)
            now = int(time.time())
            write_rows(b, [(now, "read", "notes/n%d.md" % i) for i in range(25001)])
            usage.log(b, "s1", "read", "notes/last.md")
            lines = (b.local / "usage.tsv").read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(lines), 20000)
            self.assertTrue(lines[-1].endswith("notes/last.md"))

    def test_no_trim_below_limit(self):
        with tempfile.TemporaryDirectory() as td:
            b = make_brain(td)
            now = int(time.time())
            write_rows(b, [(now, "read", "notes/n%d.md" % i) for i in range(100)])
            usage.log(b, "s1", "read", "notes/last.md")
            self.assertEqual(len((b.local / "usage.tsv").read_text(encoding="utf-8").splitlines()), 101)

    def test_never_read_with_mtimes(self):
        with tempfile.TemporaryDirectory() as td:
            b = make_brain(td)
            write_note(b, "notes/old-unread.md", 90)
            write_note(b, "notes/old-read.md", 90)
            write_note(b, "notes/new-unread.md", 5)
            write_note(b, "me/profile.md", 90)
            write_note(b, "machines/vps/mine.md", 90)
            write_note(b, "machines/other/theirs.md", 90)
            write_note(b, "decisions/2026-01-01-x.md", 90)
            write_note(b, "rules/r.md", 90)
            now = int(time.time())
            write_rows(b, [(now - 50 * DAY, "read", "notes/old-unread.md"), (now - DAY, "read", "notes/old-read.md")])
            self.assertEqual(usage.never_read(b, 30),
                             ["machines/vps/mine.md", "me/profile.md", "notes/old-unread.md"])

    def test_never_read_empty_when_log_does_not_cover_window(self):
        with tempfile.TemporaryDirectory() as td:
            b = make_brain(td)
            write_note(b, "notes/old.md", 90)
            self.assertEqual(usage.never_read(b, 30), [])        # nothing logged at all
            usage.log(b, "s", "read", "notes/other.md")           # logging started just now
            self.assertEqual(usage.never_read(b, 30), [])

    def test_report(self):
        with tempfile.TemporaryDirectory() as td:
            b = make_brain(td)
            write_note(b, "notes/old.md", 90)
            (b.root / "skills" / "used").mkdir(parents=True)
            (b.root / "skills" / "used" / "SKILL.md").write_text("x", encoding="utf-8")
            (b.root / "skills" / "idle").mkdir(parents=True)
            (b.root / "skills" / "idle" / "SKILL.md").write_text("x", encoding="utf-8")
            for p in ("skills/used/SKILL.md", "skills/idle/SKILL.md"):
                os.utime(str(b.abs(p)), (time.time() - 90 * DAY,) * 2)
            now = int(time.time())
            rows = [(now - 45 * DAY, "read", "notes/zzz.md")] + [(now - DAY, "read", "notes/hot.md")] * 3
            rows += [(now - DAY, "skill", "used")]
            write_rows(b, rows)
            text = usage.report(b, 30)
            self.assertIn("3  notes/hot.md", text)
            self.assertIn("notes/old.md", text)
            self.assertIn("used 1", text)
            self.assertIn("Skills never used in 30d: idle", text)
            self.assertLessEqual(len(text.splitlines()), 40)

    def test_report_line_cap(self):
        with tempfile.TemporaryDirectory() as td:
            b = make_brain(td)
            for i in range(60):
                write_note(b, "notes/n%02d.md" % i, 90)
            now = int(time.time())
            write_rows(b, [(now - 45 * DAY, "read", "x")] + [(now, "read", "notes/r%d.md" % i) for i in range(30)])
            self.assertLessEqual(len(usage.report(b, 30).splitlines()), 40)


if __name__ == "__main__":
    unittest.main()
