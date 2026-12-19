"""lacklib.sync: plain git sync for the brain.

One step for every caller (session start, stop hook, `lack sync`): commit every changed brain file, merge
origin/main, push. There are no approval gates: the brain is the owner's private repo. Two checks remain:
a file with a secret-like line, a conflict marker or hidden characters is never committed, and a merge that
does not apply cleanly is aborted and left to the owner. Never raises.
"""
from __future__ import annotations

import os
import time
from dataclasses import dataclass, field
from typing import List, Optional

from . import core

BRANCH = "main"
REMOTE_REF = "refs/remotes/origin/main"
LOCK_WAIT_SECONDS = 5
NET_TIMEOUT = 12
BUDGET_SECONDS = 25          # no network step starts after this much elapsed time
NET_OPTS = ("-c", "http.lowSpeedLimit=1000", "-c", "http.lowSpeedTime=8")
MERGE_OPTS = ("-c", "core.protectNTFS=true", "-c", "core.protectHFS=true")
SKIP_TOP = frozenset((".local", ".git"))


@dataclass
class SyncResult:
    messages: List[str] = field(default_factory=list)
    committed: List[str] = field(default_factory=list)
    blocked: List[str] = field(default_factory=list)
    merged: bool = False
    pushed: bool = False


def _clean(s, limit: int = 80) -> str:
    return core.safe_text(s, limit, quote=False)


def _names(items: List[str], limit: int = 6) -> str:
    shown = ", ".join(_clean(i, 120) for i in items[:limit])
    return shown + (" +%d" % (len(items) - limit) if len(items) > limit else "")


def _in_progress(brain: core.Brain) -> bool:
    git = brain.root / ".git"
    return any((git / n).exists() for n in ("MERGE_HEAD", "rebase-merge", "rebase-apply", "CHERRY_PICK_HEAD"))


def _branch(brain: core.Brain) -> Optional[str]:
    rc, out, _ = brain.git("symbolic-ref", "--quiet", "--short", "HEAD", timeout=10)
    return out.strip() if rc == 0 else None


def _blocking(brain: core.Brain, rel: str) -> bool:
    """True when the file must not be committed (secret-like line, conflict marker, hidden characters, NUL)."""
    from . import check
    path = brain.abs(rel)
    if not path.is_file():
        return False
    try:
        text = path.read_bytes().decode("utf-8", errors="replace")
    except OSError:
        return False
    return bool(check.scan_blocking(rel, text))


def _commit_message(brain: core.Brain, paths: List[str]) -> str:
    names = sorted({os.path.basename(p) for p in paths})
    head = ", ".join(names[:3]) + (" +%d" % (len(names) - 3) if len(names) > 3 else "")
    return "%s %s: %s" % (brain.host, time.strftime("%Y-%m-%d %H:%M"), head)


def _nested_repo(brain: core.Brain, rel: str) -> bool:
    """A directory entry (git status lists a nested repository as `dir/`) or anything holding its own .git."""
    return rel.endswith("/") or (brain.root / rel / ".git").exists()


def _commit(brain: core.Brain, res: SyncResult) -> None:
    status = core.git_status(brain)
    if status is None:
        res.messages.append("lack sync: git status failed; nothing committed.")
        return
    stage: List[str] = []
    for _xy, paths in status:
        record: List[str] = []
        held = False
        for rel in paths:
            if rel.split("/", 1)[0] in SKIP_TOP or rel == core.INDEX_FILE or rel in stage or rel in res.blocked:
                continue
            if _nested_repo(brain, rel):
                continue
            if _blocking(brain, rel):
                res.blocked.append(rel)
                held = True
                continue
            record.append(rel)
        if not held:                     # both halves of a rename wait while either one is blocked
            stage.extend(record)
    for rel in res.blocked:
        res.messages.append("not committed: %s: it has a secret-like line, a conflict marker or hidden characters "
                            "(lack check %s shows where)." % (_clean(rel, 200), _clean(rel, 200)))
    if not stage:
        return
    rc, out, _ = brain.git("ls-files", "-z", timeout=30)
    indexed = set(out.split("\0")) if rc == 0 else set()
    # A path gone from both the work tree and the index (an already staged deletion, a rename's old name) is not
    # a pathspec `git add` accepts; its staged state is committed below as it is.
    to_add = [r for r in stage if os.path.lexists(str(brain.abs(r))) or r in indexed]
    if to_add:
        rc, _, err = brain.git("--literal-pathspecs", "add", "-A", "--pathspec-from-file=-", "--pathspec-file-nul",
                               stdin="\0".join(to_add) + "\0", timeout=30)
        if rc != 0:
            res.messages.append("lack sync: git add failed: %s" % _clean(err.strip(), 200))
            return
    rc, out, _ = brain.git("diff", "--cached", "--name-only", "-z", "--no-renames", timeout=30)
    wanted = set(stage)
    staged = [p for p in out.split("\0") if p and p in wanted] if rc == 0 else []
    if not staged:
        return
    # --only: exactly the vetted paths, never anything else that happens to be staged (a blocked file included).
    rc, _, err = brain.git("--literal-pathspecs", "commit", "-q", "--no-verify", "--only",
                           "-m", _commit_message(brain, staged), "--pathspec-from-file=-", "--pathspec-file-nul",
                           stdin="\0".join(staged) + "\0", timeout=30)
    if rc != 0:
        res.messages.append("lack sync: git commit failed: %s" % _clean(err.strip(), 200))
        return
    res.committed = staged


def _counts(brain: core.Brain) -> Optional[tuple]:
    rc, out, _ = brain.git("rev-list", "--left-right", "--count", "HEAD..." + REMOTE_REF, timeout=10)
    try:
        ahead, behind = (int(x) for x in out.split())
        return (ahead, behind) if rc == 0 else None
    except ValueError:
        return None


def _remote(brain: core.Brain, res: SyncResult, quick: bool, deadline: float) -> None:
    from . import init
    rc, _, _ = brain.git("remote", "get-url", "origin", timeout=10)
    if rc != 0:
        return                                          # a brain without a remote only commits
    if init.is_upstream(init.origin_repo(brain)):
        res.messages.append("origin is the public Lack template (github.com/%s): nothing is fetched or pushed. "
                            "Point origin at your own private repository." % core.UPSTREAM_REPO)
        return
    if quick:
        counts = _counts(brain)
        if counts is not None and counts[0] == 0:
            return                                      # nothing to push: incoming changes wait for session start
    if time.time() > deadline:
        return
    rc, _, err = brain.git(*NET_OPTS, "fetch", "-q", "origin", "+refs/heads/%s:%s" % (BRANCH, REMOTE_REF),
                           timeout=NET_TIMEOUT)
    if rc != 0:
        if time.time() <= deadline and _remote_has_no_main(brain):
            _push(brain, res, deadline)                 # a new, empty private repo: the first push creates main
        elif not quick:
            res.messages.append("lack sync: fetch failed (offline?): %s" % _clean(err.strip(), 160))
        return
    counts = _counts(brain)
    if counts is None:
        return
    ahead, behind = counts
    if behind:
        left = deadline - time.time()
        if left < 5:
            if not quick:
                res.messages.append("lack sync: out of time before merging origin/main; run lack sync again.")
            return
        rc, out, err = brain.git(*MERGE_OPTS, "merge", "--no-edit", "-q", REMOTE_REF, timeout=30)
        if rc != 0:
            _, conflicts, _ = brain.git("diff", "--name-only", "--diff-filter=U", timeout=10)
            brain.git("merge", "--abort", timeout=30)
            files = [c for c in conflicts.split("\n") if c.strip()]
            res.messages.append("lack sync: merging origin/main failed%s; the merge was aborted. Resolve it by hand "
                                "(git -C %s merge origin/main)." % (
                                    (" (conflict in %s)" % _names(files)) if files else
                                    (": %s" % _clean((err or out).strip(), 160)),
                                    _clean(brain.root.as_posix(), 120)))
            return
        res.merged = True
        counts = _counts(brain)
        ahead = counts[0] if counts else ahead
    if ahead:
        _push(brain, res, deadline)


def _remote_has_no_main(brain: core.Brain) -> bool:
    """The remote answers and has no main branch (rc 2 from ls-remote --exit-code)."""
    rc, _, _ = brain.git(*NET_OPTS, "ls-remote", "--exit-code", "--heads", "origin", BRANCH, timeout=NET_TIMEOUT)
    if rc != 2:
        return False
    rc, _, _ = brain.git("rev-parse", "--verify", "-q", "HEAD", timeout=10)
    return rc == 0


def _push(brain: core.Brain, res: SyncResult, deadline: float) -> None:
    if time.time() > deadline:
        return
    rc, _, err = brain.git(*NET_OPTS, "push", "-q", "origin", "HEAD:refs/heads/%s" % BRANCH, timeout=NET_TIMEOUT)
    if rc != 0:
        res.messages.append("lack sync: push failed: %s" % _clean(err.strip(), 160))
        return
    res.pushed = True


def sync(brain: core.Brain, session: str = "", quick: bool = False, budget: Optional[float] = None) -> SyncResult:
    """Commit, merge, push. `quick` (the stop hook) stays silent about a failed fetch. `session` is unused and kept
    for callers of the older engine."""
    res = SyncResult()
    try:
        if not (brain.root / ".git").exists():
            return res
        deadline = time.time() + (budget if budget else BUDGET_SECONDS)
        with brain.lock("sync", wait_seconds=LOCK_WAIT_SECONDS) as got:
            if not got:
                if not quick:
                    res.messages.append("lack sync: another sync is running; skipped.")
                return res
            if _in_progress(brain):
                res.messages.append("lack sync: the brain repo has an unfinished merge or rebase; resolve it by hand "
                                    "(git -C %s status)." % _clean(brain.root.as_posix(), 120))
                return res
            branch = _branch(brain)
            if branch != BRANCH:
                res.messages.append("lack sync: the brain is on %s, not %s; nothing synced."
                                    % (_clean(branch or "a detached HEAD", 60), BRANCH))
                return res
            _commit(brain, res)
            _remote(brain, res, quick, deadline)
    except Exception as e:  # noqa: BLE001
        res.messages.append("lack sync failed: %s: %s" % (type(e).__name__, _clean(e, 200)))
    return res
