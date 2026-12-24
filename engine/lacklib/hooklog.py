"""lacklib.hooklog: how long hooks take, which fail and which the harness kills.

A hook that is slow, raises or times out is otherwise invisible. Each run appends to `.local/hook-log.tsv`
(machine-local, never synced):

    epoch <TAB> start|done <TAB> run id <TAB> event <TAB> harness <TAB> milliseconds <TAB> ok|ExceptionClass

A killed process writes no `done`, so a `start` older than its event's timeout with no `done` is a kill. Rows never
hold messages, prompts, paths or anything read from the brain.
"""
from __future__ import annotations

import os
import re
import time
from typing import Dict, List, Optional

from . import core

LOG_FILE = "hook-log.tsv"
MAX_BYTES = 200_000
REPORT_SECONDS = 7 * 86400
RECENT_SECONDS = 86400
EVENTS = {"session-start": "SessionStart", "prompt": "UserPromptSubmit", "post-tool": "PostToolUse",
          "pre-compact": "PreCompact", "stop": "Stop", "pre-tool": "PreToolUse", "subagent-start": "SubagentStart"}
HARNESSES = ("claude", "codex", "antigravity")
WARNED_FILE = "hooks-warned"            # epoch of the last session-summary line about hook health
SUMMARY_LINE = "A hook was killed or failed in the last 24h: run lack setup --check."


# ---------------------------------------------------------------- write (hot path: two appends per hook)

def _rotate(path) -> None:
    """Keep the newest half. Replaced in one step, so a race can lose rows but never leave a torn file."""
    tmp = "%s.tmp.%d" % (path, os.getpid())
    try:
        with open(path, "rb") as f:
            data = f.read()
        cut = data.find(b"\n", len(data) // 2) + 1
        with open(tmp, "wb") as f:
            f.write(data[cut:])
        os.replace(tmp, path)
    finally:
        try:
            os.remove(tmp)
        except OSError:
            pass


def _append(brain: core.Brain, phase: str, run: str, event: str, harness: str, ms: str, outcome: str) -> None:
    """Never raises: the log must not break the hook it measures."""
    try:
        if event not in EVENTS or not brain.root.is_dir():
            return
        row = "\t".join(("%d" % time.time(), phase, run, event,
                         harness if harness in HARNESSES else "other", ms,
                         re.sub(r"\W", "?", outcome)[:60] if outcome != "-" else outcome))
        path = brain.local / LOG_FILE
        brain.local.mkdir(exist_ok=True)
        with open(path, "ab") as f:
            f.write((row + "\n").encode("utf-8"))
            size = f.tell()
        if size > MAX_BYTES:
            _rotate(path)
    except Exception:  # noqa: BLE001
        pass


class Run:
    """One hook run: `start` is written on creation, `done` by `finish`."""

    def __init__(self, brain: core.Brain, event: str, harness: str):
        self.args = (brain, event, harness)
        self.id = "%d.%x" % (os.getpid(), time.time_ns())
        self.began = time.monotonic()
        _append(brain, "start", self.id, event, harness, "-", "-")

    def finish(self, outcome: str = "ok") -> None:
        brain, event, harness = self.args
        _append(brain, "done", self.id, event, harness, "%d" % ((time.monotonic() - self.began) * 1000), outcome)


def failed(brain: core.Brain, event: str, error: BaseException) -> None:
    """A failure outside the dispatcher (bad input, rendering): an error with no duration."""
    _append(brain, "done", "-", event, "other", "-", type(error).__name__)


# ---------------------------------------------------------------- read

def _timeouts(brain: core.Brain) -> Dict[str, int]:
    from . import setup
    wired = setup.settings_fragment(brain)["hooks"]
    return {event: wired[name][0]["hooks"][0]["timeout"] for event, name in EVENTS.items()}


def _runs(brain: core.Brain, since: float) -> List[dict]:
    """Runs since `since`, oldest first: {epoch, event, ms (None when unknown), outcome ("killed" for a kill)}.
    Malformed lines are skipped; a run still within its timeout is left out."""
    try:
        with open(brain.local / LOG_FILE, encoding="utf-8", errors="replace") as f:
            lines = f.read().split("\n")
    except OSError:
        return []
    out: List[dict] = []
    open_runs: Dict[str, dict] = {}
    for line in lines:
        p = line.split("\t")
        if len(p) != 7 or not p[0].isdigit() or p[1] not in ("start", "done") or p[3] not in EVENTS:
            continue
        epoch, phase, run, event, ms, outcome = int(p[0]), p[1], p[2], p[3], p[5], p[6]
        if phase == "start":
            open_runs[run] = {"epoch": epoch, "event": event, "ms": None, "outcome": "killed"}
        else:
            open_runs.pop(run, None)
            out.append({"epoch": epoch, "event": event, "ms": int(ms) if ms.isdigit() else None, "outcome": outcome})
    if open_runs:
        now, limits = time.time(), _timeouts(brain)
        out.extend(r for r in open_runs.values() if now - r["epoch"] > limits[r["event"]])
    return sorted((r for r in out if r["epoch"] >= since), key=lambda r: r["epoch"])


def _p95(sorted_values: List[int]) -> int:
    return sorted_values[(95 * len(sorted_values) + 99) // 100 - 1]     # nearest rank


def report(brain: core.Brain) -> List[str]:
    """The health section of `lack setup --check`; a `!` marks a line that needs attention."""
    import statistics                       # not at the top: every hook imports this module
    now = time.time()
    runs = _runs(brain, now - REPORT_SECONDS)
    if not runs:
        return ["hook health: no hook runs logged in the last 7 days."]
    limits = _timeouts(brain)
    out = ["hook health, last 7 days (! = needs attention; warnings only):"]
    for event in EVENTS:
        rows = [r for r in runs if r["event"] == event]
        if not rows:
            continue
        times = sorted(r["ms"] for r in rows if r["ms"] is not None)
        killed = sum(r["outcome"] == "killed" for r in rows)
        errors = [r for r in rows if r["outcome"] not in ("ok", "killed")]
        parts = ["%d run(s)" % len(rows)]
        if times:
            parts.append("median %d ms, p95 %d ms, slowest %d ms"
                         % (statistics.median(times), _p95(times), times[-1]))
        why: List[str] = []
        if times and _p95(times) > limits[event] * 500:
            why.append("p95 is over half of the %d s timeout" % limits[event])
        if errors:
            names = [r["outcome"] for r in errors]
            parts.append("errors: " + ", ".join("%s x%d" % (core.safe_text(n, 60, quote=False), names.count(n))
                                                for n in sorted(set(names))))
            if any(r["epoch"] >= now - RECENT_SECONDS for r in errors):
                why.append("errors in the last 24h")
        if killed:
            parts.append("%d unfinished (killed)" % killed)
            why.append("killed runs")
        out.append("%s %s: %s%s" % (" !" if why else "  ", event, ", ".join(parts),
                                    " [%s]" % "; ".join(why) if why else ""))
    return out


def daily_warning(brain: core.Brain) -> Optional[str]:
    """One line, at most once a day, when a hook was killed or failed in the last 24h (stamped in .local/, like the
    daily upstream check)."""
    now = time.time()
    stamp = brain.local / WARNED_FILE
    try:
        if now - float(stamp.read_text(encoding="utf-8")) < RECENT_SECONDS:
            return None
    except (OSError, ValueError):
        pass
    if all(r["outcome"] == "ok" for r in _runs(brain, now - RECENT_SECONDS)):
        return None
    core.atomic_write(stamp, "%d\n" % now)
    return SUMMARY_LINE
