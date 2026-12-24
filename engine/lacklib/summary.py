"""lacklib.summary: the session-start summary injected into the agent's context.

Every line costs tokens on every session: say only what changes what the agent
should do, and print nothing for a healthy section. Each section is independent
and silently skipped on any error. `check`, `recall` and `update` are imported
inside the functions so one broken module cannot break the summary.
"""
from __future__ import annotations

import importlib
import json
import os
import re
import subprocess
import time
from typing import List, Optional, Tuple

from . import core

BLOCK_HEADING = "Session summary (generated at start; no need to re-check):"
BLOCK_MAX_LINES = 22
RECENT_NOTES_HOURS = 48
RECENT_COMMIT_DAYS = 3
MONITOR_STALE_SECONDS = 600
MONITOR_MAX_LINES = 6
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


def _mmddhhmm(epoch: float) -> str:
    return time.strftime("%m-%d %H:%M", time.localtime(epoch))


# ---------------------------------------------------------------- warnings

def _w_pending_messages(brain: core.Brain) -> List[str]:
    text = _take(brain.local / "pending-messages")
    return [_cut(ln, 400) for ln in (text or "").split("\n") if ln.strip()]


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


def _w_hooks(brain: core.Brain) -> List[str]:
    line = _mod("hooklog").daily_warning(brain)
    return [line] if line else []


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


# ---------------------------------------------------------------- entry point

def _section(fn, brain: core.Brain) -> List[str]:
    try:
        return fn(brain)
    except Exception:
        return []


def render(brain: core.Brain) -> str:
    """The session-start summary; "" when there is nothing to say. Never raises."""
    warnings: List[str] = []
    for fn in (_w_pending_messages, _w_check, _w_recall, _w_review_due, _w_sync_health, _w_hooks, _w_upstream):
        warnings.extend(_section(fn, brain))
    clean_monitor = False
    try:
        lines, clean_monitor = _w_monitor(brain)
        warnings.extend(lines)
    except Exception:
        pass

    block: List[str] = []
    for fn in (_b_recent_notes, _b_recent_commits, _b_open):
        block.extend(_section(fn, brain))
    if clean_monitor:
        block.append("Server: monitor clean.")
    out = list(warnings)
    if block:
        out.append(BLOCK_HEADING)
        out.extend(block[: BLOCK_MAX_LINES - 1])
    return core.safe_block("\n".join(out))
