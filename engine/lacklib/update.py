"""lack update: bring engine updates from the public template into this brain, after the owner has seen them.

Only `engine/` and the two brain skills (`skills/lack`, `skills/lack-sweep`) come from the template; rules,
notes and every other skill are the owner's. Nothing is applied on its own: the session-start summary says
when the template has a newer engine (checked at most once a day), `lack update` shows what would change,
and `lack update --apply SHA` applies exactly that fetched commit (the bash guard asks the owner first).
"""
from __future__ import annotations

import re
import time
from typing import List, Optional, Tuple

from . import core

UPDATE_PATHS = ("engine", "skills/lack", "skills/lack-sweep")
UPSTREAM_REF = "refs/lack/upstream"
STAMP_FILE = "upstream-checked"         # "<epoch> <skipped sha or ->"
CHECK_EVERY = 24 * 3600
URL_RE = re.compile(r"https://github\.com/[A-Za-z0-9-]{1,39}/[A-Za-z0-9._-]{1,100}")
SHA_RE = re.compile(r"[0-9a-f]{7,40}")


def upstream_url(brain: core.Brain) -> str:
    url = brain.config().get("upstream")
    if isinstance(url, str) and URL_RE.fullmatch(url.strip().rstrip("/")):
        return url.strip().rstrip("/")
    return "https://github.com/" + core.UPSTREAM_REPO


def _is_template(brain: core.Brain) -> bool:
    from . import init
    return init.is_upstream(init.origin_repo(brain))


def _upstream_sha(brain: core.Brain) -> Optional[str]:
    rc, out, _ = brain.git("rev-parse", "-q", "--verify", UPSTREAM_REF + "^{commit}")
    return out.strip() if rc == 0 and out.strip() else None


def fetch(brain: core.Brain, timeout: float = 30) -> Tuple[Optional[str], str]:
    rc, _, err = brain.git("-c", "http.lowSpeedLimit=1000", "-c", "http.lowSpeedTime=8", "fetch", "-q",
                           "--no-tags", "--no-recurse-submodules", upstream_url(brain),
                           "+refs/heads/main:" + UPSTREAM_REF, timeout=timeout)
    if rc != 0:
        return None, err.strip()[:200] or "git fetch failed"
    return _upstream_sha(brain), ""


def changes(brain: core.Brain, sha: str) -> List[Tuple[str, str]]:
    """(status letter, path) for every update path that differs between HEAD and `sha`."""
    rc, out, _ = brain.git("diff", "--no-renames", "--name-status", "HEAD", sha, "--", *UPDATE_PATHS)
    if rc != 0:
        return []
    res = []
    for line in out.splitlines():
        parts = line.split("\t", 1)
        if len(parts) == 2:
            res.append((parts[0][:1], parts[1]))
    return res


def _upstream_blobs(brain: core.Brain, sha: str, path: str) -> set:
    """Every blob `path` ever had in the template's history up to `sha`."""
    rc, out, _ = brain.git("log", "--no-renames", "--no-abbrev", "--format=", "--raw", sha, "--", path)
    blobs = set()
    if rc == 0:
        for line in out.splitlines():
            head, _, _ = line.partition("\t")
            f = head.split()
            if len(f) >= 5 and f[4] != "D":
                blobs.add(f[3])
    return blobs


def classify(brain: core.Brain, sha: str) -> Tuple[List[Tuple[str, str]], List[Tuple[str, str]]]:
    """Split the differing engine files into (template is newer, local only).

    A local file that equals some version the template once had is simply behind it: the template moved on.
    Anything else was changed or added here and the template never had it; an update must not erase that.
    """
    newer: List[Tuple[str, str]] = []
    local_only: List[Tuple[str, str]] = []
    for status, path in changes(brain, sha):
        if status == "A":                       # in the template, not here
            newer.append((status, path))
            continue
        rc, out, _ = brain.git("rev-parse", "-q", "--verify", "HEAD:" + path)
        mine = out.strip() if rc == 0 else ""
        (newer if mine and mine in _upstream_blobs(brain, sha, path) else local_only).append((status, path))
    return newer, local_only


def _stamp(brain: core.Brain) -> Tuple[float, str]:
    try:
        t, skipped = (brain.local / STAMP_FILE).read_text(encoding="utf-8").split()[:2]
        return float(t), skipped
    except (OSError, ValueError):
        return 0.0, "-"


def _write_stamp(brain: core.Brain, skipped: Optional[str] = None) -> None:
    old = _stamp(brain)[1]
    core.atomic_write(brain.ensure_local() / STAMP_FILE, "%d %s\n" % (time.time(), skipped or old))


def show(brain: core.Brain) -> Tuple[int, str]:
    if _is_template(brain):
        return 0, "This is the template itself; nothing to update."
    sha, err = fetch(brain)
    if sha is None:
        return 1, "could not fetch %s: %s" % (upstream_url(brain), core.safe_text(err, 200, quote=False))
    _write_stamp(brain)
    ch, mine = classify(brain, sha)
    kept = ""
    if mine:
        kept = ("\nKept as they are (changed here, not in the template; an update never overwrites them):\n%s\n"
                "Send these to the template if they should reach everyone."
                % "\n".join("  %s" % core.safe_text(p, 120, quote=False) for _, p in mine[:20]))
    if not ch:
        return 0, ("Engine is current with %s (%s).%s" % (upstream_url(brain), sha[:12], kept))
    lines = ["%s %s" % (s, core.safe_text(p, 120, quote=False)) for s, p in ch[:40]]
    more = "\n... and %d more" % (len(ch) - 40) if len(ch) > 40 else ""
    return 0, ("Upstream %s has engine changes (%s, %d files):\n%s%s%s\n"
               "Show the owner: git -C %s diff HEAD %s -- %s\n"
               "Only after they agree: lack update --apply %s ; then lack setup --check (lack setup --apply if it "
               "reports an outdated hook) and lack skills. To silence this version: lack update --skip %s"
               % (upstream_url(brain), sha[:12], len(ch), "\n".join(lines), more, kept, brain.root, sha[:12],
                  " ".join(p for _, p in ch), sha[:12], sha[:12]))


def _resolve(brain: core.Brain, given: str) -> Optional[str]:
    sha = _upstream_sha(brain)
    if not sha or not SHA_RE.fullmatch(given or "") or not sha.startswith(given):
        return None
    return sha


def apply(brain: core.Brain, given: str) -> Tuple[int, str]:
    sha = _resolve(brain, given)
    if sha is None:
        return 1, ("not applied: %s is not the fetched upstream commit (%s). Run lack update and show the owner "
                   "the new diff first." % (core.safe_text(given, 40), (_upstream_sha(brain) or "none")[:12]))
    rc, out, _ = brain.git("status", "--porcelain", "--", *UPDATE_PATHS)
    if rc != 0 or out.strip():
        return 1, "not applied: uncommitted changes under %s; commit or discard them first." % " ".join(UPDATE_PATHS)
    ch, mine = classify(brain, sha)
    if not ch:
        return 0, "Nothing to apply: the engine already matches %s." % sha[:12]
    deleted = [p for s, p in ch if s == "D"]
    present = [p for s, p in ch if s != "D"]
    if deleted:
        rc, _, err = brain.git("rm", "-q", "--", *deleted)
        if rc != 0:
            return 1, "git rm failed: %s" % core.safe_text(err, 200, quote=False)
    if present:
        rc, _, err = brain.git("checkout", sha, "--", *present)
        if rc != 0:
            return 1, "git checkout failed: %s" % core.safe_text(err, 200, quote=False)
    rc, _, err = brain.git("commit", "-q", "-m", "engine: update from upstream %s" % sha[:12], "--", *[p for _, p in ch])
    if rc != 0:
        return 1, "commit failed: %s" % core.safe_text(err, 200, quote=False)
    kept = " Kept %d local-only file(s): %s." % (len(mine), ", ".join(p for _, p in mine[:5])) if mine else ""
    return 0, ("Applied %d files from upstream %s and committed.%s Next: lack setup --check (lack setup --apply if it "
               "reports an outdated hook), lack skills, lack sync. Other machines will ask the owner to approve "
               "this engine change." % (len(ch), sha[:12], kept))


def skip(brain: core.Brain, given: str) -> Tuple[int, str]:
    sha = _resolve(brain, given)
    if sha is None:
        return 1, "%s is not the fetched upstream commit; run lack update first." % core.safe_text(given, 40)
    _write_stamp(brain, sha)
    return 0, "The summary will not mention upstream %s again." % sha[:12]


def summary_lines(brain: core.Brain) -> List[str]:
    """One line for the session-start summary when the template has a newer engine. Fetches at most daily."""
    if brain.config().get("upstream_check") is False or _is_template(brain):
        return []
    rc, _, _ = brain.git("remote", "get-url", "origin")
    if rc != 0:                             # not set up yet (and every test brain): no network at session start
        return []
    last, skipped = _stamp(brain)
    if time.time() - last >= CHECK_EVERY:
        _write_stamp(brain)                 # first, so an offline machine does not retry on every session
        fetch(brain, timeout=6)
    sha = _upstream_sha(brain)
    if not sha or sha == skipped or not classify(brain, sha)[0]:
        return []
    return ["Engine update available from the template (%s): run lack update, show the owner the diff, and apply "
            "only after they agree." % sha[:12]]
