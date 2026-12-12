"""lacklib.setup: how a machine is wired to the brain, and the check that it still is.

The wiring lives in each machine's own harness settings (never in the synced repo and never in
managed settings), so this module only renders what must be there and verifies it.
"""
from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import time
from pathlib import Path
from typing import Iterable, List, Optional, Tuple

from . import core

POST_TOOL_MATCHER = "Read|Write|Edit|MultiEdit|NotebookEdit|Bash|Skill"


def _tilde(path: Path) -> str:
    """`~/...` for a path inside the home directory; the path unchanged otherwise (`/home/alice2/x` is not
    under `/home/alice`)."""
    home = str(Path.home())
    s = str(path)
    inside = s == home or s.startswith(home + os.sep) or s.startswith(home + "/")
    return "~" + s[len(home):].replace(os.sep, "/") if inside else s.replace(os.sep, "/")


def hook_command(brain: core.Brain, event: str) -> str:
    return "sh %s/engine/lack hook %s" % (_tilde(brain.root), event)


GUARD_SENTINEL = "# bash-guard: end of file"
GUARD_TIMEOUT = 30          # hook timeout in settings; the wrapper stops the guard itself after 8 s (+2 s kill)
# The only command allowed while the guard cannot run: a plain clone of the brain's own repository
# (its `origin`, read when the hook is written, since the brain may be gone when the hook needs it).
# Matched against the hook JSON on stdin; no options, no URL schemes other than https, no metacharacters.
# The clone target must be ~/lack, $HOME/lack or an absolute path ending in /lack.
ORIGIN_RE = re.compile(r"https://github\.com/([A-Za-z0-9-]{1,39})/([A-Za-z0-9._-]{1,100}?)(?:\.git)?/?")
RECOVERY_TARGET_RE = r'(~/lack|\$HOME/lack|(/[A-Za-z0-9._~-]+)*/lack)"'


def recovery_url(brain: core.Brain) -> Optional[str]:
    """The brain's GitHub origin as https://github.com/<owner>/<repo>, or None (then nothing is let through)."""
    rc, out, _ = brain.git("remote", "get-url", "origin", timeout=10)
    m = ORIGIN_RE.fullmatch(out.strip()) if rc == 0 else None
    if not m or m.group(2) in (".", "..") or m.group(2).endswith("."):
        return None
    return "https://github.com/%s/%s" % (m.group(1), m.group(2))


def recovery_re(brain: core.Brain) -> Optional[str]:
    url = recovery_url(brain)
    if url is None:
        return None
    return r'"command" *: *"git clone ' + url.replace(".", r"\.") + r'(\.git)? ' + RECOVERY_TARGET_RE


def _dq(s: str) -> str:
    """Escape text for a double-quoted shell string (path text must never become shell syntax)."""
    for ch in ("\\", '"', "$", "`"):
        s = s.replace(ch, "\\" + ch)
    return s


def guard_command(brain: core.Brain) -> str:
    """Fail-closed wrapper for the bash guard (a one-liner for the settings file).

    The command is allowed only on a positive signal: the guard file exists, its last line is the
    sentinel (a truncated file never passes), a real Python 3 and `timeout` exist, and the guard
    itself exits 0. Python runs isolated (-I): no PYTHONPATH, and no module planted next to the
    guard file can shadow json/re/os. Anything else blocks (exit 2): missing or cut-off file, no Python, no timeout,
    crash, timeout, odd exit code. While the guard cannot run, only a plain
    `git clone https://github.com/<owner>/<repo-with-lack> <path>` is let through so a lost brain
    can be restored.
    """
    t = _tilde(brain.root)
    rre = recovery_re(brain)
    root = "$HOME" + _dq(t[1:]) if t.startswith("~") else _dq(t)
    msg = ("bash-guard: guard file missing or incomplete (" + _dq(t) + "/engine/guard), or Python 3 or timeout "
           "missing; command blocked (only a plain git clone of the lack repo is allowed). Restore the brain "
           "or install the missing tool; fix the hook with the Edit tool; notify the owner.")
    return (
        'G="' + root + '/engine/guard/bash-guard.py"; PY=""; '
        'for c in python3 python py; do p=$(command -v "$c") && '
        "\"$p\" -c 'import sys; sys.exit(sys.version_info[0] < 3)' </dev/null >/dev/null 2>&1 "
        '&& { PY="$p"; break; }; done; T=$(command -v timeout); '
        'if [ -f "$G" ] && [ -n "$PY" ] && [ -n "$T" ] && '
        '[ "$(tail -n 1 "$G" | tr -d \'\\r\')" = "' + GUARD_SENTINEL + '" ]; then '
        '"$T" -k 2 8 "$PY" -I "$G"; rc=$?; [ "$rc" -eq 0 ] && exit 0; '
        '[ "$rc" -eq 2 ] || echo "bash-guard errored (exit $rc); command blocked. Do not bypass; ask the owner." >&2; exit 2; fi; '
        + ("grep -qE '" + rre + "' && exit 0; " if rre else "") +
        'echo "' + msg + '" >&2; exit 2'
    )


def settings_fragment(brain: core.Brain) -> dict:
    def entry(event: str, timeout: int, matcher: Optional[str] = None) -> dict:
        e: dict = {"hooks": [{"type": "command", "command": hook_command(brain, event), "timeout": timeout}]}
        if matcher:
            e["matcher"] = matcher
        return e

    return {
        "autoMemoryDirectory": _tilde(brain.root),
        "hooks": {
            "SessionStart": [entry("session-start", 45)],
            "Stop": [entry("stop", 45)],
            "PostToolUse": [entry("post-tool", 15, POST_TOOL_MATCHER)],
            "PreCompact": [entry("pre-compact", 10)],
            "SessionEnd": [entry("session-end", 10)],
            "PreToolUse": [{"matcher": "Bash", "hooks": [
                {"type": "command", "command": guard_command(brain), "timeout": GUARD_TIMEOUT}]}],
        },
    }


def rule_imports(brain: core.Brain) -> List[str]:
    rules = sorted((brain.root / "rules").glob("*.md")) if (brain.root / "rules").is_dir() else []
    return ["@%s/rules/%s" % (_tilde(brain.root), p.name) for p in rules]


def render(brain: core.Brain) -> str:
    return "\n".join([
        "Merge into this machine's ~/.claude/settings.json (keep its other settings and hooks):",
        json.dumps(settings_fragment(brain), indent=2),
        "",
        "Lines that must be in this machine's ~/.claude/CLAUDE.md (one per rules file):",
        *rule_imports(brain),
        "",
        "Then run: lack skills ; lack setup --check",
    ])


def doctor(brain: core.Brain, settings_path: Optional[Path] = None, claude_md: Optional[Path] = None) -> List[str]:
    """Problems with this machine's wiring; empty when everything is in place."""
    settings_path = settings_path or Path.home() / ".claude" / "settings.json"
    claude_md = claude_md or Path.home() / ".claude" / "CLAUDE.md"
    problems: List[str] = []
    try:
        settings = json.loads(settings_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ["cannot read %s (run: lack setup)" % settings_path]
    want = settings_fragment(brain)
    have_dir = str(settings.get("autoMemoryDirectory", ""))
    if os.path.abspath(os.path.expanduser(have_dir)) != str(brain.root):
        problems.append("autoMemoryDirectory is %r, expected %s" % (have_dir, want["autoMemoryDirectory"]))
    hooks = settings.get("hooks") if isinstance(settings.get("hooks"), dict) else {}
    if settings.get("disableAllHooks") is True:
        problems.append("disableAllHooks is true in %s: no hook runs, including the bash guard. Remove it." % settings_path)
    for event, entries in want["hooks"].items():
        needle = entries[0]["hooks"][0]["command"]
        entries_have = [e for e in hooks.get(event, []) if isinstance(e, dict)
                        if any(isinstance(h, dict) and h.get("command") == needle for h in e.get("hooks", []))]
        if not entries_have:
            problems.append("missing or outdated %s hook (run: lack setup)" % event)
        elif event == "PostToolUse":
            for e in entries_have:
                if e.get("matcher") != POST_TOOL_MATCHER:
                    problems.append("the PostToolUse hook has matcher %r, expected %r: some tool calls (reads, "
                                    "skills) would not reach the brain (run: lack setup --apply)"
                                    % (e.get("matcher"), POST_TOOL_MATCHER))
        elif event == "PreToolUse":
            for e in entries_have:
                if e.get("matcher") != "Bash":
                    problems.append("the bash guard entry has matcher %r, expected 'Bash': the guard would not "
                                    "run on Bash commands (run: lack setup)" % (e.get("matcher"),))
                for h in e.get("hooks", []):
                    to = h.get("timeout") if isinstance(h, dict) and h.get("command") == needle else None
                    if to is not None and (not isinstance(to, (int, float)) or isinstance(to, bool) or to < 12):
                        problems.append("the bash guard hook timeout is %r, expected %d: a hook timeout lets the "
                                        "command through (run: lack setup)" % (to, GUARD_TIMEOUT))
            stale = [h for e in hooks.get(event, []) if isinstance(e, dict)
                     for h in (e.get("hooks") if isinstance(e.get("hooks"), list) else [])
                     if _is_copy(h, needle) and h.get("command") != needle]
            if stale:
                problems.append("an older copy of the bash guard is still in %s, so the guard runs twice "
                                "(run: lack setup --apply)" % settings_path)
    guard = brain.root / "engine" / "guard" / "bash-guard.py"
    try:
        last = guard.read_text(encoding="utf-8").rstrip("\r\n").split("\n")[-1].rstrip("\r")
    except (OSError, ValueError):
        last = None
    if last is None:
        problems.append("the bash guard file %s is missing or unreadable: every Bash command is blocked except a "
                        "plain git clone of the lack repo" % guard)
    elif last != GUARD_SENTINEL:
        problems.append("the bash guard file %s lacks its end-of-file sentinel (truncated?): every Bash command is "
                        "blocked. Restore it from git" % guard)
    try:
        cmd_path, cmd_state = _command_state(brain)
        if cmd_state in ("missing", "outdated"):
            problems.append("the lack command is %s in %s: commands the engine names (lack sync, lack approve) "
                            "would not run as written (run: sh %s/engine/lack setup --apply)"
                            % ("not installed" if cmd_state == "missing" else "outdated", cmd_path.parent,
                               _tilde(brain.root)))
    except Exception:  # noqa: BLE001
        pass
    try:
        md_text = claude_md.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        md_text = ""
    md_lines = {l.strip() for l in md_text.splitlines()}
    for line in rule_imports(brain):
        if line not in md_lines:
            problems.append("%s does not import %s" % (claude_md, line))
    for target in _foreign_imports(brain, md_text, claude_md.parent):
        if "/memory/" in target.replace("\\", "/") and _import_path(target, claude_md.parent) is not None \
                and brain.rel(_import_path(target, claude_md.parent)) is None:
            problems.append("%s still imports %s from outside the brain (an old memory system?): it loads rules that "
                            "may contradict the brain. Run: lack setup --apply --replace %s"
                            % (claude_md, core.safe_text(target, 120, quote=False), core.safe_text(target, 120, quote=False)))
    return problems


def _import_path(target: str, base: Path) -> Optional[str]:
    try:
        p = os.path.expanduser(target)
        return p if os.path.isabs(p) else os.path.join(str(base), p)
    except (ValueError, OSError):
        return None


def _foreign_imports(brain: core.Brain, md_text: str, base: Path) -> List[str]:
    """Targets of every `@` import line (outside code fences) that does not point into the brain's rules/."""
    out: List[str] = []
    fence = False
    for raw in md_text.splitlines():
        line = raw.strip()
        if line.startswith(("```", "~~~")):
            fence = not fence
            continue
        if fence or not line.startswith("@") or len(line) < 2:
            continue
        target = line[1:].split()[0]
        p = _import_path(target, base)
        rel = brain.rel(p) if p is not None else None
        if rel is None or not rel.startswith("rules/"):
            out.append(target)
    return out


def install_skills(brain: core.Brain) -> List[str]:
    """Install brain skills into this machine's harness directories (paths from brain.config(): .local/config.json)."""
    from . import skills
    local = brain.config()
    target = Path(os.path.expanduser(str(local.get("skills_target") or "~/.claude/skills")))
    link_dir = local.get("skills_link_dir")
    excl = local.get("skills_link_exclude", [])
    links = []
    extra = local.get("skills_links")                 # [{"dir": ..., "exclude": [...]}], one per extra harness
    for item in extra if isinstance(extra, list) else []:
        if isinstance(item, dict) and isinstance(item.get("dir"), str) and item["dir"].strip():
            x = item.get("exclude", [])
            links.append((Path(os.path.expanduser(item["dir"])), [str(v) for v in x] if isinstance(x, list) else []))
    return skills.install(
        brain, target,
        link_dir=Path(os.path.expanduser(str(link_dir))) if link_dir else None,
        link_exclude=[str(x) for x in excl] if isinstance(excl, list) else [],
        links=links,
    )


# ---- cutover: switch a machine to Lack and back -------------------------------------------------

# The backup record lives next to the settings file, not in the brain: a brain that is deleted and cloned again
# (the usual recovery) must still be able to revert. {original path: {"backup": path or null if the file did not
# exist, "applied_sha256": sha256 of the bytes apply wrote}}.
# ---------------------------------------------------------------- the `lack` command

COMMAND_MARK = "# lack-command: written by `lack setup --apply`; `lack setup --revert` removes it."
COMMAND_DIRS = (".local/bin", "bin")        # under the home directory; used only when already on PATH


def _command_dir() -> Optional[Path]:
    """The first personal bin directory that exists and is on PATH; None when there is none (setup never
    creates one and never edits PATH)."""
    def norm(x) -> str:
        return os.path.normcase(os.path.normpath(os.path.expanduser(str(x))))
    on_path = {norm(d) for d in os.environ.get("PATH", "").split(os.pathsep) if d}
    for rel in COMMAND_DIRS:
        d = Path.home() / rel
        if d.is_dir() and norm(d) in on_path:
            return d
    return None


def command_text(brain: core.Brain) -> str:
    """A regular file, not a symlink (the brain refuses symlinks and the launcher is not executable in git):
    it hands every argument to the launcher."""
    t = _tilde(brain.root)
    root = "$HOME" + _dq(t[1:]) if t.startswith("~") else _dq(t)
    return '#!/bin/sh\n%s\nexec sh "%s/engine/lack" "$@"\n' % (COMMAND_MARK, root)


def _command_state(brain: core.Brain) -> Tuple[Optional[Path], str]:
    """(path, state): state is "none" (no bin directory on PATH), "missing", "current", "outdated" (ours,
    for another brain path or an older form) or "foreign" (not written by setup: never touched)."""
    d = _command_dir()
    if d is None:
        return None, "none"
    path = d / "lack"
    if path.is_symlink() or (path.exists() and not path.is_file()):
        return path, "foreign"
    try:
        have = path.read_bytes().decode("utf-8", "replace").replace("\r\n", "\n")
    except FileNotFoundError:
        return path, "missing"
    except OSError:
        return path, "foreign"
    if COMMAND_MARK not in have.split("\n"):
        return path, "foreign"
    return path, "current" if have == command_text(brain) else "outdated"


def install_command(brain: core.Brain) -> List[str]:
    """Put `lack` on PATH so the commands the engine's messages name can be run as written. Never raises."""
    try:
        path, state = _command_state(brain)
        if state in ("none", "current"):
            return []
        if state == "foreign":
            return ["command: %s exists and was not written by lack setup; left unchanged (run the engine as: "
                    "sh %s/engine/lack)." % (path, _tilde(brain.root))]
        _write_bytes(path, command_text(brain).encode("utf-8"), 0o755)
        return ["command: installed %s (runs sh %s/engine/lack)." % (path, _tilde(brain.root))]
    except Exception as e:  # noqa: BLE001
        return ["command: could not install the lack command (%s: %s)." % (type(e).__name__, e)]


def remove_command(brain: core.Brain) -> List[str]:
    """Remove the command file setup wrote; a file setup did not write is never touched. Never raises."""
    try:
        path, state = _command_state(brain)
        if state not in ("current", "outdated"):
            return []
        path.unlink()
        return ["command: removed %s." % path]
    except Exception as e:  # noqa: BLE001
        return ["command: could not remove the lack command (%s: %s)." % (type(e).__name__, e)]


BACKUP_RECORD = ".lack-setup-backup.json"
PROBE_OK_COMMAND = "echo lack-probe"
PROBE_BLOCK_COMMAND = "lack-guard-probe"


def _default_paths(settings_path: Optional[Path], claude_md: Optional[Path]) -> Tuple[Path, Path]:
    base = Path.home() / ".claude"
    return Path(settings_path) if settings_path else base / "settings.json", \
        Path(claude_md) if claude_md else base / "CLAUDE.md"


def _write_bytes(path: Path, data: bytes, mode: int) -> None:
    """Atomic write that keeps the file's permission bits (settings may hold tokens)."""
    tmp = path.with_name(".%s.lack-tmp.%d" % (path.name, os.getpid()))
    try:
        fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        os.chmod(str(tmp), mode)
        os.replace(str(tmp), str(path))
    finally:
        try:
            os.unlink(str(tmp))
        except OSError:
            pass


def _mode_of(path: Path, default: int) -> int:
    try:
        return stat.S_IMODE(path.stat().st_mode)
    except OSError:
        return default


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _record_path(settings_path: Path) -> Path:
    return settings_path.parent / BACKUP_RECORD


def _read_record(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    out = {}
    for k, v in data.items():
        if isinstance(v, str) or v is None:         # a record written before hashes were kept
            v = {"backup": v}
        if isinstance(v, dict):
            out[str(k)] = v
    return out


def _write_record(path: Path, record: dict) -> None:
    if record:
        core.atomic_write(path, json.dumps(record, indent=2) + "\n")
    else:
        try:
            path.unlink()
        except OSError:
            pass


def _unique_sibling(path: Path, tag: str) -> Path:
    stamp = time.strftime("%Y%m%d-%H%M%S")
    cand = path.with_name("%s.%s-%s" % (path.name, tag, stamp))
    n = 1
    while cand.exists():
        cand = path.with_name("%s.%s-%s-%d" % (path.name, tag, stamp, n))
        n += 1
    return cand


def _new_backup_path(path: Path) -> Path:
    return _unique_sibling(path, "lack-backup")


def _guard_family(command: str) -> Optional[str]:
    """The `G="<path>/engine/guard/bash-guard.py"` head of a guard wrapper, or None for any other command.
    A wrapper written by an older engine (other message text, other recovery URL) has the same head, so an
    update replaces it instead of leaving two guards side by side."""
    if command.startswith('G="') and GUARD_SENTINEL in command:
        head = command.split(";", 1)[0]
        if head.endswith('/engine/guard/bash-guard.py"'):
            return head
    return None


def _is_copy(h, cmd: str) -> bool:
    """True when hook `h` runs `cmd` or an older version of the same Lack guard."""
    if not (isinstance(h, dict) and isinstance(h.get("command"), str)):
        return False
    if h["command"] == cmd:
        return True
    fam = _guard_family(cmd)
    return fam is not None and _guard_family(h["command"]) == fam


def _same_hook_entry(a: dict, b: dict) -> bool:
    return a == b


def _merge_settings(brain: core.Brain, old: dict, replace: List[str]) -> dict:
    """The settings with the Lack fragment merged in; everything else keeps its content and order.

    A Lack hook that is already present but differs from the fragment's entry (matcher, timeout, or any other
    field) is replaced by the fragment's entry: comparing only the command would keep a stale matcher or a
    timeout that lets a command through."""
    frag = settings_fragment(brain)
    new = copy.deepcopy(old)
    new["autoMemoryDirectory"] = frag["autoMemoryDirectory"]
    if "hooks" not in new:
        new["hooks"] = {}
    if not isinstance(new["hooks"], dict):
        raise ValueError("\"hooks\" in the settings file is not an object")
    for event, lack_entries in frag["hooks"].items():
        have = new["hooks"].get(event, [])
        if not isinstance(have, list):
            raise ValueError("hooks.%s in the settings file is not a list" % event)
        kept = []
        for entry in have:
            if replace and isinstance(entry, dict) and isinstance(entry.get("hooks"), list):
                inner = [h for h in entry["hooks"]
                         if not (isinstance(h, dict) and isinstance(h.get("command"), str)
                                 and any(r in h["command"] for r in replace))]
                if len(inner) != len(entry["hooks"]):
                    if not inner:
                        continue            # the whole entry belonged to the old system
                    entry = dict(entry, hooks=inner)
            kept.append(entry)
        for lack_entry in lack_entries:
            cmd = lack_entry["hooks"][0]["command"]
            if any(_same_hook_entry(e, lack_entry) for e in kept):
                kept = _drop_other_copies(kept, lack_entry, cmd)
                continue
            # Replace stale copies of this Lack hook; the first one that held only that hook keeps its position.
            placed = False
            rebuilt = []
            for e in kept:
                if not (isinstance(e, dict) and isinstance(e.get("hooks"), list)
                        and any(_is_copy(h, cmd) for h in e["hooks"])):
                    rebuilt.append(e)
                    continue
                others = [h for h in e["hooks"] if not _is_copy(h, cmd)]
                if others:
                    rebuilt.append(dict(e, hooks=others))
                elif not placed:
                    rebuilt.append(lack_entry)
                    placed = True
            if not placed:
                rebuilt.append(lack_entry)
            kept = rebuilt
        new["hooks"][event] = kept
    return new


def _drop_other_copies(kept: list, lack_entry: dict, cmd: str) -> list:
    """Keep the one identical entry; remove the command from every other (stale) entry."""
    out = []
    seen = False
    for e in kept:
        if e == lack_entry:
            if not seen:
                out.append(e)
                seen = True
            continue
        if isinstance(e, dict) and isinstance(e.get("hooks"), list) \
                and any(_is_copy(h, cmd) for h in e["hooks"]):
            others = [h for h in e["hooks"] if not _is_copy(h, cmd)]
            if others:
                out.append(dict(e, hooks=others))
            continue
        out.append(e)
    return out


def _guard_problem(brain: core.Brain, settings: dict) -> Optional[str]:
    """Why the merged settings would leave Bash commands unguarded, or None."""
    if settings.get("disableAllHooks") is True:
        return "disableAllHooks is true in the settings file: no hook would run, including the bash guard. Remove it first."
    want = guard_command(brain)
    pre = settings.get("hooks", {}).get("PreToolUse", [])
    stale = [h for e in (pre if isinstance(pre, list) else []) if isinstance(e, dict)
             for h in (e.get("hooks") if isinstance(e.get("hooks"), list) else [])
             if _is_copy(h, want) and h.get("command") != want]
    if stale:
        return "an older copy of the Lack bash guard is still in the settings (run: lack setup --apply)."
    for e in pre if isinstance(pre, list) else []:
        if not (isinstance(e, dict) and e.get("matcher") == "Bash" and isinstance(e.get("hooks"), list)):
            continue
        for h in e["hooks"]:
            if isinstance(h, dict) and h.get("command") == want:
                to = h.get("timeout")
                if isinstance(to, bool) or not isinstance(to, (int, float)) or to < 12:
                    return ("the bash guard hook timeout is %r, expected %d: a hook timeout lets the command through."
                            % (to, GUARD_TIMEOUT))
                return None
    return "the merged settings have no PreToolUse entry with matcher 'Bash' running the Lack bash guard."


def _guard_file_problem(brain: core.Brain) -> Optional[str]:
    guard = brain.root / "engine" / "guard" / "bash-guard.py"
    try:
        last = guard.read_text(encoding="utf-8").rstrip("\r\n").split("\n")[-1].rstrip("\r")
    except (OSError, ValueError):
        return "the guard file %s is missing or unreadable: every Bash command would be blocked." % guard
    if last != GUARD_SENTINEL:
        return "the guard file %s lacks its end-of-file sentinel (truncated?): every Bash command would be blocked." % guard
    return None


def probe_guard(brain: core.Brain) -> Optional[str]:
    """Run the guard wrapper exactly as the harness would and check it decides correctly; a problem text, or None.

    Two probes through `bash -c <guard_command>` with hook JSON on stdin: `echo lack-probe` must exit 0 and
    `lack-guard-probe` must exit 2. A structurally correct wrapper can still fail on this machine (the
    wrong `timeout` program first on PATH, a Python stub, a different HOME), and a wrapper that blocks every
    command would lock the agent out of the shell that `lack setup --revert` itself needs. Nothing is executed:
    the guard only reads the JSON. Tests patch this function."""
    bash = shutil.which("bash")
    if not bash:
        return "no bash was found on PATH, so the guard wrapper could not be tried; install Git Bash/bash first."
    cmd = guard_command(brain)
    cwd = str(brain.root) if brain.root.is_dir() else None
    for command, want in ((PROBE_OK_COMMAND, 0), (PROBE_BLOCK_COMMAND, 2)):
        payload = json.dumps({"hook_event_name": "PreToolUse", "tool_name": "Bash",
                              "tool_input": {"command": command}, "cwd": cwd or ""}).encode("utf-8")
        try:
            p = subprocess.run([bash, "-c", cmd], input=payload, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                               timeout=30, cwd=cwd)
        except (OSError, subprocess.SubprocessError) as e:
            return "probe `%s` could not run the guard wrapper (%s: %s)." % (command, type(e).__name__,
                                                                           core.safe_text(e, 120, quote=False))
        if p.returncode != want:
            err = core.safe_text(p.stderr.decode("utf-8", "replace"), 400, quote=False)
            return ("probe `%s` exited %s, expected %d. The wrapper would %s. Wrapper stderr: %s"
                    % (command, p.returncode, want,
                       "block every Bash command" if want == 0 else "let a command the guard must block through",
                       err or "(empty)"))
    return None


def _merge_imports(text: str, replace: List[str], imports: List[str]) -> str:
    eol = "\r\n" if "\r\n" in text else "\n"
    lines = text.splitlines(keepends=True)
    if replace:
        lines = [l for l in lines if not (l.startswith("@") and any(r in l for r in replace))]
    out = "".join(lines)
    have = {l.strip() for l in out.splitlines()}
    missing = [i for i in imports if i not in have]
    if not missing:
        return out
    if out and not out.endswith("\n"):
        out += eol
    if out.strip() and not (out.endswith(eol + eol) or out.endswith("\n\n")):
        out += eol
    return out + "".join(m + eol for m in missing)


def apply(brain: core.Brain, settings_path: Optional[Path] = None, claude_md: Optional[Path] = None,
          replace: Iterable[str] = ()) -> List[str]:
    """Merge the Lack wiring into the machine's settings and CLAUDE.md. Never raises; changes nothing on error."""
    try:
        return _apply(brain, *_default_paths(settings_path, claude_md), [r for r in replace if r])
    except Exception as e:
        return ["lack setup apply failed (%s: %s); nothing was changed unless listed above." % (type(e).__name__, e)]


def _import_notes(brain: core.Brain, md_text: str, md_dir: Path) -> List[str]:
    foreign = _foreign_imports(brain, md_text, md_dir)
    if not foreign:
        return []
    shown = ", ".join(core.safe_text(t, 100, quote=False) for t in foreign[:8]) + (" ..." if len(foreign) > 8 else "")
    return ["still imported from elsewhere: %s; pass --replace <text> to remove an old brain's import." % shown]


def _apply(brain: core.Brain, settings_path: Path, claude_md: Path, replace: List[str]) -> List[str]:
    for p in (settings_path, claude_md):
        if p.is_symlink():
            return ["%s is a symlink; nothing changed. Point --settings/--claude-md at the real file." % p]
    old_bytes: Optional[bytes] = None
    old_settings: dict = {}
    if settings_path.exists():
        old_bytes = settings_path.read_bytes()
        try:
            old_settings = json.loads(old_bytes.decode("utf-8-sig"))
        except ValueError:
            return ["%s is not valid JSON; nothing changed. Fix the file, then run lack setup --apply again." % settings_path]
        if not isinstance(old_settings, dict):
            return ["%s is not a JSON object; nothing changed." % settings_path]
    try:
        new_settings = _merge_settings(brain, old_settings, replace)
    except ValueError as e:
        return ["%s; nothing changed." % e]
    problem = _guard_problem(brain, new_settings) or _guard_file_problem(brain)
    if not problem:
        problem = probe_guard(brain)          # the structure is right; now prove it works on this machine
    if problem:
        return ["refusing to apply: %s Nothing was changed." % problem]
    new_text = json.dumps(new_settings, indent=2, ensure_ascii=False) + "\n"

    md_exists = claude_md.exists()
    old_md_bytes = claude_md.read_bytes() if md_exists else b""
    try:
        old_md = old_md_bytes.decode("utf-8")
    except UnicodeDecodeError:
        return ["%s is not valid UTF-8; nothing changed." % claude_md]
    new_md = _merge_imports(old_md, replace, rule_imports(brain))

    settings_changed = json.dumps(new_settings, ensure_ascii=False) != json.dumps(old_settings, ensure_ascii=False) \
        or old_bytes is None
    md_changed = new_md != old_md or not md_exists
    msgs: List[str] = []
    if not settings_changed:
        msgs.append("settings: %s already wired, unchanged." % settings_path)
    if not md_changed:
        msgs.append("CLAUDE.md: %s already imports the rules, unchanged." % claude_md)
    notes = _import_notes(brain, new_md, claude_md.parent)
    if not (settings_changed or md_changed):
        return msgs + install_command(brain) + notes

    record_file = _record_path(settings_path)
    record = _read_record(record_file)
    todo = [(settings_path, settings_changed, new_text.encode("utf-8"), 0o600, "settings"),
            (claude_md, md_changed, new_md.encode("utf-8"), 0o644, "CLAUDE.md")]
    for path, changed, data, _mode, _label in todo:
        key = str(path)
        if not changed:
            continue
        if key in record:
            b = record[key].get("backup")
            if b is not None and not Path(b).is_file():
                return ["the recorded backup %s of %s is missing; nothing changed. Restore it or delete %s, then retry."
                        % (b, path, record_file)]
            continue
        if path.exists():
            backup = _new_backup_path(path)
            shutil.copy2(str(path), str(backup))
            record[key] = {"backup": str(backup)}
        else:
            record[key] = {"backup": None}
    for path, changed, data, _mode, _label in todo:
        if changed:
            record[str(path)]["applied_sha256"] = _sha(data)
    _write_record(record_file, record)

    written: List[Path] = []
    try:
        for path, changed, data, mode, label in todo:
            if not changed:
                continue
            path.parent.mkdir(parents=True, exist_ok=True)
            _write_bytes(path, data, _mode_of(path, mode))
            written.append(path)
            msgs.append("%s: updated %s (backup: %s)" % (label, path, record[str(path)].get("backup") or "none, file did not exist"))
    except Exception as e:
        for path in written:                      # undo the half-applied state
            b = record[str(path)].get("backup")
            try:
                if b:
                    _write_bytes(path, Path(b).read_bytes(), _mode_of(Path(b), 0o644))
                else:
                    path.unlink()
            except OSError:
                pass
        return ["apply failed while writing (%s: %s); restored the files it had already changed." % (type(e).__name__, e)]
    return msgs + install_command(brain) + notes


def revert(brain: core.Brain, settings_path: Optional[Path] = None, claude_md: Optional[Path] = None) -> List[str]:
    """Restore settings and CLAUDE.md from the backups `apply` recorded. Never raises."""
    try:
        return _revert(brain, *_default_paths(settings_path, claude_md)) + remove_command(brain)
    except Exception as e:
        return ["lack setup revert failed (%s: %s)." % (type(e).__name__, e)]


def _save_prerevert(path: Path) -> Optional[Path]:
    """Copy the file as it is now aside, so a revert never destroys edits made after apply."""
    try:
        if not path.is_file():
            return None
        dst = _unique_sibling(path, "lack-prerevert")
        shutil.copy2(str(path), str(dst))
        return dst
    except OSError:
        return None


def _changed_since_apply(path: Path, rec: dict) -> bool:
    """True when the file's bytes are not the ones apply wrote (or apply's hash is unknown)."""
    want = rec.get("applied_sha256")
    try:
        return want is None or _sha(path.read_bytes()) != want
    except OSError:
        return False


def _revert(brain: core.Brain, settings_path: Path, claude_md: Path) -> List[str]:
    record_file = _record_path(settings_path)
    record = _read_record(record_file)
    mine = [str(p) for p in (settings_path, claude_md) if str(p) in record]
    if not mine:
        return _revert_from_backup_files(record_file, settings_path, claude_md)
    msgs: List[str] = []
    for key in mine:
        path, rec = Path(key), record[key]
        backup = rec.get("backup")
        if path.is_symlink():
            msgs.append("%s is a symlink; left unchanged." % path)
            continue
        aside = _save_prerevert(path) if path.exists() and _changed_since_apply(path, rec) else None
        note = " (it had changed since apply; the current file is saved as %s)" % aside if aside else ""
        if backup is None:
            try:
                path.unlink()
                msgs.append("%s did not exist before apply; removed it%s." % (path, note))
            except FileNotFoundError:
                msgs.append("%s did not exist before apply and is already gone." % path)
            del record[key]
            continue
        b = Path(backup)
        if not b.is_file():
            msgs.append("backup %s of %s is missing; left %s unchanged (record kept)." % (b, path, path))
            if aside:
                try:
                    aside.unlink()
                except OSError:
                    pass
            continue
        _write_bytes(path, b.read_bytes(), _mode_of(b, 0o644))
        msgs.append("restored %s from %s%s" % (path, b, note))
        del record[key]
    _write_record(record_file, record)
    return msgs


def _revert_from_backup_files(record_file: Path, settings_path: Path, claude_md: Path) -> List[str]:
    """No record (it was deleted, or apply ran from another account): the oldest `*.lack-backup-*` file next to each
    target is the pre-Lack state. The current file is always saved aside first (its hash is unknown)."""
    msgs: List[str] = []
    for path in (settings_path, claude_md):
        if path.is_symlink():
            msgs.append("%s is a symlink; left unchanged." % path)
            continue
        cands = sorted(c for c in path.parent.glob(path.name + ".lack-backup-*") if c.is_file())
        if not cands:
            continue
        b = cands[0]
        try:
            if path.is_file() and path.read_bytes() == b.read_bytes():
                msgs.append("%s already equals its oldest backup %s; nothing changed." % (path, b))
                continue
        except OSError:
            pass
        aside = _save_prerevert(path)
        _write_bytes(path, b.read_bytes(), _mode_of(b, 0o644))
        msgs.append("no backup record (%s); restored %s from the oldest backup file %s%s"
                    % (record_file, path, b, " (the file it replaced is saved as %s)" % aside if aside else ""))
    return msgs or ["no recorded backup for these files (%s) and no *.lack-backup-* file next to them; nothing changed."
                    % record_file]
