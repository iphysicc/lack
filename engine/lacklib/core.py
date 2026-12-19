"""lacklib.core: the shared contract every engine module builds on.

Holds the brain layout, the frontmatter parser, the note model, machine config,
locks, the git helper, the harness-neutral hook event, session traces and the
text scanners. Other modules import from here and never re-derive these.

Stdlib only, Python 3.8+, must run on Linux and on Windows under Git Bash.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import posixpath
import re
import time
import unicodedata
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, Iterator, List, NamedTuple, Optional, Set, Tuple

# ---------------------------------------------------------------- layout

# Content directories and the memory types (harness `metadata.type`) each allows.
CONTENT_DIRS: Dict[str, Set[str]] = {
    "rules": {"feedback"},
    "me": {"user"},
    "notes": {"project", "reference"},
    "decisions": {"project"},
    "machines": {"project", "reference"},
}
# Top-level files and directories that may exist in the brain root.
ROOT_FILES = {"README.md", "LICENSE", "MEMORY.md", "open.md", ".gitignore", ".gitattributes"}
# The public template. A brain whose origin is this repository never pushes (see sync and lack init).
UPSTREAM_REPO = "iphysicc/lack"
ROOT_DIRS = set(CONTENT_DIRS) | {"skills", "engine", ".git", ".github", ".local", ".obsidian", ".trash"}
# Remote changes under these prefixes wait for approval before they merge.
GATED_PREFIXES = ("engine/", "rules/", "skills/")
# The only paths that merge from the remote without approval: plain notes. Everything else is
# gated or refused (see sync.py). Kept here so hooks and sync agree on what "free" means.
FREE_PATH_RES = (
    re.compile(r"^(notes|me|decisions)/[a-z0-9][a-z0-9-]*\.md$"),
    re.compile(r"^machines/[A-Za-z0-9][A-Za-z0-9_-]*/[a-z0-9][a-z0-9-]*\.md$"),
    re.compile(r"^open\.md$"),
)


def is_free_path(rel: str) -> bool:
    return any(r.match(rel) for r in FREE_PATH_RES)


INDEX_FILE = "MEMORY.md"
OPEN_FILE = "open.md"
DECISION_STATUSES = {"active", "superseded", "rejected"}
DECISION_SOURCES = {"owner", "agent"}
# Areas a decision may name besides an existing note name.
FIXED_AREAS = {"global", "lack"}

# Lack's own frontmatter fields. Claude Code rewrites every memory file it writes so that only
# `name` and `description` stay at the root and everything else sits under `metadata:` (checked
# 2026-11-30, 2.1.322). That is the canonical place; a hand-written file may still carry them at
# the root, so `load_note` exposes them in `Note.fm` wherever they were found.
LACK_FIELDS = ("status", "area", "source", "supersedes", "superseded_by", "retires",
               "verified", "review_at", "review_needs", "review_days")

NAME_RE = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)*$")
DATE_RE = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")
DECISION_NAME_RE = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}-[a-z0-9]+(-[a-z0-9]+)*$")
WIKILINK_RE = re.compile(r"\[\[([^\]|#]+)(?:[|#][^\]]*)?\]\]")

# Size budgets in bytes.
BUDGET_RULES_TOTAL = 12_000   # everything under rules/ is loaded every session
BUDGET_INDEX = 20_000         # harness loads the first 25 KB / 200 lines of MEMORY.md
BUDGET_INDEX_LINES = 180
BUDGET_NOTE = 12_000
BUDGET_SKILL = 12_000
MAX_DESCRIPTION = 200

# ---------------------------------------------------------------- scanners

# Lines that must never be committed. Shared by `check` and `sync`.
SECRET_RE = re.compile(
    r"sk-ant-[A-Za-z0-9_-]{16}|sk-proj-[A-Za-z0-9_-]{20}|sk_(live|test)_[A-Za-z0-9_-]{20}"
    r"|polar_oat_[A-Za-z0-9_-]{20}|gh[pousr]_[A-Za-z0-9]{30}|github_pat_[A-Za-z0-9_]{20}"
    r"|AKIA[0-9A-Z]{16}|AIza[0-9A-Za-z_-]{35}|K00[0-9][A-Za-z0-9+/=]{24}"
    r"|-----BEGIN [A-Z ]*PRIVATE KEY|xox[abprs]-[0-9A-Za-z-]{10}|xapp-[0-9A-Za-z-]{10}"
    r"|npm_[A-Za-z0-9]{36}|rk_(live|test)_[A-Za-z0-9]{20}|sk-[A-Za-z0-9]{40,}"
    r"|eyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}"
    r"|https://discord(app)?\.com/api/webhooks/[0-9]{17,}/[A-Za-z0-9_-]{40}"
    r"|(postgres(ql)?|mongodb(\+srv)?|redis|mysql|mariadb|amqps?)://[^/\s:@]+:[^/\s@]{10,}@"
)
CONFLICT_RE = re.compile(r"^(<{7,} |>{7,} |={7,}$)")
# Invisible characters used to hide instructions: zero-width, bidi controls, word joiners, a BOM
# that is not at file start, soft hyphen, combining grapheme joiner, Hangul fillers, line and
# paragraph separators, interlinear annotation marks, variation selectors (not U+FE0F, the emoji
# presentation selector) and Unicode tag characters. Escapes only: no literal invisible characters.
HIDDEN_UNICODE_RE = re.compile(
    "[\u200b-\u200f\u202a-\u202e\u2060-\u2064\u2066-\u2069\ufeff\U000e0000-\U000e007f"
    "\u00ad\u034f\u115f\u1160\u3164\u2028\u2029\ufff9-\ufffb\ufe00-\ufe0e\U000e0100-\U000e01ef]"
)
# C0/C1 control characters other than tab, line feed and carriage return (ESC hides text behind
# terminal escape sequences, U+0085 reads as a line break). NUL is reported separately.
CONTROL_RE = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]")
# English-only rule (on unless .local/config.json sets "english_only": false): letters outside ASCII may
# appear inside double quotes or backticks (verbatim quotes, identifiers), nowhere else.
NON_ASCII_RE = re.compile(r"[^\x00-\x7f]")
QUOTED_SPAN_RE = re.compile(r'"[^"\n]*"|`[^`\n]*`|“[^”\n]*”')


def non_english_outside_quotes(line: str, allowed: tuple = ()) -> bool:
    """True when a line has a non-ASCII letter outside quotes and backticks (symbols and dashes are fine).
    `allowed` words (names, from .local/config.json "allowed_words") are skipped."""
    line = QUOTED_SPAN_RE.sub("", line)
    for w in allowed:
        line = line.replace(w, "")
    return any(ch.isalpha() for ch in NON_ASCII_RE.findall(line))


# ---------------------------------------------------------------- brain

def _hostname() -> str:
    import socket  # imported here: hooks run on every tool call and most never need it
    try:
        return socket.gethostname() or "unknown"
    except OSError:
        return "unknown"


def default_root() -> Path:
    env = os.environ.get("LACK_HOME")
    if env:
        return Path(env).expanduser().resolve()
    return Path(__file__).resolve().parent.parent.parent


class Brain:
    """One checkout of the brain. Tests point `root` at a temp directory."""

    def __init__(self, root: Optional[Path] = None, host: Optional[str] = None):
        self.root = Path(root).resolve() if root else default_root()
        self.host = host or os.environ.get("LACK_HOST") or _hostname()
        self.local = self.root / ".local"

    # paths
    def rel(self, path) -> Optional[str]:
        """Path relative to the brain root with forward slashes, or None if outside."""
        try:
            p = os.path.realpath(os.path.expanduser(str(path)))
            root = str(self.root)
            nt = os.name == "nt"
            if nt:
                p, root = p.replace("\\", "/"), root.replace("\\", "/")
            root = root.rstrip("/") or "/"
            a, b = (p.lower(), root.lower()) if nt else (p, root)
            if a == b:
                return "."
            prefix = b if b.endswith("/") else b + "/"
            return p[len(prefix):] if a.startswith(prefix) else None
        except (ValueError, OSError):
            return None

    def abs(self, rel: str) -> Path:
        return self.root / rel

    def ensure_local(self) -> Path:
        self.local.mkdir(parents=True, exist_ok=True)
        return self.local

    # machine config: .local/config.json (machine-local, never synced: it names paths and repos that
    # the engine reads and runs git in, so nothing from the remote may write it)
    def config(self) -> dict:
        try:
            with open(self.local / "config.json", encoding="utf-8") as f:
                data = json.load(f)
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    # locks: mkdir is atomic on every platform we run on
    @contextlib.contextmanager
    def lock(self, name: str, stale_seconds: int = 120, wait_seconds: float = 0.0):
        """Yield True if the lock was taken, False if another process holds it."""
        d = self.ensure_local() / ("%s.lock.d" % name)
        deadline = time.time() + wait_seconds
        got = False
        while True:
            try:
                os.mkdir(d)
                got = True
                break
            except FileExistsError:
                try:
                    if time.time() - d.stat().st_mtime > stale_seconds:
                        os.rmdir(d)
                        continue
                except OSError:
                    pass
                if time.time() >= deadline:
                    break
                time.sleep(0.1)
            except OSError:
                break
        try:
            yield got
        finally:
            if got:
                with contextlib.suppress(OSError):
                    os.rmdir(d)

    # git
    def git(self, *args: str, timeout: Optional[float] = 30, stdin: Optional[str] = None) -> Tuple[int, str, str]:
        """Run git in the brain root. Never raises; returns (returncode, stdout, stderr).

        The child never prompts (no tty, no credential or ssh password prompt), never inherits a
        GIT_DIR that points elsewhere, and on timeout its whole process group is killed.
        """
        import subprocess  # imported here to keep hook start-up fast
        env = dict(os.environ, GIT_TERMINAL_PROMPT="0", GIT_OPTIONAL_LOCKS="0", GCM_INTERACTIVE="never")
        for k in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE"):
            env.pop(k, None)
        if not env.get("GIT_SSH_COMMAND"):
            env["GIT_SSH_COMMAND"] = "ssh -oBatchMode=yes"
        kw: dict = {}
        if os.name == "nt":
            kw["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        else:
            kw["start_new_session"] = True
        try:
            proc = subprocess.Popen(
                ["git", "-c", "core.quotePath=false", *args], cwd=str(self.root), env=env,
                stdin=subprocess.PIPE if stdin is not None else subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8",
                errors="replace", **kw)
        except OSError as e:
            return 127, "", str(e)
        try:
            out, err = proc.communicate(input=stdin, timeout=timeout)
            return proc.returncode, out, err
        except subprocess.TimeoutExpired:
            _kill_tree(proc)
            try:
                proc.communicate(timeout=2)
            except Exception:
                pass
            return GIT_TIMEOUT_RC, "", "git %s timed out" % (args[0] if args else "")
        except OSError as e:
            _kill_tree(proc)
            return 127, "", str(e)


GIT_TIMEOUT_RC = 124     # Brain.git's exit code when it killed git at the timeout (as timeout(1) reports it)


def _kill_tree(proc) -> None:
    """Kill a child and everything it started (git spawns ssh, credential helpers, hooks)."""
    import subprocess
    with contextlib.suppress(Exception):
        if os.name == "nt":
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)], capture_output=True, timeout=5)
        else:
            import signal
            os.killpg(proc.pid, signal.SIGKILL)
    with contextlib.suppress(Exception):
        proc.kill()


def atomic_write(path: Path, text: str) -> None:
    """Write through a temp file and rename, so readers never see a half file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(".%s.tmp.%d" % (path.name, os.getpid()))
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)
    os.replace(tmp, path)


_UNSAFE_CATEGORIES = frozenset(("Cc", "Cf", "Cs", "Zl", "Zp"))


def _unsafe_char(c: str) -> bool:
    return unicodedata.category(c) in _UNSAFE_CATEGORIES or bool(HIDDEN_UNICODE_RE.match(c))


def safe_text(s, limit: int = 80, quote: bool = True) -> str:
    """The one sanitizer for text that comes from a brain file or the remote (note names, descriptions,
    field values, link targets, file names, open.md lines) before it is put into agent context.

    Every character in Unicode categories Cc, Cf, Cs, Zl, Zp (and the invisible characters the scanner
    blocks) becomes `?`, runs of whitespace collapse to one space, the result is cut to `limit`
    characters (an ellipsis counts), and it is wrapped in backticks when `quote` is true (backticks
    inside the text become apostrophes then).
    """
    t = "".join("?" if _unsafe_char(c) else c for c in str(s))
    t = " ".join(t.split())
    if quote:
        t = t.replace("`", "'")
    if len(t) > limit:
        t = t[: max(0, limit - 3)] + "..."
    return "`%s`" % t if quote else t


def safe_block(text) -> str:
    """Last-line defence for a whole block of engine output: keep newlines (and tabs as spaces), turn every
    other unsafe character into `?`. No whitespace collapsing, no cutting."""
    return "".join(c if c == "\n" else (" " if c in "\t\r" else ("?" if _unsafe_char(c) else c)) for c in str(text))


def today() -> str:
    return time.strftime("%Y-%m-%d")


# ---------------------------------------------------------------- frontmatter

def parse_frontmatter(text: str) -> Tuple[dict, str, List[str]]:
    """Parse the YAML subset the brain uses. Returns (fields, body, errors).

    Supported: `key: value` at the root, and one nested level (`metadata:` with
    indented `key: value` lines), quoted or bare scalars. Anything else is
    reported as an error rather than guessed at. Nested maps come back as dicts.
    """
    errors: List[str] = []
    if not text.startswith("---"):
        return {}, text, ["missing frontmatter"]
    lines = text.split("\n")
    end = None
    for i in range(1, len(lines)):
        if lines[i].rstrip() == "---":
            end = i
            break
    if end is None:
        return {}, text, ["frontmatter is not closed"]
    fields: dict = {}
    parent: Optional[str] = None
    for n, raw in enumerate(lines[1:end], start=2):
        if not raw.strip() or raw.lstrip().startswith("#"):
            continue
        indent = len(raw) - len(raw.lstrip(" "))
        m = re.match(r"^\s*([A-Za-z_][A-Za-z0-9_-]*):(?:\s+(.*)|\s*)$", raw)
        if not m:
            errors.append("frontmatter line %d is not `key: value`" % n)
            continue
        key, val = m.group(1), (m.group(2) or "").strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in "\"'":
            val = val[1:-1]
        if indent == 0:
            if key in fields:
                errors.append("duplicate frontmatter key `%s`" % key)
            if val == "":
                fields[key] = {}
                parent = key
            else:
                fields[key] = val
                parent = None
        else:
            if parent is None or not isinstance(fields.get(parent), dict):
                errors.append("frontmatter line %d is indented under no key" % n)
                continue
            if key in fields[parent]:
                errors.append("duplicate frontmatter key `%s.%s`" % (parent, key))
            fields[parent][key] = val
    body = "\n".join(lines[end + 1:])
    return fields, body, errors


@dataclass
class Note:
    rel: str                 # path relative to the brain root, forward slashes
    kind: str                # top-level directory: rules, me, notes, decisions, machines, skills
    name: str                # frontmatter `name`, or the file stem when missing
    stem: str                # file stem (skills: the skill directory name)
    description: str
    type: str                # metadata.type
    fm: dict
    body: str
    text: str
    errors: List[str] = field(default_factory=list)

    def get(self, key: str, default: str = "") -> str:
        v = self.fm.get(key, default)
        return v if isinstance(v, str) else default


def load_note(brain: Brain, rel: str) -> Optional[Note]:
    try:
        text = brain.abs(rel).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    fm, body, errors = parse_frontmatter(text)
    parts = rel.split("/")
    stem = parts[1] if parts[0] == "skills" and len(parts) > 2 else Path(rel).stem
    meta = fm.get("metadata") if isinstance(fm.get("metadata"), dict) else {}
    for key in LACK_FIELDS:
        if key not in fm and isinstance(meta.get(key), str):
            fm[key] = meta[key]
    name = fm.get("name") if isinstance(fm.get("name"), str) else stem
    desc = fm.get("description") if isinstance(fm.get("description"), str) else ""
    return Note(rel=rel, kind=parts[0], name=name, stem=stem, description=desc,
                type=meta.get("type", ""), fm=fm, body=body, text=text, errors=errors)


def iter_note_paths(brain: Brain) -> Iterator[str]:
    """Every memory file: *.md under content dirs, plus skills/<name>/SKILL.md. Sorted."""
    out: List[str] = []
    for d in CONTENT_DIRS:
        base = brain.root / d
        if base.is_dir():
            out.extend(p.relative_to(brain.root).as_posix() for p in base.rglob("*.md"))
    sk = brain.root / "skills"
    if sk.is_dir():
        out.extend(p.relative_to(brain.root).as_posix() for p in sk.glob("*/SKILL.md"))
    return iter(sorted(out))


def iter_notes(brain: Brain) -> Iterator[Note]:
    for rel in iter_note_paths(brain):
        n = load_note(brain, rel)
        if n is not None:
            yield n


def visible_on_this_machine(brain: Brain, rel: str) -> bool:
    """machines/<host>/ notes belong to one machine; everything else is shared."""
    parts = rel.split("/")
    return parts[0] != "machines" or (len(parts) > 2 and parts[1] == brain.host)


# ---------------------------------------------------------------- hook events

@dataclass
class Event:
    """Harness-neutral hook input. Claude Code and Antigravity adapters both produce this."""
    name: str                       # session-start, post-tool, stop, pre-compact, session-end
    session: str = ""
    cwd: str = ""
    source: str = ""                # session-start: startup | resume | clear | compact
    tool: str = ""                  # post-tool: Read, Write, Edit, NotebookEdit, Bash, Skill, ...
    file_path: str = ""
    command: str = ""
    skill: str = ""
    stop_active: bool = False       # stop: the harness is already continuing because of a stop hook
    agent: str = "claude"           # which harness produced the event
    budget: float = 0               # seconds the harness gives its hooks for sync work; 0 = the engine's default

    @staticmethod
    def from_claude(data: dict) -> "Event":
        names = {"SessionStart": "session-start", "PostToolUse": "post-tool", "Stop": "stop",
                 "PreCompact": "pre-compact", "SessionEnd": "session-end"}
        ti = data.get("tool_input") if isinstance(data.get("tool_input"), dict) else {}
        return Event(
            name=names.get(str(data.get("hook_event_name", "")), str(data.get("hook_event_name", ""))),
            session=re.sub(r"[^A-Za-z0-9_-]", "", str(data.get("session_id", ""))),
            cwd=str(data.get("cwd", "")),
            source=str(data.get("source", "")),
            tool=str(data.get("tool_name", "")),
            file_path=str(ti.get("file_path") or ti.get("notebook_path") or ""),
            command=str(ti.get("command", "")),
            skill=str(ti.get("skill", "")),
            stop_active=bool(data.get("stop_hook_active", False)),
        )

    @staticmethod
    def from_normalized(data: dict) -> "Event":
        keys = ("name", "session", "cwd", "source", "tool", "file_path", "command", "skill", "agent")
        ev = Event(**{k: str(data.get(k, "")) for k in keys if k in data})
        ev.session = re.sub(r"[^A-Za-z0-9_-]", "", ev.session)
        ev.stop_active = str(data.get("stop_active", "")).lower() in ("1", "true")
        try:
            b = data.get("budget", 0)
            ev.budget = 0 if isinstance(b, bool) else max(0.0, min(float(b), 600.0))
        except (TypeError, ValueError):
            ev.budget = 0
        if ev.budget != ev.budget:      # NaN
            ev.budget = 0
        return ev


# ---------------------------------------------------------------- session traces

LIVE_WINDOW = 12 * 3600     # a session with a trace entry this recent may still be writing
SETTLE_SECONDS = 120        # an unclaimed dirty file older than this is safe to commit


def _sessions_dir(brain: Brain) -> Path:
    d = brain.ensure_local() / "sessions"
    d.mkdir(exist_ok=True)
    return d


def trace(brain: Brain, session: str, kind: str, value: str) -> None:
    """Append one line to the session trace. kind: write (brain file), repo (other repo root)."""
    if not session:
        return
    with open(_sessions_dir(brain) / (session + ".tsv"), "a", encoding="utf-8", newline="\n") as f:
        f.write("%d\t%s\t%s\n" % (time.time(), kind, value.replace("\t", " ").replace("\n", " ")))


def read_trace(brain: Brain, session: str) -> List[Tuple[int, str, str]]:
    rows: List[Tuple[int, str, str]] = []
    try:
        with open(_sessions_dir(brain) / (session + ".tsv"), encoding="utf-8") as f:
            for line in f:
                p = line.rstrip("\n").split("\t", 2)
                if len(p) == 3 and p[0].isdigit():
                    rows.append((int(p[0]), p[1], p[2]))
    except OSError:
        pass
    return rows


def live_sessions(brain: Brain, exclude: str = "") -> List[str]:
    out = []
    now = time.time()
    for p in _sessions_dir(brain).glob("*.tsv"):
        try:
            if p.stem != exclude and now - p.stat().st_mtime <= LIVE_WINDOW:
                out.append(p.stem)
        except OSError:
            continue        # the trace vanished between glob and stat (session ended)
    return out


def owned_files(brain: Brain, session: str) -> Set[str]:
    """Brain-relative files this session wrote through a file tool."""
    return {v for _, k, v in read_trace(brain, session) if k == "write"}


def claimed_by_others(brain: Brain, session: str) -> Set[str]:
    out: Set[str] = set()
    for s in live_sessions(brain, exclude=session):
        out |= owned_files(brain, s)
    return out


def claims_by_others(brain: Brain, session: str) -> Dict[str, int]:
    """Brain-relative file -> time of the latest traced write by any other live session."""
    out: Dict[str, int] = {}
    for s in live_sessions(brain, exclude=session):
        for ts, kind, val in read_trace(brain, s):
            if kind == "write" and ts > out.get(val, 0):
                out[val] = ts
    return out


def trace_sha(brain: Brain, session: str, rel: str) -> None:
    """Record the content a session just wrote to a brain file: trace kind "sha", value "<sha256> <rel>". When the
    file is confirmed absent, record that (kind "gone", value rel); when it cannot be read, an invalidation (kind
    "unsha", value rel). Both end any earlier content evidence for rel; only "gone" is evidence of a deletion."""
    sha = file_sha256(brain, rel)
    if len(sha) == 64:
        trace(brain, session, "sha", "%s %s" % (sha, rel))
    elif sha == "absent":
        trace(brain, session, "gone", rel)
    else:
        trace(brain, session, "unsha", rel)


_INVALIDATION_KINDS = ("unsha", "gone")              # end earlier content evidence for the path (or beneath it)
_EVIDENCE_KINDS = ("sha", "write") + _INVALIDATION_KINDS


Newest = Dict[str, Tuple[int, Dict[str, Tuple[str, str]]]]


def _newest_evidence(brain: Brain, session: str) -> Newest:
    """Folded brain-relative path -> (second of the newest evidence row about it, {session: (kind, sha)} of every
    live session (this one included) whose last row about it is in that second)."""
    newest: Newest = {}
    for s in set(live_sessions(brain)) | ({session} if session else set()):
        last: Dict[str, Tuple[int, str, str]] = {}
        for ts, kind, val in read_trace(brain, s):        # in file order: a later row wins
            if kind not in _EVIDENCE_KINDS:
                continue
            if kind == "sha":
                sha, _sp, rel = val.partition(" ")
                if len(sha) != 64 or not rel:
                    continue
            else:
                sha, rel = "", val
            last[fold(rel)] = (ts, kind, sha)
        for rel, (ts, kind, sha) in last.items():
            cur = newest.get(rel)
            if cur is None or ts > cur[0]:
                newest[rel] = (ts, {s: (kind, sha)})
            elif ts == cur[0]:
                cur[1][s] = (kind, sha)
    return newest


def attributed_shas(brain: Brain, session: str) -> Dict[str, str]:
    """Folded brain-relative file -> the content sha256 that attributes it to another live session. Evidence about a
    file is a "sha" row, an "unsha" or "gone" invalidation or a file-tool "write" row, from every live session (this
    one included). A sha attributes only when it is the newest evidence about the file: rows in a later second from any
    session, a newest row that is a write or an invalidation, this session's own row, or same-second rows from
    different sessions that disagree all mean no attribution."""
    newest = _newest_evidence(brain, session)
    gone = [(rel, ts) for rel, (ts, rows) in newest.items() if any(k in _INVALIDATION_KINDS for k, _ in rows.values())]
    out: Dict[str, str] = {}
    for rel, (ts, rows) in newest.items():
        vals = set(rows.values())
        if session not in rows and len(vals) == 1:
            kind, sha = next(iter(vals))
            # an invalidation of a directory above it, as new or newer, also ends the attribution (rm -r notes/x)
            if kind == "sha" and not any(t >= ts and (g == "." or rel.startswith(g.rstrip("/") + "/"))
                                         for g, t in gone):
                out[rel] = sha
    return out


def attributed_deletions(brain: Brain, session: str) -> Tuple[str, Newest]:
    """The evidence deletion_attributed reads: (this session, _newest_evidence)."""
    return session, _newest_evidence(brain, session)


def deletion_attributed(evidence: Tuple[str, Newest], rel: str) -> bool:
    """A missing rel is another live session's deletion: the newest evidence about rel itself or about a directory
    above it (an invalidation only: rm -r notes/x) is a "gone" row (a confirmed absence), every row in that second
    is one, and none is this session's. Anything else (no evidence, a sha or write row as new, an "unsha" row (an
    unreadable file, or a trace from before "gone" existed), this session's own row, a disagreement) is no
    attribution: the deletion stays the worker's."""
    session, newest = evidence
    frel = fold(rel).rstrip("/")
    keys = [frel]
    parts = frel.split("/")
    keys += ["/".join(parts[:i]) for i in range(len(parts) - 1, 0, -1)] + ["."]
    best: Optional[int] = None
    rows: Dict[str, Tuple[str, str]] = {}
    for i, k in enumerate(keys):
        cur = newest.get(k)
        if cur is None:
            continue
        ts, srows = cur
        if i > 0:                                         # a directory above: only its invalidations count
            srows = {s: v for s, v in srows.items() if v[0] in _INVALIDATION_KINDS}
            if not srows:
                continue
        if best is None or ts > best:
            best, rows = ts, dict(srows)
        elif ts == best:
            for s, v in srows.items():
                rows[s] = v if s not in rows or rows[s] == v else ("mixed", "")
    return (best is not None and bool(rows) and session not in rows
            and all(kind == "gone" for kind, _ in rows.values()))


def newest_evidence_by_others(brain: Brain, session: str, rel: str) -> Optional[int]:
    """The newest whole-second time of any evidence row ("sha", "unsha", "gone", "write", "brain-bash") another live
    session recorded about rel, or about a directory above it for an invalidation; None when there is none."""
    frel = fold(rel).rstrip("/")
    newest: Optional[int] = None
    for s in live_sessions(brain, exclude=session):
        for ts, kind, val in read_trace(brain, s):
            if kind not in _EVIDENCE_KINDS and kind != "brain-bash":
                continue
            r = val.partition(" ")[2] if kind == "sha" else val
            fr = fold(r).rstrip("/")
            if fr == frel or (kind in _INVALIDATION_KINDS and (fr in (".", "") or frel.startswith(fr + "/"))):
                newest = int(ts) if newest is None else max(newest, int(ts))
    return newest


# ---------------------------------------------------------------- worker writes

WORKER_WRITES = "worker-writes.tsv"          # legacy registry (read; rewritten only under the lock by a release)
WORKER_HOLDS = "worker-holds"                # one file per hold: <brain>/.local/worker-holds/<unique>.hold


WORKER_LOCK_WAIT = 5.0


def _hold_dir(brain: Brain) -> Path:
    return brain.local / WORKER_HOLDS


class Hold(NamedTuple):
    """One worker hold record: id (the record file's unique name, or "legacy:<line>"), time, session, and the
    brain-relative path it holds (None: an empty or unreadable record, which holds everything)."""
    id: str
    ts: int
    session: str
    path: Optional[str]


HOLD_TS_MAX_DIGITS = 20
HOLD_FIELD_MAX = 4096
HOLD_KEYS = ("ts", "session", "path")
TAKEOVER_KEYS = ("ts", "session", "path", "sha256", "released")


_TS_RE = re.compile(r"[0-9]{1,%d}" % HOLD_TS_MAX_DIGITS, re.ASCII)


def _canonical_rel(p: str) -> bool:
    """A canonical brain-relative POSIX path: no leading ./ or /, no .., no empty segment, no backslash, no colon (a
    drive such as C: or C:/, a stream name), not UNC, and equal to its own normalized form. "." alone is the whole
    brain (a worker command that wrote to the brain root)."""
    if p == ".":
        return True
    if not p or "\\" in p or ":" in p or p.startswith("/") or "\0" in p:
        return False
    parts = p.split("/")
    if any(x in ("", ".", "..") for x in parts):
        return False
    return posixpath.normpath(p) == p


def _record_fields(text: str, keys) -> Optional[Dict[str, str]]:
    """A complete, well-formed record: `lack-hold 1`, then exactly the given keys as key=value lines, then `end`
    (the writer renames a finished temporary file, so a reader never sees a partial one). None for anything else."""
    if len(text) > 4 * HOLD_FIELD_MAX or not text.endswith("end\n"):
        return None
    lines = text.split("\n")
    if lines[0] != "lack-hold 1" or lines[-2:] != ["end", ""]:
        return None
    out: Dict[str, str] = {}
    for ln in lines[1:-2]:
        k, eq, v = ln.partition("=")
        if not eq or k not in keys or k in out or len(v) > HOLD_FIELD_MAX or "\0" in v or "\t" in v:
            return None
        out[k] = v
    if set(out) != set(keys):
        return None
    if not (_TS_RE.fullmatch(out["ts"]) and _canonical_rel(out["path"])):
        return None
    return out


def _legacy_record(text: str) -> Optional[Dict[str, str]]:
    """A round-4 record: `<ts>\t<session>\t<path>\n`, complete and bounded."""
    if not text.endswith("\n") or text.count("\n") != 1:
        return None
    p = text[:-1].split("\t", 2)
    if len(p) != 3 or not _TS_RE.fullmatch(p[0]) or not _canonical_rel(p[2]):
        return None
    if len(p[1]) > HOLD_FIELD_MAX or len(p[2]) > HOLD_FIELD_MAX or "\0" in text:
        return None
    return {"ts": p[0], "session": p[1], "path": p[2]}


def _record_dir(d: Path, suffix: str, keys) -> List[Tuple[str, Optional[Dict[str, str]]]]:
    """Every record in d as (name, fields), fields None when the record cannot be trusted: unreadable, partial,
    malformed or unbounded. A leftover temporary file (a writer that died before its rename) and an unreadable
    directory are returned as such too; only a directory that does not exist means no records."""
    out: List[Tuple[str, Optional[Dict[str, str]]]] = []
    try:
        names = sorted(os.listdir(d))
    except FileNotFoundError:
        return out
    except OSError:
        return [("<unreadable directory %s>" % d.name, None)]
    for name in names:
        if name.startswith(".tmp-"):
            out.append((name, None))
            continue
        if not name.endswith(suffix):
            continue
        try:
            with open(d / name, "rb") as f:
                raw = f.read(4 * HOLD_FIELD_MAX + 1)
            text = raw.decode("utf-8")
        except (OSError, UnicodeDecodeError):
            out.append((name, None))
            continue
        rec = _record_fields(text, keys)
        if rec is None and suffix == ".hold":
            rec = _legacy_record(text)
        out.append((name, rec))
    return out


def _hold_files(brain: Brain) -> List[Tuple[Path, int, str, Optional[str]]]:
    """Every hold record as (file, time, session, path). A record that cannot be trusted (see _record_dir) is
    returned with path None: it may hold anything."""
    d = _hold_dir(brain)
    out: List[Tuple[Path, int, str, Optional[str]]] = []
    for name, rec in _record_dir(d, ".hold", HOLD_KEYS):
        if rec is None:
            out.append((d / name, 0, "?", None))
        else:
            out.append((d / name, int(rec["ts"]), rec["session"], rec["path"]))
    return out


def _write_record(d: Path, suffix: str, fields: Dict[str, str]) -> str:
    """Write a record under a temporary name, then rename it to a unique final name (a reader never sees a partial
    record; no writer touches another's record). Returns the final name."""
    body = "lack-hold 1\n" + "".join("%s=%s\n" % (k, str(v).replace("\n", " ").replace("\t", " ")[:HOLD_FIELD_MAX])
                                     for k, v in fields.items()) + "end\n"
    d.mkdir(parents=True, exist_ok=True)
    final = "%019d-%s%s" % (time.time_ns(), uuid.uuid4().hex, suffix)
    tmp = d / (".tmp-" + final)
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            f.write(body)
            f.flush()
            with contextlib.suppress(OSError):
                os.fsync(f.fileno())
        os.replace(tmp, d / final)
    except BaseException:
        with contextlib.suppress(OSError):
            os.remove(tmp)
        raise
    return final


def _legacy_holds(brain: Brain) -> List[Tuple[int, str, Optional[str]]]:
    """The legacy registry's lines as (time, session, path); path None for a line (or a whole file) that cannot be
    trusted. A missing file means no legacy holds."""
    out: List[Tuple[int, str, Optional[str]]] = []
    try:
        with open(brain.local / WORKER_WRITES, encoding="utf-8") as f:
            for line in f:
                rec = _legacy_record(line if line.endswith("\n") else line + "\0")
                out.append((int(rec["ts"]), rec["session"], rec["path"]) if rec else (0, "?", None))
    except FileNotFoundError:
        pass
    except (OSError, UnicodeDecodeError):
        out.append((0, "?", None))
    return out


def record_worker_write(brain: Brain, session: str, rel: str) -> None:
    """Remember that a worker session wrote a brain file (or, for a directory, anything beneath it), now. Such a
    path is never committed automatically (by any session's sync, the settle rule included) until a non-worker
    session takes it over by writing it with a file tool, or it is no longer dirty. Each call only creates its own
    record (written to a temporary name, then renamed to a unique one); no writer ever deletes or rewrites another
    record, so concurrent writers and releases cannot erase one another. Readers keep the latest time per path."""
    brain.ensure_local()
    rel = posixpath.normpath(rel.replace("\\", "/"))  # canonical form (a reader treats anything else as untrusted)
    _write_record(_hold_dir(brain), ".hold", {"ts": str(int(time.time())), "session": session or "?", "path": rel})


def worker_holds(brain: Brain) -> List[Hold]:
    """Every hold record, the legacy registry's lines included."""
    out = [Hold(f.name, ts, s, r) for f, ts, s, r in _hold_files(brain)]
    out += [Hold("legacy:%d\t%s\t%s" % (ts, s, r) if r is not None else "legacy:%s" % WORKER_WRITES, ts, s, r)
            for ts, s, r in _legacy_holds(brain)]
    return out


def unknown_holds(holds: List[Hold]) -> List[str]:
    """Ids of records that cannot be read: each holds every path while it exists."""
    return [h.id for h in holds if h.path is None]


def worker_writes(brain: Brain, holds: Optional[List[Hold]] = None) -> Dict[str, Tuple[str, int]]:
    """Brain-relative path -> (worker session, time of its latest recorded write), from every readable hold record
    and the legacy registry. A path may be a directory: it holds everything beneath it."""
    out: Dict[str, Tuple[str, int]] = {}
    for h in worker_holds(brain) if holds is None else holds:
        if h.path is not None and h.ts >= out.get(h.path, ("", -1))[1]:
            out[h.path] = (h.session, h.ts)
    return out


def release_worker_writes(brain: Brain, rels, ids: Optional[Set[str]] = None) -> bool:
    """Forget the hold records whose path is among rels (they were committed by hand or reverted: nothing is dirty
    at or beneath them). With ids only those records go (the ones the caller read before its status snapshot);
    without, the records read here under the lock. Either way records are deleted by the unique names read, so a
    record created meanwhile always survives; an untrusted record is never released here. Runs under the registry
    lock and does nothing without it (returns False)."""
    with brain.lock("worker-writes", stale_seconds=30, wait_seconds=WORKER_LOCK_WAIT) as got:
        if not got:
            return False
        if ids is None:
            ids = {h.id for h in worker_holds(brain)}
        _release_ids(brain, set(ids), set(rels))
    return True


def _release_ids(brain: Brain, ids: Set[str], rels: Set[str]) -> None:
    """Delete hold records (and legacy registry lines) whose id is in ids and whose path is in rels. Caller holds
    the lock."""
    for f, _ts, _s, r in _hold_files(brain):
        if r is not None and r in rels and f.name in ids:
            with contextlib.suppress(OSError):
                os.remove(f)
    legacy = _legacy_holds(brain)
    if any(r is None for _ts, _s, r in legacy):
        return                                   # an untrusted line: never rewrite the file around it

    def settled(ts: int, s: str, r: str) -> bool:
        return r in rels and "legacy:%d\t%s\t%s" % (ts, s, r) in ids
    if any(settled(*rec) for rec in legacy):
        keep = ["%d\t%s\t%s\n" % rec for rec in legacy if not settled(*rec)]
        path = brain.local / WORKER_WRITES
        with contextlib.suppress(OSError):
            if keep:
                atomic_write(path, "".join(keep))
            else:
                os.remove(path)


WORKER_TAKEOVERS = "worker-takeovers"        # one file per lead takeover: <brain>/.local/worker-takeovers/<unique>.takeover


class Takeover(NamedTuple):
    """A lead session took a worker-held file over: the hold ids it released and the file's content hash then. Sync
    commits the file only while its content still has that hash (a worker write after the takeover keeps it held).
    path None: a record that cannot be trusted, which holds everything."""
    id: str
    ts: int
    path: Optional[str]
    sha256: str


def file_sha256(brain: Brain, rel: str) -> str:
    """The content hash of a brain file now ("absent" when it does not exist, "unreadable" when it cannot be read)."""
    try:
        with open(brain.abs(rel), "rb") as f:
            return hashlib.sha256(f.read()).hexdigest()
    except FileNotFoundError:
        return "absent"
    except OSError:
        return "unreadable"


def takeovers(brain: Brain) -> List[Takeover]:
    out: List[Takeover] = []
    for name, rec in _record_dir(brain.local / WORKER_TAKEOVERS, ".takeover", TAKEOVER_KEYS):
        if rec is None or not re.fullmatch(r"[0-9a-f]{64}|absent|unreadable", rec["sha256"]):
            out.append(Takeover(name, 0, None, ""))
        else:
            out.append(Takeover(name, int(rec["ts"]), rec["path"], rec["sha256"]))
    return out


def takeover_changed(brain: Brain, t: Takeover) -> bool:
    """The file no longer has the digest recorded at its takeover. An unreadable file, or a record without a real
    digest, never matches: it counts as changed (held)."""
    if t.sha256 == "unreadable":
        return True
    now = file_sha256(brain, t.path)
    return now == "unreadable" or now != t.sha256


def latest_takeovers(tks: List[Takeover]) -> Dict[str, Takeover]:
    """path -> its latest takeover (by time, then name)."""
    out: Dict[str, Takeover] = {}
    for t in sorted((t for t in tks if t.path is not None), key=lambda t: (t.ts, t.id)):
        out[t.path] = t
    return out


def _beneath(rel: str, d: str) -> bool:
    """rel (folded) lies strictly beneath directory d ("." is the whole brain)."""
    rel, d = fold(rel), fold(d)
    return rel != d and (d == "." or rel.startswith(d + "/"))


def parse_status(raw: str) -> List[Tuple[str, List[str]]]:
    """Parse `git status --porcelain=v1 -z`. A rename/copy record carries a second path field. A malformed listing
    (a record shorter than "XY p", a rename or copy without its second path, output that does not end in NUL)
    raises ValueError: a listing that cannot be read whole is never taken as complete."""
    if raw and not raw.endswith("\0"):
        raise ValueError("status output does not end in NUL")
    parts = raw.split("\0")[:-1] if raw else []        # the field after the last NUL is the empty end
    out: List[Tuple[str, List[str]]] = []
    i = 0
    while i < len(parts):
        rec = parts[i]
        i += 1
        if len(rec) < 4 or rec[2] != " ":
            raise ValueError("malformed status record %r" % rec[:40])
        xy, path = rec[:2], rec[3:]
        paths = [path]
        if xy[0] in "RC" or xy[1] in "RC":
            if i >= len(parts) or not parts[i]:
                raise ValueError("rename or copy without its second path")
            paths.append(parts[i])
            i += 1
        out.append((xy, paths))
    return out


def git_status(brain: Brain, timeout: Optional[float] = 30,
               report: Optional[dict] = None) -> Optional[List[Tuple[str, List[str]]]]:
    """The one status reader sync and takeovers share: every changed, new or deleted path. None when the listing may
    be incomplete: a non-zero exit, a timeout, any diagnostic on stderr (permission denied, a broken ref) or output
    that does not parse, so no directory hold is released and nothing under a held directory is committed from it.
    report (optional): set report["timed_out"] to whether git was killed at the timeout (Brain.git's rc 124)."""
    rc, out, err = brain.git("status", "--porcelain=v1", "-z", "--untracked-files=all", timeout=timeout)
    if report is not None:
        report["timed_out"] = rc == GIT_TIMEOUT_RC
    if rc != 0 or any(line.strip() and not _EOL_WARNING.fullmatch(line.strip()) for line in err.splitlines()):
        return None
    try:
        return parse_status(out)
    except ValueError:
        return None


# The one diagnostic that says nothing about completeness: line-ending conversion notices (core.autocrlf, common
# on Windows), which git prints while it hashes files for status.
_EOL_WARNING = re.compile(r"warning: (?:in the working copy of '[^'\n]*', )?(?:CRLF|LF) will be replaced by (?:CRLF|LF)"
                          r"(?: in [^\n]*| the next time Git touches it)?\.?|The file will have its original line "
                          r"endings in your working directory\.?")


_NT = os.name == "nt"


def change_time(path: str) -> float:
    """When a file last changed, as the worker-hold scan compares it: max(mtime, ctime) on POSIX, where no ordinary
    tool can set the inode change time (cp -p, mv, rsync -a and tar x keep an old mtime but give ctime = now); the
    mtime on Windows, where st_ctime is the creation time. Raises OSError when the file is gone."""
    st = os.lstat(path)
    return st.st_mtime if _NT else max(st.st_mtime, st.st_ctime)


def fold(p: str) -> str:
    """A path as compared with others: case-folded on Windows, where Notes and notes are one directory."""
    return p.lower() if _NT else p


def take_over(brain: Brain, session: str, rel: str) -> bool:
    """A lead session wrote rel with a file tool: snapshot the hold ids for rel it can see and rel's content hash,
    record that (first, so the file is never unheld without a hash), then release exactly those hold records and
    the older takeover records of rel. A hold on a directory above rel is resolved first: every other dirty path
    beneath that directory now gets its own hold record (same worker session and time), then the directory record
    is released with rel's own, so only the file the lead wrote is taken over and its siblings stay held one by one
    (each can then be taken over, committed or reverted on its own). When git cannot list the dirty paths nothing
    changes. Without a real digest of rel (or confirmed absence) nothing changes either: the hold stays. Paths are
    compared case-folded on Windows. Does nothing while an untrusted record exists or without the lock. Returns
    True when a takeover was recorded."""
    with brain.lock("worker-writes", stale_seconds=30, wait_seconds=WORKER_LOCK_WAIT) as got:
        if not got:
            return False
        holds = worker_holds(brain)
        tks = takeovers(brain)
        if unknown_holds(holds) or any(t.path is None for t in tks):
            return False
        digest = file_sha256(brain, rel)
        if digest == "unreadable":                   # no real digest and no confirmed absence: the hold stays
            return False
        covering = [h for h in holds if h.path is not None and _beneath(rel, h.path)]
        if covering:
            entries = git_status(brain)
            if entries is None:                      # the listing may be incomplete: nothing changes
                return False
            dirty = sorted({p for _xy, ps in entries for p in ps})
            for h in covering:
                for p in dirty:
                    if fold(p) != fold(rel) and _beneath(p, h.path):
                        _write_record(_hold_dir(brain), ".hold", {"ts": str(h.ts), "session": h.session, "path": p})
        ids = [h.id for h in holds if h.path is not None and fold(h.path) == fold(rel)] + [h.id for h in covering]
        old = [t.id for t in tks if t.path is not None and fold(t.path) == fold(rel)]
        if not ids and not old:
            return False
        _write_record(brain.local / WORKER_TAKEOVERS, ".takeover",
                      {"ts": str(int(time.time())), "session": session or "?", "path": rel,
                       "sha256": digest, "released": ",".join(i for i in ids if not i.startswith("legacy:"))})
        _release_ids(brain, set(ids), {h.path for h in holds if h.id in set(ids)})
        for name in old:
            with contextlib.suppress(OSError):
                os.remove(brain.local / WORKER_TAKEOVERS / name)
    return True


def release_takeovers(brain: Brain, names: Set[str]) -> bool:
    """Delete the given takeover records (their file was committed with the recorded content, or is clean)."""
    with brain.lock("worker-writes", stale_seconds=30, wait_seconds=WORKER_LOCK_WAIT) as got:
        if not got:
            return False
        for name in names:
            if name.endswith(".takeover") and "/" not in name and "\\" not in name:
                with contextlib.suppress(OSError):
                    os.remove(brain.local / WORKER_TAKEOVERS / name)
    return True


def end_session(brain: Brain, session: str) -> None:
    if session:
        with contextlib.suppress(OSError):
            os.remove(_sessions_dir(brain) / (session + ".tsv"))
