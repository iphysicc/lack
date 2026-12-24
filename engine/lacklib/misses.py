"""Where recall did not lead the agent to a note: a read-only view over the session traces the hooks already keep.
It adds no log and writes nothing, so it sees only as far back as those short-lived traces do."""
from __future__ import annotations

import datetime
import time
from collections import Counter
from . import core

_TOP = 10


def _traces(brain):
    """The rows of each retained session, oldest first; rows of the same second keep the order they were written."""
    folder = brain.local / "sessions"
    if not folder.is_dir():         # core.read_trace would create it
        return []
    out = []
    for path in sorted(folder.glob("*.tsv")):
        try:
            rows = core.read_trace(brain, path.stem)
        except ValueError:          # a damaged file (bad encoding or time) costs that session only
            continue
        if rows:
            out.append(sorted(rows, key=lambda row: row[0]))
    return out


def _session(rows):
    """(read, unled, pointed) note names of one session. `unled`: the first read had no pointer before it. A
    compaction changes nothing here, and a subagent's mark counts like the session's own."""
    read, unled, pointed = set(), set(), set()
    for _, kind, value in rows:
        if kind != "note":
            continue
        mark, _, name = value.split(" @", 1)[0].partition(":")
        if mark == "prompt":
            pointed.add(name)
        elif mark == "area" and name not in read:
            read.add(name)
            if name not in pointed:
                unled.add(name)
    return read, unled, pointed


def _section(title, lines):
    more = ["  +%d more" % (len(lines) - _TOP)] if len(lines) > _TOP else []
    return ["", title] + (["  " + line for line in lines[:_TOP]] + more if lines else ["  none"])


def _ranked(counts):
    return sorted(counts, key=lambda name: (-counts[name], name))


def _name(name):
    return core.safe_text(name, 80, quote=False)


def report(brain) -> str:
    sessions = _traces(brain)
    if not sessions:
        return "No session traces to report on."
    notes = {path.stem for path in (brain.root / "notes").glob("*.md")}
    reads, unled, unread, skipped = Counter(), Counter(), Counter(), set()
    for rows in sessions:
        read, missed, pointed = _session(rows)
        reads.update(read & notes)
        unled.update(missed & notes)
        unread.update((pointed & notes) - read)
        skipped |= pointed - notes
    oldest = datetime.datetime.fromtimestamp(min(rows[0][0] for rows in sessions)).strftime("%Y-%m-%d %H:%M")
    out = ["Recall misses: %d sessions traced, %s to now (a trace untouched for %d hours is removed)."
           % (len(sessions), oldest, core.TRACE_TTL // 3600)]
    out += _section("Read without a pointer (sessions without one / sessions that read it):",
                    ["%s  %d/%d" % (_name(n), unled[n], reads[n]) for n in _ranked(unled)])
    if unled:
        out.append("  The owner's wording is not recorded: when you recognise one of these sessions, add a case to "
                   ".local/recall-cases.json from memory.")
    out += _section("Pointed but not read, possible false pointers (sessions):",
                    ["%s  %d" % (_name(n), unread[n]) for n in _ranked(unread)])
    if skipped:
        out.append("  Skipped %d pointer target(s) that are not notes: their reads are not traced." % len(skipped))
    out += _section("Not read in this window (a short one, so not a sign a note is dead):",
                    [_name(n) for n in sorted(notes - set(reads))])
    return "\n".join(out)
