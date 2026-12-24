"""`lack recall --misses`: a view over synthetic session traces."""
import io
import os
from contextlib import redirect_stdout
from unittest import mock

import lack
from lacklib import core, misses
from tests.test_hooks import Base

UNLED = "Read without a pointer"
UNREAD = "Pointed but not read"
QUIET = "Not read in this window"
NOW = 1_700_000_000


class Misses(Base):
    def row(self, value, at=0, session="s1", kind="note"):
        with mock.patch.object(core.time, "time", return_value=NOW + at):
            core.trace(self.brain, session, kind, value)

    def section(self, title):
        lines = misses.report(self.brain).split("\n")
        start = next(i for i, line in enumerate(lines) if line.startswith(title)) + 1
        end = next((i for i in range(start, len(lines)) if not lines[i]), len(lines))
        return [line.strip() for line in lines[start:end]]

    def notes(self, *names):
        for name in names:
            self.good_note(name)

    def test_no_traces_is_one_line_and_creates_nothing(self):
        self.notes("alpha")
        self.assertEqual(misses.report(self.brain), "No session traces to report on.")
        self.assertFalse(self.brain.local.exists())

    def test_order_of_pointer_and_read(self):
        self.notes("alpha", "beta", "gamma")
        self.row("prompt:alpha", 1)
        self.row("area:alpha", 2)
        self.row("area:beta", 3)
        self.row("prompt:beta", 4)          # too late to have led there, and not a false pointer either
        self.row("area:alpha", 1, "s2")
        self.assertEqual(self.section(UNLED)[:-1], ["alpha  1/2", "beta  1/1"])
        self.assertEqual(self.section(UNREAD), ["none"])
        self.assertEqual(self.section(QUIET), ["gamma"])

    def test_row_time_decides_and_same_second_keeps_file_order(self):
        self.notes("alpha", "beta")
        self.row("area:alpha", 5)           # appended first, happened second
        self.row("prompt:alpha", 1)
        self.row("prompt:beta", 7)
        self.row("area:beta", 7)
        self.assertEqual(self.section(UNLED), ["none"])

    def test_pointed_but_not_read(self):
        self.notes("alpha", "beta")
        self.row("prompt:beta", 1)
        self.row("prompt:beta", 1, "s2")
        self.row("prompt:alpha", 2, "s2")
        self.assertEqual(self.section(UNREAD), ["beta  2", "alpha  1"])

    def test_subagent_marks_and_compaction(self):
        self.notes("alpha", "beta")
        self.row("prompt:alpha", 1)
        self.row("", 2, kind="compact")
        self.row("area:alpha @agent1", 3)
        self.row("area:beta @agent1", 4)
        self.row("", 5, kind="compact")
        self.row("area:beta", 6)
        self.row("prompt:beta", 7)
        self.assertEqual(self.section(UNLED)[:-1], ["beta  1/1"])
        self.assertEqual(self.section(UNREAD), ["none"])
        self.assertEqual(self.section(QUIET), ["none"])

    def test_targets_that_are_not_notes(self):
        self.notes("alpha")
        for value in ("prompt:skills/x/SKILL", "prompt:open.md", "prompt:gone", "area:gone", "recall:repo"):
            self.row(value)
        self.row("notes/alpha.md", kind="write")
        self.assertEqual(self.section(UNLED), ["none"])
        self.assertEqual(self.section(UNREAD),
                         ["none", "Skipped 3 pointer target(s) that are not notes: their reads are not traced."])
        self.assertEqual(self.section(QUIET), ["alpha"])

    def test_top_ten_window_and_damaged_files(self):
        self.notes(*("n%02d" % i for i in range(13)))
        self.row("area:n00")
        folder = self.brain.local / "sessions"
        with open(folder / "s1.tsv", "a", encoding="utf-8") as f:
            f.write("junk\nx\tnote\tarea:n01\n%d\tnote\n" % NOW)
        (folder / "bad.tsv").write_bytes(b"\xff\xfe\n")
        (folder / "empty.tsv").write_text("", encoding="utf-8")
        out = misses.report(self.brain)
        self.assertIn("1 sessions traced", out)
        self.assertIn("12 hours", out)
        self.assertEqual(self.section(QUIET)[-1], "+2 more")
        self.assertEqual(len(self.section(QUIET)), 11)

    def test_command(self):
        def run(*argv):
            out = io.StringIO()
            with mock.patch.dict(os.environ, {"LACK_HOME": str(self.root)}), redirect_stdout(out):
                return lack.main(["recall", *argv]), out.getvalue()

        self.assertEqual(run("--misses"), (0, "No session traces to report on.\n"))
        self.assertEqual(run("--misses", "word")[0], 2)
