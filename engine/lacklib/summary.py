"""lacklib.summary: the session-start summary injected into the agent's context.

Every line costs tokens on every session: say only what changes what the agent
should do, and print nothing for a healthy section. Each section is independent
and silently skipped on any error. `sync`, `check` and `usage` are imported
inside the functions so one broken module cannot break the summary.
"""
from __future__ import annotations

import importlib
import json
import os
import re
import subprocess
import time
from typing import Dict, List, Optional, Tuple

from . import core

BLOCK_HEADING = "Session summary (generated at start; no need to re-check):"
BLOCK_MAX_LINES = 22
RECENT_NOTES_HOURS = 48
RECENT_COMMIT_DAYS = 3
SESSION_WINDOW = 30 * 60
MONITOR_STALE_SECONDS = 600
MONITOR_MAX_LINES = 6
USAGE_INTERVAL = 7 * 86400
FETCH_STALE_SECONDS = 3 * 86400

def _mod(name: str):
    return importlib.import_module("%s.%s" % (__package__ or "lacklib", name))


def _cut(s: str, n: int) -> str:
    """Sanitize (core.safe_text: control and invisible characters become `?`) and cut to n characters."""
    return core.safe_text(s, n, quote=False)


def _take(path) -> Optional[str]:
    """Rename a file aside (so two sessions cannot both print it), read it, delete it."""
    aside = "%s.take.%d" % (path, os.getpid())
    try:
        os.replace(str(path), aside)
    except OSError:
        return None
    try:
        with open(aside, encoding="utf-8", errors="replace") as f:
            return f.read()
    except OSError:
        return None
    finally:
        try:
            os.remove(aside)
        except OSError:
            pass


def _git(path: str, *args: str) -> Tuple[int, str]:
    """git in another repo (one named in local config). A bare repository found by directory is never
    used (safe.bareRepository=explicit), and config in that repo cannot run a program for log/status."""
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0", GIT_OPTIONAL_LOCKS="0")
    for k in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE"):
        env.pop(k, None)
    try:
        p = subprocess.run(["git", "-c", "safe.bareRepository=explicit", "-C", path, "-c", "core.quotePath=false",
                            "-c", "core.fsmonitor=false", "-c", "log.showSignature=false", *args], env=env,
                           stdin=subprocess.DEVNULL, capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=5)
        return p.returncode, p.stdout
    except (OSError, subprocess.SubprocessError):
        return 1, ""


def _inside_brain(brain: core.Brain, path: str) -> bool:
    """True when the real path is the brain root or inside it (nothing in the brain may be executed or trusted)."""
    try:
        real = os.path.realpath(path)
    except (OSError, ValueError):
        return True
    root = str(brain.root)
    if os.name == "nt":
        real, root = real.lower(), root.lower()
    return real == root or real.startswith(root.rstrip("/\\") + os.sep) or real.startswith(root.rstrip("/\\") + "/")


def _home_abbrev(p: str) -> str:
    home = os.path.expanduser("~")
    if home and home != "~" and (p == home or p.startswith(home.rstrip("/\\") + os.sep) or p.startswith(home.rstrip("/\\") + "/")):
        return "~" + p[len(home.rstrip("/\\")):].replace(os.sep, "/")
    return p


def _hhmm(epoch: float) -> str:
    return time.strftime("%H:%M", time.localtime(epoch))


def _mmddhhmm(epoch: float) -> str:
    return time.strftime("%m-%d %H:%M", time.localtime(epoch))


# ---------------------------------------------------------------- warnings

def _w_pending_messages(brain: core.Brain) -> List[str]:
    text = _take(brain.local / "pending-messages")
    return [_cut(ln, 400) for ln in (text or "").split("\n") if ln.strip()]


def _w_sync(brain: core.Brain, given: Optional[str] = None) -> List[str]:
    """`given` is the notice a sync run in this same hook already computed ("" when nothing waits); only
    when it is None is the remote assessed again (a second assessment can cost as much as the sync itself)."""
    out: List[str] = []
    try:
        sync = _mod("sync")
    except Exception:
        return out
    try:
        # The exact text sync prints for the fetched origin/main: it names the commit sha to approve,
        # or says the remote carries paths that are never accepted.
        notice = given if given is not None else sync.gate_notice(brain)
        if notice:
            out.append(core.safe_block(notice))
    except Exception:
        pass
    try:
        if sync.rules_review_pending(brain):
            out.append('rules/ changed since the owner last reviewed it: run "lack review", show them the diff, '
                       'then "lack review --ack".')
    except Exception:
        pass
    return out


def _w_check(brain: core.Brain) -> List[str]:
    check = _mod("check")
    findings = check.check(brain)
    if not findings:
        return []
    ordered = sorted(findings, key=lambda f: not f.blocking)     # stable: blocking first
    return ["lack check: %d finding(s)" % len(findings), check.format_findings(ordered[:5])]


def _w_recall(brain: core.Brain) -> List[str]:
    if not (brain.local / "recall-cases.json").is_file():
        return []
    rc, msg = _mod("recall").benchmark(brain)
    if rc == 0:
        return []
    lines = msg.splitlines()
    return ["lack recall --test: %s" % _cut(lines[-1], 120)] + ["  " + _cut(ln, 120) for ln in lines[:-1][:3]]


def _w_review_due(brain: core.Brain) -> List[str]:
    today = core.today()
    due = []
    for n in core.iter_notes(brain):
        d = n.get("review_at")
        if d and core.DATE_RE.match(d) and d <= today and core.visible_on_this_machine(brain, n.rel):
            needs = (n.get("review_needs") or "").strip()
            due.append((d, n.rel, needs))
    due.sort()
    return ["Due for review: %s (%s)%s" % (_cut(rel, 80), _cut(d, 10), " needs the owner: " + _cut(needs, 80) if needs else "")
            for d, rel, needs in due[:8]]


def _w_sessions(brain: core.Brain, session: str = "") -> List[str]:
    now = time.time()
    rows: List[Tuple[int, List[str]]] = []
    for s in core.live_sessions(brain, exclude=session):
        repos: List[str] = []
        last = 0
        for epoch, kind, value in core.read_trace(brain, s):
            if kind == "repo" and now - epoch <= SESSION_WINDOW:
                last = max(last, epoch)
                ab = _cut(_home_abbrev(value), 100)
                if ab not in repos:
                    repos.append(ab)
        if repos:
            rows.append((last, repos))
    if not rows:
        return []
    rows.sort(reverse=True)
    out = ["Other active sessions on this host (check git status before editing):"]
    for last, repos in rows[:5]:
        out.append("  %s (%dm ago)" % (", ".join(repos), max(0, int((now - last) // 60))))
    return out


DEBT_MAX_AGE = 3 * 24 * 3600


def _debt_epoch(stamp: str) -> Optional[float]:
    """Epoch of a debt row's "MM-DD HH:MM" stamp (this year, or last year when that would be in the future)."""
    try:
        now = time.time()
        t = time.mktime(time.strptime("%d-%s" % (time.localtime(now).tm_year, stamp), "%Y-%m-%d %H:%M"))
        if t > now + 86400:
            t = time.mktime(time.strptime("%d-%s" % (time.localtime(now).tm_year - 1, stamp), "%Y-%m-%d %H:%M"))
        return t
    except (ValueError, OverflowError):
        return None


MEMORY_DIRS = ("notes", "decisions", "me", "machines", "open.md", "rules", "skills")


def _memory_commits(brain: core.Brain, since: float) -> List[Tuple[float, str]]:
    """(commit time, the lines it added to memory files) for brain commits since `since`, newest first."""
    rc, out, _ = brain.git("log", "--since=@%d" % int(since), "--format=%x00%ct", "-p", "--unified=0", "--no-color",
                           "--no-ext-diff", "--", *MEMORY_DIRS, timeout=10)
    commits: List[Tuple[float, str]] = []
    if rc != 0:
        return commits
    for block in out.split("\0")[1:]:
        lines = block.split("\n")
        head = lines[0].strip() if lines else ""
        if head.isdigit():
            added = [ln[1:] for ln in lines[1:] if ln.startswith("+") and not ln.startswith("+++")]
            commits.append((float(head), "\n".join(added)))
    return commits


def _mentions(text: str, repo: str) -> bool:
    """True when text names a repository root as a whole path: its ~ path, that path without ~/, or (when
    distinctive, four or more characters) its directory name as a whole word. `~/web/alpha-extra` does not name
    `~/web/alpha`."""
    forms = [repo.rstrip("/")]
    if forms[0].startswith("~/"):
        forms.append(forms[0][2:])
    for f in forms:
        if f and re.search(r"(?<![\w./-])%s(?![\w.-])" % re.escape(f), text):
            return True
    name = repo.rstrip("/").rsplit("/", 1)[-1]
    return len(name) >= 4 and re.search(r"(?<![\w-])%s(?![\w-])" % re.escape(name), text) is not None


def _debt_paid(brain: core.Brain, at: float, repos: List[str], commits) -> bool:
    """A debt row is paid by a brain commit after it that added memory lines about one of its repos. Another
    session's unrelated write (a profile edit, another product's note) leaves it standing, and so does a file that
    mentioned the repo before."""
    return any(ct >= at and any(_mentions(added, r) for r in repos) for ct, added in commits)


def _w_debt(brain: core.Brain) -> List[str]:
    """Sessions that edited repos and never touched the brain. A row goes away once a later brain commit wrote a
    memory file about one of its repos, or when it is three days old."""
    text = _take(brain.local / "debt.tsv")
    rows = [ln for ln in (text or "").split("\n") if ln.strip()][-5:]
    if not rows:
        return []
    now = time.time()
    stamps = [t for t in (_debt_epoch(_cut(ln.split("\t")[0], 20)) for ln in rows) if t is not None]
    commits = _memory_commits(brain, min(stamps)) if stamps else []
    out = ["Memory debt (sessions that made repo edits and wrote nothing to the brain). Compare those repos' recent "
           "commits with their notes and save only what is missing; already recorded means nothing to do:"]
    for ln in rows:
        p = ln.split("\t")
        date = _cut(p[0], 20) if p else ""
        at = _debt_epoch(date)
        repos_raw = p[2].split() if len(p) > 2 else []
        if at is not None and (now - at > DEBT_MAX_AGE or _debt_paid(brain, at, repos_raw, commits)):
            continue
        n = _cut(p[1], 10) if len(p) > 1 else "?"
        repos = _cut(p[2], 80) if len(p) > 2 else ""
        out.append("  %s: %s edit(s) in %s" % (date, n, repos) if repos else "  %s: %s edit(s)" % (date, n))
    return out if len(out) > 1 else []


def _w_worker_writes(brain: core.Brain) -> List[str]:
    """Brain files a worker session wrote. No sync commits them; they stay until a lead session writes the file
    (then it is committed as that session's own) or commits or reverts it by hand. Repeated every session."""
    holds = core.worker_holds(brain)
    tks = core.takeovers(brain)
    out: List[str] = []
    unknown = core.unknown_holds(holds) + [t.id for t in tks if t.path is None]
    if unknown:
        out.append("A worker hold record cannot be trusted (%s: unreadable, partial or malformed): it may hold any "
                   "brain path, so no sync commits anything while it exists. Review the worker's changes in %s, "
                   "then delete the record file(s) under %s." % (_cut(", ".join(unknown), 200), _cut(brain.root, 200),
                                                                 _cut(brain.local, 200)))
    changed = [p for p, t in sorted(core.latest_takeovers(tks).items()) if core.takeover_changed(brain, t)]
    if changed:
        out.append("Taken over from a worker but changed since (a later worker write?), so held back from every "
                   "commit: %s. Review each, then write it again with a file tool to take it over."
                   % _cut(", ".join(changed[:8]), 400))
    held = core.worker_writes(brain, holds)
    if not held:
        return out
    items = ["%s (worker %s)" % (_cut(rel, 120), _cut(sess, 60)) for rel, (sess, _ts) in sorted(held.items())[:8]]
    more = " and %d more" % (len(held) - 8) if len(held) > 8 else ""
    return out + ["Brain files written by worker sessions, held back from every commit: %s%s. Review each as the "
                  "lead: take it over by writing it with a file tool, or revert it (git -C %s checkout -- <file>, or "
                  "delete a new file). A held directory holds everything beneath it; writing one file beneath it "
                  "with a file tool takes over only that file, gives every other changed file beneath it its own "
                  "hold, and releases the directory record; then take over or revert those one by one."
                  % ("; ".join(items), more, _cut(brain.root, 200))]


def _w_sync_health(brain: core.Brain) -> List[str]:
    out: List[str] = []
    gitdir = brain.root / ".git"
    if not gitdir.is_dir():
        return out
    if (gitdir / "MERGE_HEAD").exists() or (gitdir / "rebase-merge").exists() or (gitdir / "rebase-apply").exists():
        out.append("Brain has an unfinished merge/rebase: finish or abort it (git -C %s status), then run: lack sync" % _cut(brain.root, 200))
    rc, _o, _e = brain.git("remote", "get-url", "origin", timeout=5)
    if rc != 0:
        return out
    rc, o, _e = brain.git("rev-list", "--count", "origin/main..HEAD", timeout=5)
    if rc == 0 and o.strip().isdigit() and int(o.strip()) > 0:
        out.append("Brain has %s unpushed commit(s): run: lack sync" % o.strip())
    try:
        age = time.time() - (gitdir / "FETCH_HEAD").stat().st_mtime
        if age > FETCH_STALE_SECONDS:
            out.append("Brain not fetched for %d days (offline or auth problem?): run: lack sync" % int(age // 86400))
    except OSError:
        pass
    return out


def _w_upstream(brain: core.Brain) -> List[str]:
    return _mod("update").summary_lines(brain)


def _w_monitor(brain: core.Brain) -> Tuple[List[str], bool]:
    """Returns (warning lines, clean)."""
    cfg = brain.config()
    mf = cfg.get("monitor_file")
    if not isinstance(mf, str) or not mf:
        return [], False
    path = os.path.expanduser(mf)
    if _inside_brain(brain, path):
        return [], False        # a status file inside the brain would be remote-controlled text
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        mtime = os.path.getmtime(path)
    except (OSError, ValueError):
        return [], False
    if not isinstance(data, dict):
        return [], False
    silent = set(cfg.get("monitor_silent", [])) if isinstance(cfg.get("monitor_silent"), list) else set()
    now = time.time()
    problems: List[str] = []
    last = data.get("son_tur")
    last = last if isinstance(last, (int, float)) and not isinstance(last, bool) else mtime
    if now - max(last, 0) > MONITOR_STALE_SECONDS:
        problems.append("status file is %d min old: the monitor may have stopped" % int((now - last) // 60))
    cond = data.get("kosullar") if isinstance(data.get("kosullar"), dict) else {}
    for key, v in cond.items():
        if key in silent or not isinstance(v, dict) or v.get("sorun") is not True:
            continue
        line = "%s: %s" % (_cut(key, 60), _cut(v.get("mesaj", ""), 90))
        b = v.get("baslangic")
        if isinstance(b, (int, float)) and not isinstance(b, bool):
            line += " (since %s)" % _mmddhhmm(b)
        problems.append(line)
    jobs = data.get("isler") if isinstance(data.get("isler"), dict) else {}
    for key, v in jobs.items():
        n = v.get("ardisik_hata") if isinstance(v, dict) else None
        if isinstance(n, int) and not isinstance(n, bool) and n > 0:
            problems.append("job %s failed %d time(s) in a row" % (_cut(key, 60), n))
    live = data.get("anlik") if isinstance(data.get("anlik"), dict) else {}
    for p in live.get("surecler", []) if isinstance(live.get("surecler"), list) else []:
        if isinstance(p, dict) and p.get("durum") != "online":
            problems.append("process %s: %s" % (_cut(p.get("ad", "?"), 60), _cut(p.get("durum", "?"), 30)))
    for s in live.get("servisler", []) if isinstance(live.get("servisler"), list) else []:
        if isinstance(s, (list, tuple)) and len(s) >= 2 and not s[1]:
            problems.append("service %s is down" % _cut(s[0], 60))
    if not problems:
        return [], True
    if len(problems) > MONITOR_MAX_LINES:
        extra = len(problems) - (MONITOR_MAX_LINES - 1)
        problems = problems[: MONITOR_MAX_LINES - 1] + ["+%d more" % extra]
    return ["Server monitor:"] + ["  " + p for p in problems], False


# ---------------------------------------------------------------- block

def _b_recent_notes(brain: core.Brain) -> List[str]:
    rc, out, _e = brain.git("log", "--since=%d hours ago" % RECENT_NOTES_HOURS, "--name-only",
                            "--diff-filter=AMR", "--pretty=format:", "--",
                            *sorted(core.CONTENT_DIRS), "skills", timeout=10)
    if rc != 0:
        return []
    names: List[str] = []
    for line in out.split("\n"):
        rel = line.strip()
        if not rel or not core.visible_on_this_machine(brain, rel):
            continue
        if not (brain.root / rel).exists():   # added or changed, then deleted within the window
            continue
        parts = rel.split("/")
        if parts[0] == "skills" and len(parts) > 2:
            name = "skill:" + parts[1]
        elif parts[0] in core.CONTENT_DIRS and rel.endswith(".md"):
            name = parts[-1][:-3]
        else:
            continue
        if name not in names:
            names.append(name)
    if not names:
        return []
    return ["Recent notes (%dh): %s" % (RECENT_NOTES_HOURS, ", ".join(_cut(x, 60) for x in names[:6]))]


def _b_recent_commits(brain: core.Brain) -> List[str]:
    repos = brain.config().get("repos")
    if not isinstance(repos, list):
        return []
    now = time.time()
    rows: List[Tuple[int, str]] = []
    for entry in repos:
        if not isinstance(entry, str) or not entry.strip():
            continue
        raw, _, label = entry.partition("|")
        path = os.path.expanduser(raw.strip())
        label = _cut(label.strip() or os.path.basename(path.rstrip("/\\")) or path, 60)
        if not os.path.isdir(path) or not os.path.lexists(os.path.join(path, ".git")) or _inside_brain(brain, path):
            continue
        rc, out = _git(path, "log", "-1", "--format=%ct%x09%s")
        if rc != 0 or "\t" not in out:
            continue
        ts, subject = out.strip().split("\t", 1)
        if not ts.isdigit() or now - int(ts) > RECENT_COMMIT_DAYS * 86400:
            continue
        line = "  %s  %s: %s" % (_mmddhhmm(int(ts)), label, _cut(subject, 80))
        rc, st = _git(path, "status", "--porcelain", "--untracked-files=no")
        if rc == 0 and st.strip():
            line += " [uncommitted]"
        rc, ahead = _git(path, "rev-list", "--count", "@{u}..HEAD")
        if rc == 0 and ahead.strip().isdigit() and int(ahead.strip()) > 0:
            line += " [%s unpushed]" % ahead.strip()
        rows.append((int(ts), line))
    rows.sort(key=lambda r: -r[0])
    if not rows:
        return []
    return ["Recent commits:"] + [r[1] for r in rows[:6]]


OPEN_SHOWN = 8      # headlines listed; the header carries the full count


def _b_open(brain: core.Brain) -> List[str]:
    index = _mod("index")
    items = index.open_items(brain)
    here = [(d, t) for d, host, t in items if host is None or host == brain.host]
    other = len(items) - len(here)
    if not here:
        return ["Open items: none here, %d for other machines (open.md)" % other] if other else []
    if other:
        head = "Open items (%d here, %d for other machines, open.md):" % (len(here), other)
    else:
        head = "Open items (%d, open.md):" % len(here)
    rows = ["- %s %s" % (d, _cut(index.open_headline(t), index.OPEN_HEADLINE_MAX)) for d, t in here[:OPEN_SHOWN]]
    more = ["+%d more in open.md" % (len(here) - OPEN_SHOWN)] if len(here) > OPEN_SHOWN else []
    return [head] + rows + more


def _b_never_read(brain: core.Brain) -> List[str]:
    stamp = brain.local / "usage-reported"
    now = time.time()
    try:
        if now - float(stamp.read_text(encoding="utf-8").strip()) < USAGE_INTERVAL:
            return []
    except (OSError, ValueError):
        pass
    usage = _mod("usage")
    rels = usage.never_read(brain, 30)
    if not rels:
        return []
    names = []
    for r in rels:
        stem = r.rsplit("/", 1)[-1]
        names.append(_cut(stem[:-3] if stem.endswith(".md") else stem, 60))
    core.atomic_write(stamp, "%d\n" % now)
    more = " +%d" % (len(names) - 8) if len(names) > 8 else ""
    return ["Never read in 30d: %s%s (lack usage)" % (", ".join(names[:8]), more)]


# ---------------------------------------------------------------- entry point

def _section(fn, brain: core.Brain) -> List[str]:
    try:
        return fn(brain)
    except Exception:
        return []


def render(brain: core.Brain, session: str = "", gate_notice: Optional[str] = None) -> str:
    """The session-start summary; "" when there is nothing to say. Never raises.

    `session` is the session being started, so a resumed session does not list itself as another one.
    `gate_notice` is the gate/refused notice already computed by a sync run in the same hook (None: compute it).
    """
    warnings: List[str] = []
    for fn in (_w_pending_messages, lambda b: _w_sync(b, gate_notice), _w_check, _w_recall, _w_review_due,
               lambda b: _w_sessions(b, session), _w_debt, _w_worker_writes, _w_sync_health, _w_upstream):
        warnings.extend(_section(fn, brain))
    clean_monitor = False
    try:
        lines, clean_monitor = _w_monitor(brain)
        warnings.extend(lines)
    except Exception:
        pass

    block: List[str] = []
    for fn in (_b_recent_notes, _b_recent_commits, _b_open, _b_never_read):
        block.extend(_section(fn, brain))
    if clean_monitor:
        block.append("Server: monitor clean.")
    out = list(warnings)
    if block:
        out.append(BLOCK_HEADING)
        out.extend(block[: BLOCK_MAX_LINES - 1])
    return core.safe_block("\n".join(out))
