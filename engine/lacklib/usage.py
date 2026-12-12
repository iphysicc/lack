"""lacklib.usage: is the brain actually read?

`.local/usage.tsv` is an append-only log, one line per event:
`<epoch>\\t<session>\\t<kind>\\t<target>`; kind is `read` (target = brain-relative
path), `partial` (shell excerpt), `rule-write` (path only) or `skill` (invocation).
`.local/usage-since` holds the epoch of
the first logged event, so trimming the log does not shrink the measured window.

Conservative by design: a "never read" answer is only given for a window the log
fully covers, and never for a file newer than the window.
"""
from __future__ import annotations

import os
import time
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from . import core

LOG_NAME = "usage.tsv"
SINCE_NAME = "usage-since"
TRIM_ABOVE = 25_000
TRIM_TO = 20_000
_MIN_LINE_BYTES = 19            # a line cannot be shorter; below this many bytes no trim is possible
REPORT_MAX_LINES = 40
DAY = 86400


def _clean(s: str) -> str:
    return str(s).replace("\t", " ").replace("\r", " ").replace("\n", " ")


def _log_path(brain: core.Brain) -> Path:
    return brain.local / LOG_NAME


def log(brain: core.Brain, session: str, kind: str, target: str) -> None:
    """Append one event. Never raises."""
    try:
        local = brain.ensure_local()
        path = local / LOG_NAME
        line = "%d\t%s\t%s\t%s\n" % (time.time(), _clean(session), _clean(kind), _clean(target).replace("\\", "/"))
        with open(path, "a", encoding="utf-8", newline="\n") as f:
            f.write(line)
        since = local / SINCE_NAME
        if not since.exists():
            try:
                fd = os.open(str(since), os.O_WRONLY | os.O_CREAT | os.O_EXCL)
                with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
                    f.write("%d\n" % time.time())
            except OSError:
                pass
        if path.stat().st_size > TRIM_ABOVE * _MIN_LINE_BYTES:
            _trim(brain, path)
    except Exception:
        pass


def _trim(brain: core.Brain, path: Path) -> None:
    with brain.lock("usage", stale_seconds=60, wait_seconds=0) as got:
        if not got:
            return
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        if len(lines) > TRIM_ABOVE:
            core.atomic_write(path, "\n".join(lines[-TRIM_TO:]) + "\n")


def _rows(brain: core.Brain) -> List[Tuple[int, str, str, str]]:
    rows: List[Tuple[int, str, str, str]] = []
    try:
        with open(_log_path(brain), encoding="utf-8", errors="replace") as f:
            for line in f:
                p = line.rstrip("\n").split("\t", 3)
                if len(p) == 4 and p[0].isdigit():
                    rows.append((int(p[0]), p[1], p[2], p[3]))
    except OSError:
        pass
    return rows


def counts(brain: core.Brain, days: int = 30) -> Dict[Tuple[str, str], int]:
    """(kind, target) -> number of events within the last `days` days."""
    cutoff = time.time() - days * DAY
    out: Dict[Tuple[str, str], int] = {}
    for epoch, _s, kind, target in _rows(brain):
        if epoch >= cutoff:
            key = (kind, target)
            out[key] = out.get(key, 0) + 1
    return out


def _covered_since(brain: core.Brain) -> Optional[float]:
    """Epoch from which logging is known to be complete, or None when nothing was ever logged."""
    try:
        return float((brain.local / SINCE_NAME).read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        pass
    rows = _rows(brain)
    return float(min(r[0] for r in rows)) if rows else None


def _window_covered(brain: core.Brain, days: int) -> bool:
    since = _covered_since(brain)
    return since is not None and since <= time.time() - days * DAY


def _old_enough(path: Path, days: int) -> bool:
    try:
        return path.stat().st_mtime < time.time() - days * DAY
    except OSError:
        return False


def never_read(brain: core.Brain, days: int = 30) -> List[str]:
    """Notes under notes/, me/, machines/<host>/ older than `days` with no read in the window.

    Empty when the log does not yet cover the whole window (the answer would be a guess).
    """
    try:
        if not _window_covered(brain, days):
            return []
        read = {t for (k, t) in counts(brain, days) if k in ("read", "partial")}
        out = []
        for rel in core.iter_note_paths(brain):
            if rel.split("/")[0] not in ("notes", "me", "machines"):
                continue
            if not core.visible_on_this_machine(brain, rel):
                continue
            if rel in read or not _old_enough(brain.abs(rel), days):
                continue
            out.append(rel)
        return sorted(out)
    except Exception:
        return []


def _skills_never_used(brain: core.Brain, days: int) -> List[str]:
    if not _window_covered(brain, days):
        return []
    c = counts(brain, days)
    used = {t for (k, t) in c if k == "skill"}
    used.update(_skill_reads(c))
    out = []
    base = brain.root / "skills"
    try:
        for d in sorted(base.iterdir()):
            md = d / "SKILL.md"
            if d.is_dir() and md.is_file() and d.name not in used and _old_enough(md, days):
                out.append(d.name)
    except OSError:
        pass
    return out


def _skill_reads(counts):
    seen = {}
    for (kind, path), count in counts.items():
        parts = path.split("/")
        if kind in ("read", "partial") and len(parts) == 3 and parts[0] == "skills" and parts[2] == "SKILL.md":
            seen[parts[1]] = seen.get(parts[1], 0) + count
    return seen


def report(brain: core.Brain, days: int = 30) -> str:
    """Plain-text usage report, at most 40 lines."""
    try:
        c = counts(brain, days)
        lines: List[str] = []
        reads = sorted(((n, t) for (k, t), n in c.items() if k == "read" and not t.startswith("skills/")),
                       key=lambda x: (-x[0], x[1]))
        if reads:
            lines.append("Most read (%dd):" % days)
            lines.extend("  %d  %s" % (n, t) for n, t in reads[:10])
        else:
            lines.append("No note reads logged in the last %d days." % days)
        nr = never_read(brain, days)
        if nr:
            lines.append("Never read in %dd (%d):" % (days, len(nr)))
            lines.extend("  " + r for r in nr[:12])
            if len(nr) > 12:
                lines.append("  +%d more" % (len(nr) - 12))
        elif not _window_covered(brain, days):
            lines.append("Never-read list needs %d days of log; not available yet." % days)
        skills = sorted(((n, t) for (k, t), n in c.items() if k == "skill"), key=lambda x: (-x[0], x[1]))
        if skills:
            lines.append("Skills used (%dd): %s" % (days, ", ".join("%s %d" % (t, n) for n, t in skills[:10])))
        opened = sorted(_skill_reads(c).items(), key=lambda item: (-item[1], item[0]))
        if opened:
            lines.append("Skill file reads (including excerpts): " + ", ".join("%s %d" % x for x in opened[:10]))
        excerpts = sum(n for (k, t), n in c.items() if k == "partial" and t.startswith("notes/"))
        if excerpts:
            lines.append("Note excerpts: %d" % excerpts)
        unused = _skills_never_used(brain, days)
        if unused:
            lines.append("Skills never used in %dd: %s" % (days, ", ".join(unused[:12]) + (" +%d more" % (len(unused) - 12) if len(unused) > 12 else "")))
        return "\n".join(lines[:REPORT_MAX_LINES])
    except Exception as e:
        return "usage report failed (%s)." % e
