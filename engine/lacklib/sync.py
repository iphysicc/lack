"""lacklib.sync: the only code that commits, merges and pushes the brain repo.

Promises:
1. a file the blocking scan flags is never committed, and nothing unscanned is pushed
   (every line any unpushed commit adds is scanned before a push, history included);
2. remote content merges without approval only when it is a plain note (default-deny
   classification of every changed path and mode) and everything it adds (lines, commit
   messages, names) passes the same blocking scan as outgoing text; anything else needs
   `approve_remote` for that exact commit, and some paths are never merged at all;
3. the merge names the approved sha, never the moving ref, and cannot overwrite local
   untracked or ignored files;
4. `sync` never leaves the repo mid-merge, never discards a local commit and never raises;
   it never rewrites a ref after committing (no post-commit verification or rollback), and
   it commits nothing when HEAD, the branch or the status listing cannot be established.

Accepted limit: worker holds are recorded after the write (PostToolUse), so a worker write
can reach a commit in the moment before its hold is recorded. Workers are told never to
write the brain; holds catch mistakes after the fact, and the push scan still checks every
unpushed line for content hazards.

Everything the remote controls (paths, modes, names, history shape) is hostile input:
names that reach a message go through `_q`, and nothing from the remote is trusted for
what it claims to be.

Stdlib only; all git goes through `Brain.git`.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import time
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Set, Tuple

from . import check, core

REMOTE_REF = "refs/remotes/origin/main"
APPROVED_FILE = "approved-remote"
RULES_STATE_FILE = "rules-reviewed"
PUSH_SCANNED_FILE = "push-scanned"
LOCK_WAIT_SECONDS = 5
NET_TIMEOUT = 12
BUDGET_SECONDS = 25           # no new network step or merge starts after this much elapsed time
SCAN_TIMEOUT = 60
MIN_GIT_TIMEOUT = 2.0         # floor for local git calls (commit stage, cleanup) once the budget is nearly gone
MASS_DELETE = 5               # a remote change deleting more free files than this is gated
DELETIONS_FILE = "remote-deletions"
DELETIONS_WINDOW = 24 * 3600  # seconds; merged deletions count towards MASS_DELETE for this long
OWN_CLAIM_SLACK = 1           # seconds an own file's mtime may exceed this session's last traced write
STALE_MERGE = 30 * 60         # seconds; an older merge without conflicts is a killed one
STALE_INDEX_LOCK = 600        # seconds; a killed git leaves .git/index.lock behind
EMPTY_TREE = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"
# Global git option: paths are literal, never globs (a note named `a[1].md` is a plain file).
LITERAL = "--literal-pathspecs"
NET_OPTS = ("-c", "http.lowSpeedLimit=1000", "-c", "http.lowSpeedTime=8")
# Refuse path tricks at checkout even on Linux (git's own protections, always on).
MERGE_OPTS = ("-c", "core.protectNTFS=true", "-c", "core.protectHFS=true")
_NT = os.name == "nt"

# Paths the brain never accepts from a remote, and never publishes either.
_REFUSED_DIRS = {".local", ".git", ".claude", ".obsidian", ".agent", ".gemini", "memory.md"}
_REFUSED_FILES = {"claude.md", "claude.local.md", "agents.md", "gemini.md", ".mcp.json",
                  "settings.json", "settings.local.json"}
_DOS_RESERVED = {"con", "prn", "aux", "nul"} | {"com%d" % i for i in range(1, 10)} | {"lpt%d" % i for i in range(1, 10)}


@dataclass
class SyncResult:
    messages: List[str] = field(default_factory=list)   # lines for the agent; empty when nothing needs attention
    blocked: List[str] = field(default_factory=list)    # files left uncommitted by the blocking scan
    committed: List[str] = field(default_factory=list)
    merged: bool = False
    pushed: bool = False
    notice: str = ""                                    # gate/refused notice for the fetched remote, as computed in this run
    noticed: bool = False                               # this run examined the fetched remote: `notice` is its whole state


class _Stop(Exception):
    """The time budget ran out before a new long step."""


class _G:
    """A brain whose git calls never outlive the time budget.

    Every `git` call gets `timeout=max(MIN_GIT_TIMEOUT, min(<its own limit>, <remaining budget>))`;
    everything else is the wrapped brain. Helpers take any object with a `git` method, so
    a plain `core.Brain` (no deadline) works too.
    """

    def __init__(self, brain: core.Brain, deadline: Optional[float]):
        self._b = brain
        self._deadline = deadline

    def __getattr__(self, name):
        return getattr(self._b, name)

    def remaining(self) -> float:
        return float("inf") if self._deadline is None else self._deadline - time.monotonic()

    def git(self, *args, timeout=30, stdin=None):
        t = timeout
        if self._deadline is not None:
            t = max(MIN_GIT_TIMEOUT, min(timeout, self.remaining()))
        if stdin is None:
            return self._b.git(*args, timeout=t)
        return self._b.git(*args, timeout=t, stdin=stdin)


class _Run:
    """One sync call: its start time, mode and the budgeted brain every step uses."""

    def __init__(self, brain: core.Brain, quick: bool, budget: Optional[float] = None):
        self.brain = brain
        self.quick = quick
        self.t0 = time.monotonic()
        self.b = _G(brain, self.t0 + (BUDGET_SECONDS if budget is None else budget))
        self.noticed = False        # the fetched remote was examined in this run (res.notice is settled)

    def step(self) -> None:
        """Called before every long step: stop when under 2 s remain, else keep the lock fresh."""
        if self.b.remaining() < 2:
            raise _Stop()
        self.touch()

    def touch(self) -> None:
        try:
            os.utime(str(self.brain.local / "sync.lock.d"))
        except OSError:
            pass


def _budgeted(brain: core.Brain) -> _G:
    """A budgeted view for the public gate functions (hooks call them under a hard limit)."""
    return _G(brain, time.monotonic() + BUDGET_SECONDS)


# ---------------------------------------------------------------- text helpers

def _clean(s: str, limit: int = 80) -> str:
    """Remote-controlled text made inert: control, format and line-break characters become `?`."""
    out = []
    for ch in str(s):
        cat = unicodedata.category(ch)
        out.append("?" if ch == "`" or (cat[0] in "CZ" and ch != " ") else ch)
    return "".join(out)[:limit]


def _q(s: str) -> str:
    """One remote-derived string as it may appear in a message."""
    return "`%s`" % _clean(s)


def _names(items, limit: int = 8) -> str:
    items = list(items)
    shown = ", ".join(_q(x) for x in items[:limit])
    return shown + (" +%d more" % (len(items) - limit) if len(items) > limit else "")


def _root(brain: core.Brain) -> str:
    s = str(brain.root)
    return '"%s"' % s if re.search(r"\s", s) else s


def _line(text: str) -> str:
    """First non-empty line, for embedding git errors in one-line messages."""
    for ln in (text or "").splitlines():
        if ln.strip():
            return _clean(ln.strip(), 200)
    return "no details"


def _fold(s: str) -> str:
    return s.lower() if _NT else s


# ---------------------------------------------------------------- git helpers

def _rev(brain: core.Brain, ref: str) -> Optional[str]:
    rc, out, _ = brain.git("rev-parse", "--verify", "-q", ref + "^{commit}")
    sha = out.strip()
    return sha if rc == 0 and sha else None


HEAD_UNBORN = "unborn"                           # _head(): confirmed, the branch has no commit yet
HEAD_ERROR = "error"                             # _head(): HEAD could not be established (timeout, failure)
_SHA_RE = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")


def _is_sha(v: Optional[str]) -> bool:
    return bool(v) and bool(_SHA_RE.fullmatch(v or ""))


def _head(brain: core.Brain) -> str:
    """HEAD's commit sha, HEAD_UNBORN when it is confirmed that the current branch has no commit yet, or HEAD_ERROR
    when it cannot be established (a timeout, a failure, a detached or broken HEAD). Never None: a failed read is
    never taken for an unborn branch. Every git answer counts only with its expected exit code, its expected shape
    and nothing on stderr (a warning about a broken ref means the answer is not established)."""
    rc, out, err = brain.git("rev-parse", "--verify", "-q", "HEAD^{commit}")
    sha = out.strip()
    if err.strip():
        return HEAD_ERROR
    if rc == 0:
        return sha if _is_sha(sha) else HEAD_ERROR
    if rc != 1 or sha:
        return HEAD_ERROR
    ref = _symbolic_head(brain)
    if ref is None or not ref.startswith("refs/heads/"):
        return HEAD_ERROR
    rc, found, err = brain.git("for-each-ref", "--format=%(objectname)", ref)
    return HEAD_UNBORN if rc == 0 and not found.strip() and not err.strip() else HEAD_ERROR


_REF_RE = re.compile(r"refs/heads/[^\s\0]+")
HEAD_DETACHED = ""                               # _symbolic_head(): confirmed detached


def _symbolic_head(brain: core.Brain) -> Optional[str]:
    """The branch ref HEAD points to (refs/heads/<name>), HEAD_DETACHED when git confirms HEAD is detached (exit 1,
    no output, no diagnostics), else None: not established (any other exit, a timeout, stderr text, odd output)."""
    rc, out, err = brain.git("symbolic-ref", "-q", "HEAD")
    if err.strip():
        return None
    ref = out.strip()
    if rc == 0 and _REF_RE.fullmatch(ref):
        return ref
    if rc == 1 and not ref:
        return HEAD_DETACHED
    return None


def _head_sha(brain: core.Brain) -> Optional[str]:
    """HEAD's sha, else None (unborn or unknown): for readers that only act on an established commit."""
    h = _head(brain)
    return h if _is_sha(h) else None


def _is_work_tree(brain: core.Brain) -> bool:
    rc, out, _ = brain.git("rev-parse", "--show-toplevel")
    top = out.strip()
    if rc != 0 or not top:
        return False
    try:
        return os.path.samefile(top, str(brain.root))
    except OSError:
        return False


def _git_path(brain: core.Brain, name: str) -> Path:
    rc, out, _ = brain.git("rev-parse", "--git-path", name)
    p = out.strip()
    if rc != 0 or not p:
        p = ".git/" + name
    return brain.root / p


def _in_progress(brain: core.Brain) -> bool:
    return any(_git_path(brain, n).exists() for n in ("MERGE_HEAD", "rebase-merge", "rebase-apply"))


def _merge_in_progress(brain: core.Brain) -> bool:
    return _git_path(brain, "MERGE_HEAD").exists()


def _abort_merge(brain: core.Brain) -> bool:
    """Leave no merge in progress. True when the repo is clean of MERGE_HEAD afterwards."""
    if not _merge_in_progress(brain):
        return True
    brain.git("merge", "--abort")
    if _merge_in_progress(brain):
        brain.git("reset", "--merge")
    return not _merge_in_progress(brain)


# ---------------------------------------------------------------- path classification (default-deny)

def _norm_comp(comp: str) -> str:
    c = comp.split(":", 1)[0]              # NTFS alternate data stream suffix
    return c.lower().rstrip(". ")


def _alias_of(norm: str, names) -> bool:
    """True when `norm` is an NTFS 8.3 short name (`CLAUDE~1`, `SETTIN~1.JSON`) of one of `names`."""
    m = re.match(r"^([^~.]+)~\d+(\.[^.]*)?$", norm)
    if not m:
        return False
    base, ext = m.group(1), (m.group(2) or "")[1:]
    for n in names:
        bare = n.lstrip(".")
        if bare.startswith(base) and (not ext or n.rsplit(".", 1)[-1].startswith(ext)):
            return True
    return False


def _is_name(comp: str, names) -> bool:
    n = _norm_comp(comp)
    return n in names or _alias_of(n, names)


def _comps(path: str) -> List[str]:
    return [c for c in re.split(r"[\\/]", path) if c != ""]


def _refused_path(path: str) -> bool:
    """A path no remote may bring and this brain never publishes (state, harness config, instruction files)."""
    comps = _comps(path)
    if not comps:
        return False
    if _is_name(comps[0], _REFUSED_DIRS):
        return True
    for c in comps:
        if _is_name(c, {".git"}) or _is_name(c, _REFUSED_FILES):
            return True
    return False


def _classify_modes(path: str, modes) -> str:
    """Return "refused", "gated" or "free" for one changed path given every mode it has across the change."""
    modes = set(modes) - {"000000"}
    if modes & {"120000", "160000"} or _refused_path(path):
        return "refused"
    if modes and modes <= {"100644"} and core.is_free_path(path):
        # Windows device names (con.md, aux.md ...) are not plain files there.
        if any(c.split(".", 1)[0].lower() in _DOS_RESERVED for c in _comps(path)):
            return "gated"
        return "free"
    return "gated"


def _classify_one(path: str, old_mode: str, new_mode: str) -> str:
    return _classify_modes(path, (old_mode, new_mode))


@dataclass
class _Class:
    refused: List[str]
    gated: List[str]
    free: List[str]
    paths: Set[str]
    deletes: int = 0                                           # free files deleted or emptied, when that made the change gated
    batch: int = 0                                             # free files this change deletes or empties
    blocked: List[Tuple[str, str]] = field(default_factory=list)   # (name, kind): incoming content that trips the blocking scan
    scan_failed: bool = False                                  # the incoming scan could not finish


def _diff_records(brain: core.Brain, head: Optional[str], target: str) -> Optional[List[Tuple[str, str, str]]]:
    """(path, old_mode, new_mode) for every path the merge of `target` could change.

    Renames are not detected (both sides of a rename are listed) and every merge base is
    used, so a criss-cross history cannot hide a change. None when it cannot be computed.
    """
    recs: List[Tuple[str, str, str]] = []
    if head is None:
        rc, out, _ = brain.git("ls-tree", "-r", "-z", "--full-tree", target)
        if rc != 0:
            return None
        for item in out.split("\0"):
            meta, _, path = item.partition("\t")
            bits = meta.split()
            if path and bits:
                recs.append((path, "000000", bits[0]))
        return recs
    rc, out, _ = brain.git("merge-base", "--all", head, target)
    bases = out.split()
    if rc != 0 or not bases:
        return None
    for base in bases:
        rc, out, _ = brain.git("diff", "--raw", "--no-renames", "--no-ext-diff", "--ignore-submodules=none",
                               "-z", base, target, "--")
        if rc != 0:
            return None
        toks = out.split("\0")
        i = 0
        while i < len(toks):
            tok = toks[i]
            i += 1
            if not tok.startswith(":"):
                continue
            bits = tok[1:].split(" ")
            if len(bits) < 5 or i >= len(toks):
                return None
            recs.append((toks[i], bits[0], bits[1]))
            i += 1
    return recs


def _rolling_deletes(brain: core.Brain) -> int:
    """Free files deleted by remote changes merged in the last 24 hours (`.local/remote-deletions`)."""
    now = time.time()
    total = 0
    try:
        raw = (brain.local / DELETIONS_FILE).read_bytes().decode("utf-8", "replace")
    except OSError:
        return 0
    for ln in raw.splitlines():
        bits = ln.split()
        if len(bits) == 2 and bits[0].isdigit() and bits[1].isdigit() and now - int(bits[0]) <= DELETIONS_WINDOW:
            total += int(bits[1])
    return total


def _record_deletions(brain: core.Brain, count: int) -> None:
    if count <= 0:
        return
    now = int(time.time())
    keep: List[str] = []
    try:
        raw = (brain.local / DELETIONS_FILE).read_bytes().decode("utf-8", "replace")
        for ln in raw.splitlines():
            bits = ln.split()
            if len(bits) == 2 and bits[0].isdigit() and bits[1].isdigit() and now - int(bits[0]) <= DELETIONS_WINDOW:
                keep.append("%s %s" % (bits[0], bits[1]))
    except OSError:
        pass
    keep.append("%d %d" % (now, count))
    try:
        core.atomic_write(brain.ensure_local() / DELETIONS_FILE, "\n".join(keep) + "\n")
    except OSError:
        pass


def _emptied(brain: core.Brain, target: str, cands: Set[str]) -> Optional[Set[str]]:
    """The candidate paths whose content in `target` is empty or whitespace-only (one git process)."""
    rc, out, _ = brain.git(LITERAL, "grep", "-a", "-z", "-L", "-e", "[^[:space:]]", target, "--",
                           "notes", "me", "decisions", "machines", "open.md")
    if rc not in (0, 1):
        return None
    prefix = target + ":"
    found = {x[len(prefix):] for x in out.split("\0") if x.startswith(prefix)}
    return found & cands


def _classify(brain: core.Brain, head: Optional[str], target: str) -> Optional[_Class]:
    recs = _diff_records(brain, head, target)
    if recs is None:
        return None
    kind: Dict[str, str] = {}
    deleted: Set[str] = set()
    rank = {"free": 0, "gated": 1, "refused": 2}
    for path, om, nm in recs:
        k = _classify_one(path, om, nm)
        if path not in kind or rank[k] > rank[kind[path]]:
            kind[path] = k
        if nm == "000000":
            deleted.add(path)
    # A change that deletes or empties many free files (together with what was merged in the last
    # 24 hours) is not a plain note change.
    gone = {p for p in deleted if kind.get(p) == "free"}
    cands = {p for p, om, nm in recs if om != "000000" and nm == "100644" and kind.get(p) == "free"} - deleted
    rolling = _rolling_deletes(brain)
    if cands:                                # one git process; the count also feeds the rolling record
        emptied = _emptied(brain, target, cands)
        if emptied is None:
            return None
        gone |= emptied
    mass = sorted(gone)
    deletes = 0
    if mass and len(mass) + rolling > MASS_DELETE:
        deletes = len(mass)
        for p in mass:
            kind[p] = "gated"
    return _Class(
        refused=sorted(p for p, k in kind.items() if k == "refused"),
        gated=sorted(p for p, k in kind.items() if k == "gated"),
        free=sorted(p for p, k in kind.items() if k == "free"),
        paths=set(kind),
        deletes=deletes,
        batch=len(mass),
    )


_FULL_SHA_RE = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")


def _approved(brain: core.Brain, target: str) -> bool:
    """True when the approval file names `target`, or a commit X that is an ancestor of `target`
    with everything in X..target free. Garbage, short shas and unrelated commits never approve."""
    try:
        raw = (brain.local / APPROVED_FILE).read_bytes().decode("utf-8", "replace")
    except OSError:
        return False
    cands: List[str] = []
    for ln in raw.splitlines():
        x = ln.strip().lower()
        if _FULL_SHA_RE.fullmatch(x) and x not in cands:
            cands.append(x)
    if target.lower() in cands:
        return True
    for x in cands[:5]:
        if _rev(brain, x) != x:
            continue
        rc, _, _ = brain.git("merge-base", "--is-ancestor", x, target)
        if rc != 0:
            continue
        c = _classify(brain, x, target)
        if c is not None and not c.refused and not c.gated:
            return True
    return False


# How every message about the state of the remote starts. That state changes (an approval, a merge, a
# cleaned history), so a stored copy of such a message goes stale; `is_remote_notice` lets the hooks drop it
# once a run has examined the remote again.
_REMOTE_NOTICE_STARTS = (
    "Remote changes to gated files wait for the owner's approval:",
    "Remote carries paths the brain never accepts:",
    "Remote adds blocked content in ",
    "Remote changes cannot be compared with HEAD",
    "sync: the remote's new commits could not be scanned in time",
)


def is_remote_notice(line: str) -> bool:
    return str(line).lstrip().startswith(_REMOTE_NOTICE_STARTS)


def _refused_text(refused: List[str]) -> str:
    return ("Remote carries paths the brain never accepts: %s. Nothing was merged. Tell the owner to check the "
            "GitHub account; do not approve or merge by hand." % _names(refused))


def _blocked_text(blocked: List[Tuple[str, str]]) -> str:
    names: List[str] = []
    kinds: List[str] = []
    for name, kind in blocked:
        if name not in names:
            names.append(name)
        if kind not in kinds:
            kinds.append(kind)
    return ("Remote adds blocked content in %s (%s). Nothing was merged. Tell the owner to check the GitHub account. "
            "Recovery: on the machine whose history is clean, remove the commit and force-push main; this "
            "machine then syncs normally."
            % (_names(names), _clean(", ".join(sorted(kinds)), 120)))


def _unscanned_text() -> str:
    return ("sync: the remote's new commits could not be scanned in time, so nothing was merged. Retry: lack sync")


def _gate_text(brain: core.Brain, head: Optional[str], target: str, gated: List[str], deletes: int = 0) -> str:
    left = "HEAD..." + target if head else "%s %s" % (EMPTY_TREE, target)
    # `:!notes` hides a whole directory, so paths of the gated class inside the free
    # directories would not be shown: then the owner gets the full diff.
    hidden = any(g.replace("\\", "/").split("/")[0].lower() in ("notes", "me", "decisions", "open.md")
                 for g in gated)
    paths = "" if hidden else " -- . ':!notes' ':!me' ':!decisions' ':!open.md'"
    extra = " It deletes %d files." % deletes if deletes else ""
    return ("Remote changes to gated files wait for the owner's approval: %s.%s Show them: git -C %s diff %s%s ; after they "
            "approve: lack approve remote %s ; then: lack sync . If the change is unexpected, do not approve and "
            "tell the owner to check the GitHub account." % (_names(gated), extra, _root(brain), left, paths, target[:12]))


# ---------------------------------------------------------------- status

_parse_status = core.parse_status


def _status(brain: core.Brain, timeout: Optional[float] = 30,
            report: Optional[dict] = None) -> Optional[List[Tuple[str, List[str]]]]:
    """The validated status listing (see core.git_status): None when it may be incomplete or took over timeout.
    report (optional): gets "timed_out" (git was killed at the timeout), for the hold scan's retry decision."""
    return core.git_status(brain, timeout=timeout, report=report)


def _skip(rel: str) -> bool:
    return rel == core.INDEX_FILE or rel == ".local" or rel.startswith(".local/") or rel.startswith(".git/")


def _settled(brain: core.Brain, rel: str, now: float) -> bool:
    try:
        st = os.lstat(brain.abs(rel))
    except OSError:
        return True      # deleted
    return now - st.st_mtime > core.SETTLE_SECONDS


def _covered(brain: core.Brain, rel: str, last_write: int) -> bool:
    """True when the file has not changed since this session's last traced write (1 s slack).
    A newer mtime means someone else (a shell command, another tool) wrote after the session did."""
    try:
        st = os.lstat(brain.abs(rel))
    except OSError:
        return True      # deleted
    return st.st_mtime <= last_write + OWN_CLAIM_SLACK


def _choose(brain: core.Brain, session: str, entries) -> Tuple[List[str], List[str], List[str]]:
    """Return (paths to commit, unmerged paths, paths never synced).

    A rename entry is taken whole or not at all. A path this session wrote, that no other live
    session claims and that has not changed since the session's last traced write is taken at once;
    a path another live session claims is held back; every other path (unclaimed, claimed by
    both, or changed after this session's last write) is taken when settled.

    Another session's claim holds a path back only while that session's traced write is still the
    newest change to the file. Once someone else has changed or deleted it afterwards the path falls
    to the settle rule. Without this a session that ended without its session-end hook (a killed process,
    a harness with no such hook) would keep every file it ever wrote from being committed after a
    later edit, for as long as its trace looks live.
    """
    last: Dict[str, int] = {}
    if session:
        for ts, kind, val in core.read_trace(brain, session):
            if kind == "write":
                k = _fold(val)
                last[k] = max(last.get(k, 0), ts)
    others: Dict[str, int] = {}
    for rel, ts in core.claims_by_others(brain, session).items():
        k = _fold(rel)
        others[k] = max(others.get(k, 0), ts)
    now = time.time()
    chosen: List[str] = []
    unmerged: List[str] = []
    never: List[str] = []
    for xy, paths in entries:
        if "U" in xy or xy in ("AA", "DD"):
            unmerged.extend(paths)
            continue
        paths = [p for p in paths if not _skip(p)]
        if not paths:
            continue
        bad = [p for p in paths if _refused_path(p)]
        if bad:
            never.extend(bad)
            continue
        ok = True
        for p in paths:
            k = _fold(p)
            mine, theirs = k in last, k in others
            if mine and not theirs and _covered(brain, p, last[k]):
                continue
            # A deleted path cannot be the other session's write any more: someone removed it afterwards, so
            # it falls to the settle rule like any later change (a deletion counts as settled).
            if theirs and not mine and os.path.lexists(brain.abs(p)) and _covered(brain, p, others[k]):
                ok = False
                break
            if not _settled(brain, p, now):       # unclaimed, claimed by both, or written by someone else since
                ok = False
                break
        if ok:
            chosen.extend(paths)
    return sorted(set(chosen)), unmerged, sorted(set(never))


def _local_problem(brain: core.Brain, rel: str) -> Optional[str]:
    """Why a path may not be committed judging by its type on disk; None when fine or absent."""
    try:
        st = os.lstat(brain.abs(rel.rstrip("/")))
    except OSError:
        return None
    if stat.S_ISLNK(st.st_mode):
        return "is a symlink; the brain holds regular text files only (every machine refuses symlinks). Replace it with a real file"
    if stat.S_ISDIR(st.st_mode):
        return "is a directory or a nested git repository; the brain holds regular text files only. Remove the nested repository"
    if not stat.S_ISREG(st.st_mode):
        return "is not a regular file"
    return None


def _read_text(brain: core.Brain, rel: str) -> Optional[str]:
    p = brain.abs(rel)
    try:
        if p.is_symlink() or not p.is_file():
            return None
        # Undecodable bytes become U+FFFD instead of skipping the file, so a secret
        # inside a file that is not clean UTF-8 is still found.
        return p.read_bytes().decode("utf-8", "replace")
    except OSError:
        return None


def _commit_message(brain: core.Brain, paths: List[str]) -> str:
    names = [_clean(p.rsplit("/", 1)[-1]) for p in paths]
    shown = ", ".join(names[:3])
    extra = " +%d" % (len(names) - 3) if len(names) > 3 else ""
    return "%s %s: %s%s" % (brain.host, time.strftime("%Y-%m-%d %H:%M"), shown, extra)


def _pathspec_stdin(paths: List[str]) -> str:
    return "\0".join(paths) + "\0"


# ---------------------------------------------------------------- commit stage

def _under(path: str, held: Set[str]) -> bool:
    """path (folded) is a held path or lies under a held directory ("." holds the whole brain)."""
    if path in held or "." in held:
        return True
    parts = path.split("/")
    return any("/".join(parts[:i]) in held for i in range(1, len(parts)))


def _held_worker_writes(brain: core.Brain, entries, holds: List[core.Hold],
                        tks: List[core.Takeover]) -> Optional[Set[str]]:
    """Folded paths a worker session wrote that no lead session has taken over, plus taken-over paths whose
    content changed since the takeover (a worker write after it): no sync commits them, whoever runs it and however
    settled they are (the summary names them for the lead). A held directory covers every dirty path beneath it.
    holds are the records read before the status snapshot: a record with nothing dirty at or beneath its path
    (committed by hand, reverted) is forgotten; one created after the snapshot is not among them and stays. None
    when any record cannot be trusted: it may hold anything, so nothing is committed while it exists."""
    if core.unknown_holds(holds) or any(t.path is None for t in tks):
        return None
    dirty = {_fold(p) for _xy, ps in entries for p in ps}
    held = _changed_takeovers(brain, tks)
    recorded = core.worker_writes(brain, holds)
    clean_tks = {t.id for t in tks if t.path is not None and _fold(t.path) not in dirty}
    if clean_tks:
        core.release_takeovers(brain, clean_tks)
    if not recorded:
        return held
    rec = {_fold(r) for r in recorded}
    covered = {d for d in dirty if _under(d, rec)}
    gone = [r for r in recorded if not any(_under(d, {_fold(r)}) for d in covered)]
    if gone:
        core.release_worker_writes(brain, gone, ids={h.id for h in holds})
    return held | {_fold(r) for r in recorded if _fold(r) not in {_fold(g) for g in gone}}


def _changed_takeovers(brain: core.Brain, tks: List[core.Takeover]) -> Set[str]:
    """Folded taken-over paths whose content no longer has the hash recorded at the takeover."""
    return {_fold(p) for p, t in core.latest_takeovers(tks).items() if core.takeover_changed(brain, t)}


def _held_now(brain: core.Brain, paths: List[str]) -> List[str]:
    """paths minus any a worker registered in the meantime or that changed since their takeover (checked again
    right before staging and committing); nothing at all while an untrusted record exists."""
    holds = core.worker_holds(brain)
    tks = core.takeovers(brain)
    if core.unknown_holds(holds) or any(t.path is None for t in tks):
        return []
    held = {_fold(r) for r in core.worker_writes(brain, holds)} | _changed_takeovers(brain, tks)
    return [p for p in paths if not _under(_fold(p), held)]


UNKNOWN_HOLD_MSG = ("not committed: a worker hold record cannot be trusted (%s: unreadable, partial or malformed); it "
                    "may hold any brain path, so nothing is committed while it exists. Inspect the worker's changes, "
                    "then delete the record file(s) under %s")
CHANGED_TAKEOVER_MSG = ("not committed: %s changed after a lead session took it over from a worker (a later worker "
                        "write?). Review it, then write it again with a file tool to take it over.")


def _untrusted(brain: core.Brain, holds: List[core.Hold], tks: List[core.Takeover]) -> str:
    names = core.unknown_holds(holds) + [t.id for t in tks if t.path is None]
    return ", ".join(names)[:200]


def _settle_takeovers(brain: core.Brain, tks: List[core.Takeover], committed: List[str]) -> None:
    """Forget the takeover records (read before the snapshot) of paths now committed (checked unchanged right before
    staging)."""
    done = {_fold(p) for p in committed}
    names = {t.id for t in tks if t.path is not None and _fold(t.path) in done}
    if names:
        core.release_takeovers(brain, names)


def _commit_stage(brain: core.Brain, session: str, res: SyncResult, run: _Run) -> bool:
    """Commit this run's files. Returns False when pushing must not happen."""
    holds = core.worker_holds(brain)                     # read before the snapshot (see _held_worker_writes)
    tks = core.takeovers(brain)
    entries = _status(brain)
    if entries is None:
        res.messages.append("git status failed in %s; run: git -C %s status" % (_root(brain), _root(brain)))
        return True
    held = _held_worker_writes(brain, entries, holds, tks)
    if held is None:
        res.messages.append(UNKNOWN_HOLD_MSG % (_untrusted(brain, holds, tks), brain.local))
        return True
    changed = _changed_takeovers(brain, tks)
    if changed:
        res.messages.append(CHANGED_TAKEOVER_MSG % _names(sorted(changed)))
    if held:
        entries = [(xy, ps) for xy, ps in entries if not any(_under(_fold(p), held) for p in ps)]
    paths, unmerged, never = _choose(brain, session, entries)
    if unmerged:
        res.messages.append("unmerged paths without a merge in progress: %s. Resolve them: git -C %s status"
                            % (_names(sorted(set(unmerged))), _root(brain)))
    if never and not run.quick:
        res.messages.append("not committed: %s: this kind of path is never synced (harness config, instruction "
                            "files, bare names the other machine refuses). Move it out of the brain or add it to "
                            ".gitignore." % _names(never))
    # blocking scan
    clean: List[str] = []
    for rel in paths:
        why = _local_problem(brain, rel)
        if why:
            res.blocked.append(rel)
            res.messages.append("not committed: %s: %s" % (_clean(rel), why))
            continue
        text = _read_text(brain, rel)
        if text is not None and "\0" in text:
            res.blocked.append(rel)
            res.messages.append("not committed: %s: binary or UTF-16 content; the brain is UTF-8 text only. "
                                "Re-save it as UTF-8." % _clean(rel))
            continue
        findings = [f for f in check.scan_blocking(rel, text) if f.blocking] if text is not None else []
        if findings:
            res.blocked.append(rel)
            for f in findings:
                res.messages.append("not committed: %s: %s" % (_clean(rel), " ".join(f.message.split())))
        else:
            clean.append(rel)
    # add + commit only these paths; entries staged by others stay out
    clean = _held_now(brain, clean)
    if not clean:
        return True
    if _head(brain) == HEAD_ERROR:                # HEAD not established: stage and commit nothing
        res.messages.append("not committed: git could not establish HEAD (timeout, failure or a diagnostic); "
                            "nothing was committed or pushed. Check: git -C %s status, then: lack sync"
                            % _root(brain))
        return False
    run.touch()
    rc, tracked_out, _ = brain.git("ls-files", "-z")
    tracked = set(tracked_out.split("\0")) if rc == 0 else set()
    to_add = [p for p in clean if os.path.lexists(brain.abs(p)) or p in tracked]
    if to_add:
        rc, out, err = brain.git(LITERAL, "add", "-A", "--pathspec-from-file=-", "--pathspec-file-nul",
                                 stdin=_pathspec_stdin(to_add))
        if rc != 0:
            res.messages.append("git add failed (%s); run: lack sync" % _line(err or out))
            return True
    rc, out, _ = brain.git("diff", "--cached", "--no-renames", "--name-only", "-z")
    staged = set(out.split("\0")) if rc == 0 else set()
    to_commit = _held_now(brain, [p for p in clean if p in staged])
    if not to_commit:
        return True
    rc, out, err = brain.git(LITERAL, "commit", "-q", "-m", _commit_message(brain, to_commit), "--only",
                             "--pathspec-from-file=-", "--pathspec-file-nul",
                             stdin=_pathspec_stdin(to_commit))
    if rc != 0:                                  # failed or timed out: the state is unknown; no remote step
        res.messages.append("git commit failed or timed out (%s); nothing was pushed. Run: lack sync"
                            % _line(err or out))
        return False
    # No post-commit verification or rollback: sync never rewrites a ref after committing. Content that
    # changed after the scan reaches the commit as it is; the push scan checks every unpushed line first.
    res.committed.extend(to_commit)
    _settle_takeovers(brain, tks, to_commit)
    return True


# ---------------------------------------------------------------- push scan

def _parse_added(log_out: str) -> Dict[Tuple[str, str], List[str]]:
    """Lines added per (commit, file) from `git log -p`; combined (merge) hunks count only lines new to every parent."""
    files: Dict[Tuple[str, str], List[str]] = {}
    commit, fname, ncols, in_hunk = "", "", 1, False
    for ln in log_out.split("\n"):
        if ln.startswith("COMMIT:"):
            commit, fname, in_hunk = ln[7:].strip(), "", False
            continue
        if ln.startswith("diff --cc ") or ln.startswith("diff --combined "):
            fname, in_hunk = ln.split(" ", 2)[2], False
            continue
        if ln.startswith("diff --git "):
            rest = ln[11:]
            i = rest.rfind(" b/")
            fname, in_hunk = (rest[i + 3:] if i >= 0 else rest), False
            continue
        if ln.startswith("@@"):
            m = re.match(r"^(@{2,}) ", ln)
            ncols = len(m.group(1)) - 1 if m else 1
            in_hunk = True
            continue
        if not in_hunk or ln.startswith("\\"):
            continue
        if ln[:ncols] == "+" * ncols and len(ln) >= ncols:
            files.setdefault((commit, fname.strip('"')), []).append(ln[ncols:])
    return files


_HEADER_RE = re.compile(r"([0-9a-f]{40}|[0-9a-f]{64})\n")
MAX_HITS = 40


def _kind(f) -> str:
    """A short stable name for a blocking finding (the code field is "blocking" for all of them)."""
    msg = f.message.lower()
    for start, name in (("secret", "secret-like text"), ("git conflict", "conflict marker"),
                        ("hidden unicode", "hidden unicode"), ("nul", "binary"), ("control", "control character")):
        if msg.startswith(start):
            return name
    return "blocked text"


def _blocking(rel: str, text: str) -> List[str]:
    return [_kind(f) for f in check.scan_blocking(rel, text) if f.blocking]


def _parse_meta(out: str) -> Optional[List[Tuple[str, str, List[Tuple[str, List[str]]]]]]:
    """Parse `git log -z --raw --format=%H%n%an%n%ae%n%cn%n%ce%n%B`: [(sha, "author\nemail\ncommitter\nemail\nmessage", [(path, modes)])].

    The tokens are NUL separated and a commit message cannot hold a NUL, so a hostile message
    or path cannot forge a record boundary: a header token always starts with a full hex sha and
    a path is only ever read as the token after its raw record. None on anything unexpected.
    """
    toks = out.split("\0")
    res: List[Tuple[str, str, List[Tuple[str, List[str]]]]] = []
    i = 0
    while i < len(toks):
        t = toks[i]
        i += 1
        body = t[1:] if t.startswith("\n") else t
        if body.startswith(":") and res:
            n = len(body) - len(body.lstrip(":"))
            modes = body[n:].split(" ")[: n + 1]
            if i >= len(toks) or len(modes) != n + 1:
                return None
            res[-1][2].append((toks[i], modes))
            i += 1
            continue
        if not t.strip():
            continue
        m = _HEADER_RE.match(t)
        if not m:
            return None
        res.append((m.group(1), t[m.end():], []))
    return res


def _log_meta(brain: core.Brain, rng: str):
    """(error, meta) for the commits in `rng`: messages, author fields and every changed path with its modes."""
    # `--root` so `log.showRoot=false` or an orphan root commit cannot hide content; committer fields too.
    rc, out, err = brain.git("log", "-z", "--raw", "--root", "--cc", "--no-renames", "--no-abbrev", "--no-ext-diff",
                             "--no-textconv", "--no-mailmap", "--no-notes", "--no-show-signature",
                             "--format=%H%n%an%n%ae%n%cn%n%ce%n%B", rng, "--", timeout=SCAN_TIMEOUT)
    if rc != 0:
        return _line(err or out), None
    meta = _parse_meta(out)
    if meta is None:
        return "unreadable git log output", None
    return None, meta


def _scan_range(brain: core.Brain, rng: str):
    """Scan everything the commits in `rng` carry, with a fixed number of git processes (two).

    Returns (error, hits, meta): hits are (commit, what, kind) for text that trips the blocking
    scan (added lines, commit messages and author fields, path names), meta is `_log_meta`'s list.
    `what` never repeats the matched text.
    """
    err, meta = _log_meta(brain, rng)
    if meta is None:
        return err, [], []
    hits: List[Tuple[str, str, str]] = []
    seen: Set[str] = set()
    for sha, head_text, paths in meta:
        for k in _blocking("(commit message)", head_text):
            hits.append((sha, "(commit message or author)", k))
        for path, _modes in paths:
            if path in seen:
                continue
            seen.add(path)
            kinds = _blocking(path, path)
            if "\n" in path or "\r" in path:
                kinds.append("control character")
            for k in kinds:
                hits.append((sha, "(a path name)", k))
        if len(hits) > MAX_HITS:
            return None, hits, meta
    rc, out, err = brain.git("log", "-p", "--root", "--cc", "--no-color", "--no-ext-diff", "--no-textconv", "--text",
                             "--no-renames", "-U0", "--format=COMMIT:%H", rng, "--", timeout=SCAN_TIMEOUT)
    if rc != 0:
        return _line(err or out), [], []
    for (commit, fname), lines in _parse_added(out).items():
        text = "\n".join(lines) + "\n"
        # NUL anywhere in an added line (UTF-16, binaries): `--text` prints it, so no per-blob git call.
        kinds = ["binary"] if "\0" in text else _blocking(fname, text)
        for k in kinds:
            hits.append((commit, fname, k))
        if len(hits) > MAX_HITS:
            break
    return None, hits, meta


def _scan_unpublished(brain: core.Brain, head: str, origin: Optional[str]) -> Optional[str]:
    """Scan everything a push of `head` would publish. None when clean, else the refusal message."""
    cache = brain.local / PUSH_SCANNED_FILE
    stamp = "%s %s" % (head, origin or "-")
    try:
        if cache.read_text(encoding="utf-8").strip() == stamp:
            return None
    except OSError:
        pass
    rng = "%s..%s" % (origin, head) if origin else head
    fail = "not pushed: could not scan the commits to publish (%s); run: lack sync"
    err, hits, meta = _scan_range(brain, rng)
    if err is not None:
        return fail % err
    # Paths the brain never carries must not leave this machine either (the other side would refuse
    # them and stay wedged until someone rewrites the history).
    refused = sorted({path for _sha, _t, paths in meta for path, modes in paths
                      if _classify_modes(path, modes) == "refused"})
    if refused:
        return ("not pushed: local history contains paths the brain never carries: %s. Remove them from history "
                "(git rm --cached, then amend or rebase), then: lack sync ." % _names(refused))
    if hits:
        return _hit_message(*hits[0])
    try:
        core.atomic_write(brain.ensure_local() / PUSH_SCANNED_FILE, stamp + "\n")
    except OSError:
        pass
    return None


def _hit_message(commit: str, fname: str, kind: str) -> str:
    what = fname if fname.startswith("(") else _q(fname)
    return ("not pushed: commit %s adds blocked content in %s (%s). Remove it from history before syncing (the "
            "brain must never publish it); tell the owner." % (_clean(commit[:8]), what, _clean(kind, 40)))


def _scan_incoming(brain: core.Brain, head: Optional[str], target: str, cls: _Class) -> None:
    """Scan what merging `target` would bring in exactly like outgoing text; fills cls.blocked / cls.scan_failed."""
    rng = "%s..%s" % (head, target) if head else target
    err, hits, _meta = _scan_range(brain, rng)
    if err is not None:
        cls.scan_failed = True
        return
    for sha, what, kind in hits:
        if what == "(commit message or author)":
            name = "commit message of %s" % sha[:8]
        elif what == "(a path name)":
            name = "a path name in commit %s" % sha[:8]
        else:
            name = what
        cls.blocked.append((name, kind))


def _assess(brain: core.Brain, head: Optional[str], target: str) -> Optional[_Class]:
    """Classification plus the incoming scan. None when the change cannot be compared with HEAD."""
    cls = _classify(brain, head, target)
    if cls is None:
        return None
    if not cls.refused:
        _scan_incoming(brain, head, target, cls)
    return cls


# ---------------------------------------------------------------- remote stage

def _remote_stage(brain: core.Brain, res: SyncResult, run: _Run) -> None:
    rc, url, _ = brain.git("remote", "get-url", "origin")
    if rc != 0:
        return                                   # normal before the repo is published
    from . import init
    m = init.ORIGIN_RE.match(url.strip())
    if m and init.is_upstream((m.group(1), m.group(2))):
        res.messages.append("origin is the public Lack template (github.com/%s): nothing is fetched or pushed. "
                            "Point origin at your own private repository." % core.UPSTREAM_REPO)
        return
    head = _head_sha(brain)
    origin = _rev(brain, REMOTE_REF)
    if run.quick:
        if head is None:
            return
        if origin is not None:
            rc, out, _ = brain.git("rev-list", "%s..%s" % (origin, head), "-n", "1")
            if rc == 0 and not out.strip():
                return                           # nothing to push; no network in quick mode
    run.step()
    rc, _, _ = brain.git(*NET_OPTS, "fetch", "-q", "--no-tags", "--no-recurse-submodules", "origin", "main",
                         timeout=NET_TIMEOUT)
    if rc != 0:
        if origin is not None or head is None:
            return                               # offline; retried on the next run
        run.step()
        rc, out, _ = brain.git(*NET_OPTS, "ls-remote", "origin", "refs/heads/main", timeout=NET_TIMEOUT)
        if rc != 0 or out.strip():
            return                               # unreachable, or main exists and the fetch failed
        _push(brain, res, run)                   # reachable remote without main: first push
        return
    target = _rev(brain, REMOTE_REF)
    if target is None:
        _push(brain, res, run)
        return
    head = _head(brain)
    if head == HEAD_ERROR:
        res.messages.append("git could not establish HEAD (timeout or failure); nothing was merged or pushed. "
                            "Check: git -C %s status, then: lack sync" % _root(brain))
        return
    head = head if _is_sha(head) else None
    needs_merge = True
    if head is not None:
        rc, _, _ = brain.git("merge-base", "--is-ancestor", target, head)
        if rc == 0:
            needs_merge = False
            run.noticed = True
        elif rc != 1:
            res.messages.append("cannot compare with origin/main (%s); run: git -C %s fetch origin main"
                                % ("git exit %d" % rc, _root(brain)))
            return
    if needs_merge:
        if not _merge_step(brain, head, target, res, run):
            return
    _push(brain, res, run)


def _untracked_clash(brain: core.Brain, incoming: Set[str]) -> Optional[List[str]]:
    """Incoming paths that exist locally as untracked or ignored files (or in their way). None: could not tell."""
    rc1, o1, _ = brain.git("ls-files", "-z", "-o", "--exclude-standard")
    rc2, o2, _ = brain.git("ls-files", "-z", "-o", "-i", "--exclude-standard")
    if rc1 != 0 or rc2 != 0:
        return None
    files = {_fold(x) for x in (o1 + o2).split("\0") if x}
    dirs: Set[str] = set()
    for f in files:
        parts = f.split("/")
        for i in range(1, len(parts)):
            dirs.add("/".join(parts[:i]))
    hits = []
    for n in sorted(incoming):
        parts = _fold(n).split("/")
        if any("/".join(parts[:i]) in files for i in range(1, len(parts) + 1)) or "/".join(parts) in dirs:
            hits.append(n)
    return hits


def _merge_step(brain: core.Brain, head: Optional[str], target: str, res: SyncResult, run: _Run) -> bool:
    """Classify, gate, then merge exactly `target`. Returns True when the merge is done."""
    cls = _assess(brain, head, target)
    run.noticed = True
    if cls is None:
        res.messages.append("Remote changes cannot be compared with HEAD (unrelated or missing history), so nothing "
                            "was merged. Show the owner: git -C %s log --oneline -5 %s ; do not approve unless they "
                            "confirm." % (_root(brain), target[:12]))
        return False
    notice = _decide(brain, head, target, cls)
    res.notice = notice
    if notice:
        if not (run.quick and cls.scan_failed and not cls.refused and not cls.blocked):
            res.messages.append(notice)
        return False
    clash = _untracked_clash(brain, cls.paths)
    if clash is None:
        res.messages.append("sync: merge postponed, could not list local untracked files. Retry: lack sync")
        return False
    if clash:
        res.messages.append("sync: merge postponed, incoming changes would overwrite local untracked files: %s. "
                            "Move or commit them, then: lack sync ." % _names(clash))
        return False
    run.step()
    try:
        # No rename detection: a remote edit must never be applied to a path this side renamed
        # into a gated directory.
        rc, out, err = brain.git(*MERGE_OPTS, "merge", "-q", "--no-edit", "-X", "no-renames",
                                 "-m", "Merge origin/main (%s)" % target[:8], target)
        if rc == 0 and not _merge_in_progress(brain):
            res.merged = True
            if not cls.deletes:                  # a batch the owner approved does not count against the free ones
                _record_deletions(brain, cls.batch)
            try:
                os.remove(brain.local / APPROVED_FILE)
            except OSError:
                pass
            try:
                from . import index
                index.write_index(brain)
            except Exception as e:  # the index is regenerated on the next merge or `lack index`
                res.messages.append("index not regenerated (%s); run: lack index" % type(e).__name__)
            return True
        if _merge_in_progress(brain):
            rc2, uout, _ = brain.git("diff", "--name-only", "--diff-filter=U", "-z")
            files = sorted({x for x in uout.split("\0") if x})
            clean = _abort_merge(brain)
            res.messages.append(
                "Sync conflict in %s. Run: git -C %s merge -X no-renames %s , resolve, commit in the same turn, then: "
                "lack sync ." % (_names(files) if files else "(unknown files)", _root(brain), target))
            if not clean:
                res.messages.append("merge could not be aborted; run: git -C %s merge --abort" % _root(brain))
            return False
        # No merge started: git refused. Report the dirty paths the merge would have overwritten.
        dirty: Set[str] = set()
        for _xy, paths in (_status(brain) or []):
            dirty.update(paths)
        overlap = sorted(cls.paths & dirty)
        if overlap:
            res.messages.append("Merge postponed: uncommitted local changes in %s would be overwritten; the session "
                                "that owns them will commit them. Retry: lack sync" % _names(overlap))
        else:
            res.messages.append("Merge postponed: git refused it (%s). Retry: lack sync" % _line(err or out))
        return False
    finally:
        _abort_merge(brain)                      # never leave the repo mid-merge, whatever happened


def _push(brain: core.Brain, res: SyncResult, run: _Run) -> None:
    head = _head_sha(brain)
    if head is None:
        return
    origin = _rev(brain, REMOTE_REF)
    if origin is not None:
        rc, out, _ = brain.git("rev-list", "%s..%s" % (origin, head), "-n", "1")
        if rc == 0 and not out.strip():
            return
    run.step()
    refusal = _scan_unpublished(brain, head, origin)
    if refusal:
        res.messages.append(refusal)
        return
    run.step()
    # Push the sha that was scanned, not whatever HEAD is by now.
    rc, _, _ = brain.git(*NET_OPTS, "push", "-q", "origin", "%s:refs/heads/main" % head, timeout=NET_TIMEOUT)
    if rc == 0:
        res.pushed = True
    else:
        res.messages.append("push failed (will retry on the next sync; check network/auth if it persists)")


# ---------------------------------------------------------------- public: sync

def sync(brain: core.Brain, session: str = "", quick: bool = False, budget: Optional[float] = None) -> SyncResult:
    """One sync run. `budget` (seconds) replaces BUDGET_SECONDS for this call."""
    res = SyncResult()
    run = _Run(brain, quick, budget)
    try:
        _sync(brain, session, quick, res, run)
    except _Stop:
        if not quick:
            res.messages.append("sync: stopped early (time budget); will continue on the next run.")
    except Exception as e:  # a hook must never crash the agent
        try:
            _abort_merge(brain)
        except Exception:
            pass
        res.messages.append("sync failed (%s: %s); local commits are untouched. Run: lack sync"
                            % (type(e).__name__, _clean(" ".join(str(e).split()), 150)))
    # An unscanned remote is not an examined one: what an earlier run found may still be true.
    res.noticed = run.noticed and res.notice != _unscanned_text()
    return res


def _clear_stale_index_lock(brain: core.Brain, res: SyncResult) -> None:
    """A killed git leaves .git/index.lock and wedges every later run; remove it once it is clearly dead."""
    p = _git_path(brain, "index.lock")
    try:
        st = os.lstat(str(p))
        if not stat.S_ISREG(st.st_mode) or time.time() - st.st_mtime <= STALE_INDEX_LOCK:
            return
        os.remove(str(p))
    except OSError:
        return
    res.messages.append("sync: removed a stale .git/index.lock (older than 10 minutes; a killed git leaves it).")


def _branch_problem(brain: core.Brain) -> Optional[str]:
    """What HEAD is when it is not `main` (a branch name, "a detached HEAD", or BRANCH_UNKNOWN when git gives no
    clean answer); None only when git confirms it is main."""
    ref = _symbolic_head(brain)
    if ref is None:
        return BRANCH_UNKNOWN
    if ref == HEAD_DETACHED:
        return "a detached HEAD"
    if ref == "refs/heads/main":
        return None
    return _clean(ref[len("refs/heads/"):]) or "an unnamed branch"


BRANCH_UNKNOWN = "a branch git could not establish"


def _abort_killed_merge(brain: core.Brain, res: SyncResult) -> None:
    """A merge with no conflicts that has sat unfinished for 30 minutes was killed (hook timeout): abort it."""
    try:
        if any(_git_path(brain, n).exists() for n in ("rebase-merge", "rebase-apply")):
            return
        mh = _git_path(brain, "MERGE_HEAD")
        if not mh.exists() or time.time() - os.lstat(str(mh)).st_mtime <= STALE_MERGE:
            return
    except OSError:
        return
    rc, out, _ = brain.git("diff", "--name-only", "--diff-filter=U")
    if rc != 0 or out.strip():
        return                                   # being resolved, not killed
    if _abort_merge(brain):
        res.messages.append("sync: aborted a merge that had sat unfinished for over 30 minutes with nothing to "
                            "resolve (a killed run leaves it); local commits are untouched.")


def _sync(brain: core.Brain, session: str, quick: bool, res: SyncResult, run: _Run) -> None:
    if not _is_work_tree(run.b):
        res.messages.append("%s is not a git work tree; run: git -C %s init" % (_root(brain), _root(brain)))
        return
    with brain.lock("sync", stale_seconds=120, wait_seconds=LOCK_WAIT_SECONDS) as got:
        if not got:
            if not quick:
                res.messages.append("another sync is running; try again in a minute: lack sync")
            return
        b = run.b
        _clear_stale_index_lock(b, res)
        _abort_killed_merge(b, res)
        if _in_progress(b):
            res.messages.append("A merge or rebase is unfinished in %s. Either abort it (git -C %s merge --abort, or "
                                "git -C %s rebase --abort) or resolve it and commit; then run: lack sync"
                                % (_root(brain), _root(brain), _root(brain)))
            return
        branch = _branch_problem(b)
        if branch == BRANCH_UNKNOWN:
            res.messages.append("sync skipped: git could not establish which branch the brain is on (timeout, "
                                "failure or a diagnostic); nothing was committed or pushed. Check: git -C %s status"
                                % _root(brain))
            return
        if branch:
            if not quick:
                res.messages.append("sync skipped: the brain is on %s, not main. Run: git -C %s checkout main"
                                    % (branch, _root(brain)))
            return
        if not _commit_stage(b, session, res, run):
            return
        _remote_stage(b, res, run)
        if not run.noticed and not quick and run.b.remaining() >= 2:
            res.notice = gate_notice(b)          # offline or stale fetch: the notice of what is already fetched


# ---------------------------------------------------------------- public: gate

def _fetched_state(brain):
    """(head, target, class) for the fetched origin/main, or None when there is nothing to merge."""
    target = _rev(brain, REMOTE_REF)
    if target is None:
        return None
    head = _head(brain)
    if head == HEAD_ERROR:
        return None
    head = head if _is_sha(head) else None           # the sha established above (None: confirmed unborn)
    if head is not None:
        rc, _, _ = brain.git("merge-base", "--is-ancestor", target, head)
        if rc == 0:
            return None
    return head, target, _assess(brain, head, target)


def pending_remote(brain: core.Brain) -> List[str]:
    """Refused, blocked and gated-unapproved paths of the already-fetched origin/main. No network."""
    try:
        g = _budgeted(brain)
        st = _fetched_state(g)
        if st is None or st[2] is None:
            return []
        _head_sha, target, cls = st
        out = list(cls.refused)
        out.extend(n for n, _k in cls.blocked)
        if cls.scan_failed:
            out.append("(remote history not scanned)")
        if cls.gated and not _approved(g, target):
            out.extend(cls.gated)
        return out
    except Exception:
        return []


def _decide(brain, head: Optional[str], target: str, cls: _Class) -> str:
    """The notice for an assessed remote: refused, blocked, unscanned or gated-unapproved; "" when it may merge."""
    if cls.refused:
        return _refused_text(cls.refused)
    if cls.blocked:
        return _blocked_text(cls.blocked)
    if cls.scan_failed:
        return _unscanned_text()
    if cls.gated and not _approved(brain, target):
        return _gate_text(brain, head, target, cls.gated, cls.deletes)
    return ""


def gate_notice(brain: core.Brain) -> str:
    """The message sync gives for the current origin/main ("" when nothing waits). No network.

    `SyncResult.notice` carries the same text from a sync run, without a second assessment.
    """
    try:
        g = _budgeted(brain)
        st = _fetched_state(g)
        if st is None or st[2] is None:
            return ""
        head, target, cls = st
        return _decide(g, head, target, cls)
    except Exception:
        return ""


def approve_remote(brain: core.Brain, sha: str) -> str:
    """Record approval of the fetched origin/main, only when `sha` is a prefix of its current sha."""
    try:
        g = _budgeted(brain)
        st = _fetched_state(g)
        if st is None:
            return "nothing to approve"
        _head_sha, target, cls = st
        if cls is None:
            return ("not approved: origin/main cannot be compared with HEAD (unrelated or missing history). "
                    "Tell the owner to check the GitHub account.")
        if cls.refused:
            return "not approved: " + _refused_text(cls.refused)
        if cls.blocked:
            return "not approved: " + _blocked_text(cls.blocked)
        if cls.scan_failed:
            return "not approved: " + _unscanned_text()
        if not cls.gated or _approved(g, target):
            return "nothing to approve"
        given = (sha or "").strip().lower()
        if not re.fullmatch(r"[0-9a-f]{8,64}", given) or not target.lower().startswith(given):
            return ("not approved: origin/main is now %s, not %s. Show the owner the new diff first."
                    % (target[:12], _clean(sha or "", 40) or "(none)"))
        core.atomic_write(brain.ensure_local() / APPROVED_FILE, target + "\n")
        return "approved %s: %s" % (target[:8], _names(cls.gated))
    except Exception as e:
        return "approve failed (%s); run: lack approve remote <sha>" % type(e).__name__


# ---------------------------------------------------------------- public: rules review ledger

def _rules_hash(brain: core.Brain) -> str:
    h = hashlib.sha256()
    base = brain.root / "rules"
    rels: List[str] = []
    links: List[str] = []
    for dp, dn, fn in os.walk(str(base)):
        for f in fn:
            rels.append(Path(os.path.join(dp, f)).relative_to(base).as_posix())
        for name in list(dn) + list(fn):
            p = os.path.join(dp, name)
            if os.path.islink(p):
                links.append(Path(p).relative_to(base).as_posix())
    for rel in sorted(rels):
        try:
            data = (base / rel).read_bytes()
        except OSError:
            data = b""
        h.update(rel.encode("utf-8"))
        h.update(b"\0")
        h.update(data)
        h.update(b"\0")
    for rel in sorted(set(links)):       # symlinks (also to directories) are part of the state
        try:
            tgt = os.readlink(str(base / rel))
        except OSError:
            tgt = "?"
        h.update(b"L\0" + rel.encode("utf-8", "replace") + b"\0" + tgt.encode("utf-8", "replace") + b"\0")
    return h.hexdigest()


def _rules_listing(brain: core.Brain) -> str:
    base = brain.root / "rules"
    rows: List[str] = []
    for dp, dn, fn in os.walk(str(base)):
        for name in list(dn) + list(fn):
            p = os.path.join(dp, name)
            rel = _clean(Path(p).relative_to(brain.root).as_posix(), 120)
            try:
                st = os.lstat(p)
            except OSError:
                rows.append("%s (unreadable)" % rel)
                continue
            if stat.S_ISLNK(st.st_mode):
                try:
                    tgt = _clean(os.readlink(p), 120)
                except OSError:
                    tgt = "?"
                rows.append("%s (symlink -> %s)" % (rel, tgt))
            elif stat.S_ISREG(st.st_mode):
                rows.append("%s (%d bytes, mode %o)" % (rel, st.st_size, stat.S_IMODE(st.st_mode)))
    return "\n".join(sorted(rows))


def _rules_state(brain: core.Brain) -> Optional[dict]:
    """Stored state; initialised from the current state when missing; None when unreadable."""
    path = brain.local / RULES_STATE_FILE
    if not path.exists():
        _write_rules_state(brain)
        return {"sha": _head_sha(brain) or "", "hash": _rules_hash(brain)}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("hash"), str):
            return data
    except (OSError, ValueError):
        pass
    return None


def _write_rules_state(brain: core.Brain) -> str:
    sha = _head_sha(brain) or ""
    core.atomic_write(brain.ensure_local() / RULES_STATE_FILE,
                      json.dumps({"sha": sha, "hash": _rules_hash(brain)}) + "\n")
    return sha


def rules_review_pending(brain: core.Brain) -> bool:
    try:
        state = _rules_state(brain)
        if state is None:
            return True                          # unreadable state: fail toward review
        return state["hash"] != _rules_hash(brain)
    except Exception:
        return False


def rules_review_diff(brain: core.Brain) -> str:
    try:
        if not rules_review_pending(brain):
            return ""
        state = _rules_state(brain) or {}
        sha = state.get("sha") if isinstance(state.get("sha"), str) else ""
        parts: List[str] = []
        if sha and re.fullmatch(r"[0-9a-fA-F]{7,64}", sha) and _rev(brain, sha):
            rc, out, _ = brain.git("diff", sha, "--", "rules/")
            if rc == 0 and out.strip():
                parts.append(out)
            # new files not yet tracked do not show in `git diff`
            rc, out, _ = brain.git("ls-files", "-z", "--others", "--exclude-standard", "--", "rules/")
            for rel in sorted(x for x in out.split("\0") if x):
                text = _read_text(brain, rel)
                if text is not None:
                    parts.append("=== new file %s ===\n%s" % (_clean(rel), text))
            if not parts:
                return ("rules/ differs from the last reviewed state but git shows no content diff.\n%s\n"
                        "Content hash changed without a git diff (a symlink or mode change?). Show the owner this "
                        "list; do not acknowledge until they have looked." % (_rules_listing(brain) or "(rules/ is empty)"))
            return "\n".join(parts)
        base = brain.root / "rules"
        for dp, _dn, fn in sorted(os.walk(str(base))):
            for f in sorted(fn):
                rel = brain.rel(os.path.join(dp, f)) or f
                text = _read_text(brain, rel)
                parts.append("=== %s ===\n%s" % (_clean(rel), text if text is not None else "(unreadable)"))
        if parts:
            return "\n".join(parts)
        return ("rules/ is empty or holds only links.\n%s\nContent hash changed without a git diff (a symlink or "
                "mode change?). Show the owner this list; do not acknowledge until they have looked."
                % (_rules_listing(brain) or "(nothing)"))
    except Exception:
        return ""


def rules_review_ack(brain: core.Brain) -> str:
    try:
        sha = _write_rules_state(brain)
        return "rules review acknowledged at %s" % (sha[:8] if sha else "no commit yet")
    except Exception as e:
        return "rules review ack failed (%s); run: lack review --ack" % type(e).__name__
