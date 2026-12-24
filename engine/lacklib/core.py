"""lacklib.core: the shared contract every engine module builds on.

Holds the brain layout, the frontmatter parser, the note model, machine config,
locks, the git helper, the harness-neutral hook event, a small per-session trace and
the text scanners. Other modules import from here and never re-derive these.

Stdlib only, Python 3.8+, must run on Linux and on Windows under Git Bash.
"""
from __future__ import annotations

import contextlib
import json
import os
import re
import time
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, Iterator, List, Optional, Set, Tuple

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
PROMPT_MAX = 2000           # characters of a user prompt the engine keeps for recall; the rest is never read

# ---------------------------------------------------------------- scanners

# Lines that must never be committed. Shared by `check` and `sync`. Matched one line at a time; every
# repetition is anchored or bounded so a long line stays fast.

# Fixed-prefix tokens and the older shapes.
_SECRET_PREFIXED = (
    r"sk-ant-[A-Za-z0-9_-]{16}|sk-proj-[A-Za-z0-9_-]{20}|sk_(live|test)_[A-Za-z0-9_-]{20}"
    r"|polar_oat_[A-Za-z0-9_-]{20}|gh[pousr]_[A-Za-z0-9]{30}|github_pat_[A-Za-z0-9_]{20}"
    r"|A[KS]IA[0-9A-Z]{16}|AIza[0-9A-Za-z_-]{35}|K00[0-9][A-Za-z0-9+/=]{24}"
    r"|-----BEGIN [A-Z ]*PRIVATE KEY|xox[abprs]-[0-9A-Za-z-]{10}|xapp-[0-9A-Za-z-]{10}"
    r"|npm_[A-Za-z0-9]{36}|rk_(live|test)_[A-Za-z0-9]{20}|sk-[A-Za-z0-9]{40,}"
    # Keys whose body holds dashes (sk-or-v1-...): a digit is required so kebab-case prose stays text.
    r"|(?<![A-Za-z0-9_-])sk-(?=[A-Za-z0-9_-]*[0-9])[A-Za-z0-9_-]{32,}"
    r"|(?<![A-Za-z0-9_])(hf_[A-Za-z0-9]{34}|gsk_[A-Za-z0-9]{40}|glpat-[A-Za-z0-9_-]{20})"
    r"|(?<![A-Za-z0-9_.-])SG\.[A-Za-z0-9_-]{22}\.[A-Za-z0-9_-]{43}|ya29\.[A-Za-z0-9_-]{30}"
    # Discord bot token (base64 of a numeric id, so it opens with M, N or O) and Telegram bot token.
    r"|(?<![A-Za-z0-9_.-])[MNO][A-Za-z0-9_-]{23,27}\.[A-Za-z0-9_-]{6}\.[A-Za-z0-9_-]{27}"
    r"|(?<![0-9])[0-9]{8,10}:AA[A-Za-z0-9_-]{33}"
    r"|[Bb]earer[ \t]+(?=[A-Za-z0-9._~+/=-]*[0-9])[A-Za-z0-9._~+/=-]{20}"
    r"|eyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}"
    r"|https://discord(app)?\.com/api/webhooks/[0-9]{17,}/[A-Za-z0-9_-]{40}"
    r"|(postgres(ql)?|mongodb(\+srv)?|rediss?|mysql|mariadb|amqps?)://[^/\s:@]*:[^/\s@]{10,}@"
)
# A pasted env line: an upper-case name ending in KEY, TOKEN, SECRET or PASSWORD, `=`, then a value of
# 16+ characters that opens with a letter or digit and holds both. Public names (publishable and site
# keys), placeholders (`<value>`, `$VAR`, `$(command)`) and paths stay text.
_SECRET_ENV_LINE = (
    r"(?<![A-Za-z0-9_])(?![A-Z0-9_]*(?:PUBLIC|PUBLISHABLE|SITE_KEY))[A-Z][A-Z0-9_]*"
    r"(?:KEY|TOKEN|SECRET|PASSWORD|PASSWD)[ \t]*=[ \t]*[\"']?"
    r"(?=[^\s\"'`]*[0-9])(?=[^\s\"'`]*[A-Za-z])[A-Za-z0-9][^\s\"'`]{15}"
)

# More provider tokens. Minimum body lengths keep prose and identifiers out.
_SECRET_PROVIDERS = (
    r"(?<![A-Za-z0-9_-])(?:whsec_[A-Za-z0-9+/]{24}|GOCSPX-[A-Za-z0-9_-]{24}|sb_secret_[A-Za-z0-9_-]{20}"
    r"|sbp_[a-f0-9]{40}|xai-[A-Za-z0-9]{40}|r8_[A-Za-z0-9]{30}|nvapi-[A-Za-z0-9_-]{40}"
    r"|dckr_pat_[A-Za-z0-9_-]{20}|dop_v1_[a-f0-9]{64}|shpat_[a-fA-F0-9]{32}|pypi-AgEI[A-Za-z0-9_-]{50}"
    r"|AGE-SECRET-KEY-1[0-9A-Z]{50}|SK[0-9a-f]{32}(?![A-Za-z0-9_])|lin_api_[A-Za-z0-9]{32}"
    r"|ntn_[0-9]{9}[A-Za-z0-9]{30}|sntrys_[A-Za-z0-9+/=_-]{40}"
    # Old Notion secrets: exactly 43 characters with a digit and a capital.
    r"|secret_(?=[A-Za-z]{0,42}[0-9])(?=[a-z0-9]{0,42}[A-Z])[A-Za-z0-9]{43}(?![A-Za-z0-9_]))"
    r"|hooks\.slack\.com/services/T[A-Z0-9]{6,20}/B[A-Z0-9]{6,20}/[A-Za-z0-9]{20}"
)

# Password in a URL of any scheme, unless it is a placeholder or a variable.
_SECRET_URL = (
    r"://[^/\s:@\"'`]{0,128}:"
    r"(?![$<{\[%*]|(?i:[a-z_-]{0,32}(?:password|passwd|secret|token)[a-z_-]{0,32}|pass|x+|\.+"
    r"|changeme|your[a-z0-9_-]{0,32})@)"
    r"[^/\s@\"'`<>]{8,256}@[A-Za-z0-9\[]"
    # Secrets in a query string, and Azure storage keys.
    r"|[?&](?i:access_token|refresh_token|client_secret|token|sig|signature|x-amz-signature|api[_-]?key"
    r"|secret|password)=(?!(?i:your|example|x{4}))(?=[A-Za-z._~%+/=-]{0,256}[0-9])"
    r"(?=[0-9._~%+/=-]{0,256}[A-Za-z])[A-Za-z0-9][A-Za-z0-9._~%+/=-]{15}"
    r"|AccountKey=[A-Za-z0-9+/]{40}"
)

_SECRET_HEADERS = (
    r"(?i:authorization)[\"']?[ \t]{0,8}[:=][ \t]{0,8}[\"']?(?:"
    r"(?i:basic)[ \t]{1,8}(?![A-Za-z]{0,32}(?i:base64))"
    r"(?=[A-Za-z0-9+/]{0,256}?(?:[0-9+/=]|[a-z][A-Z]))[A-Za-z0-9+/]{12}"
    r"|(?i:token)[ \t]{1,8}(?=[A-Za-z_.-]{0,256}[0-9])[A-Za-z0-9_.-]{20})"
)

# A password given on a command line. The value needs 8+ characters with a digit or a symbol, so the word
# after a flag in a sentence stays text; placeholders, variables and paths are skipped.
_ARG_SECRET = (
    r"(?![$<{\[%*~/.-]|(?i:[a-z_-]{0,32}(?:password|passwd|secret|token)[a-z_-]{0,32}|x+|changeme"
    r"|your[\w-]{0,32})(?![^\s\"'`;|&)\\]))"
    r"(?=[^\s\"'`]{0,128}?[0-9!@#%^&*+=])[^\s\"'`]{8}"
)
_SAME_COMMAND = r"[^\n|;&]{0,200}?[ \t]"
_SECRET_COMMANDS = (
    r"(?:\bcurl\b[^\n]{0,200}?[ \t](?:-[A-Za-z]{0,6}u|--user)[ \t=]{0,4}[\"']?[^\s:\"'`$<{]{1,64}:"
    r"|\bsshpass[ \t]{1,8}-p[ \t]{0,4}[\"']?"
    r"|\b(?:mysql|mysqldump|mysqladmin|mariadb|mariadb-dump)\b" + _SAME_COMMAND + r"-p[\"']?"
    r"|\bdocker[ \t]{1,8}login\b" + _SAME_COMMAND + r"-p[ \t]{0,4}[\"']?"
    r"|\bredis-cli\b" + _SAME_COMMAND + r"(?:-a|--pass)[ \t]{1,8}[\"']?"
    r"|(?<![A-Za-z0-9-])--password(?:=|[ \t]{1,8})[\"']?)"
    + _ARG_SECRET
)

# An assignment in any case, with `=` or `:`: a name ending in key, token, secret, password (or the
# Turkish words for it) and a value of 16+ characters holding a letter and a digit. Kept narrow because
# notes are prose: public and lookup-key names, placeholders, paths, URLs, variables, env var names,
# dotted code references, file names and lower-case slugs stay text. Shorter passwords are out of scope.
_VALUE_END = r"(?![^\s\"'`,;)}\]<])"
_SECRET_ASSIGNMENT = (
    r"(?<![A-Za-z0-9_-])"
    r"(?![A-Za-z0-9_-]{0,64}?(?i:public|publishable|site_?key|cache|idempotency|primary|foreign|partition|sort))"
    r"[A-Za-z0-9_\-\u015e\u015f]{0,64}?(?i:key|token|secret|password|passwd|sifre|\u015fifre|parola)"
    r"[\"']?[ \t]{0,8}[:=][ \t]{0,8}[\"']?"
    r"(?!(?i:your|example|changeme|replace|dummy|x{4}))"
    r"(?![A-Z0-9_]{1,128}" + _VALUE_END + r")"                               # an env var NAME
    r"(?![a-z0-9_.-]{0,128}/)"                                              # a relative path
    r"(?![^\s\"'`,;]{0,128}\.[A-Za-z][A-Za-z0-9]{0,4}" + _VALUE_END + r")"    # a file name
    r"(?![A-Za-z_]{1,64}\.[A-Za-z_])"                                       # process.env.NAME
    r"(?![a-z]{1,32}[0-9]{0,4}(?:[_.-](?:[a-z]{1,32}[0-9]{0,4}|[0-9]{1,8})){1,12}" + _VALUE_END + r")"
    r"(?=[^\s\"'`0-9]{0,128}[0-9])(?=[^\s\"'`A-Za-z]{0,128}[A-Za-z])"
    r"[A-Za-z0-9][A-Za-z0-9_+/=!@#$%^&*.~-]{15,256}" + _VALUE_END
)

# 0x and 64 hex digits is also a transaction or keccak hash: only a line that calls it a key counts.
_EVM_HEX = r"0x[0-9a-fA-F]{64}(?![0-9a-fA-F])"
_SECRET_EVM = (
    r"(?i:priv(?:ate)?[ _-]?key|secret).{0,40}?" + _EVM_HEX
    + r"|" + _EVM_HEX + r".{0,40}?(?i:priv(?:ate)?[ _-]?key)"
)

SECRET_RE = re.compile("|".join((
    _SECRET_PREFIXED, _SECRET_ENV_LINE, _SECRET_PROVIDERS, _SECRET_URL, _SECRET_HEADERS,
    _SECRET_COMMANDS, _SECRET_ASSIGNMENT, _SECRET_EVM,
)))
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

AGENT_TOOLS = ("Agent", "Task")          # the subagent launcher: current and older name
DEFAULT_AGENT = "general-purpose"        # the type a launch without `subagent_type` starts as

# A harness also submits turns nobody typed (finished tasks, other sessions, webhooks, command output).
_REMINDERS_RE = re.compile(r"(?:\s*<system-reminder>.*?</system-reminder>)*\s*", re.S)
_MACHINE_OPENINGS = (
    "<system-reminder", "[SYSTEM NOTIFICATION", "<task-notification", "<wake reason=", "<webhook-payload",
    "<child-session-event", "<agent-message", "<cross-session-message", "Another Claude session sent a message:",
    "<local-command-", "<command-name>", "<command-message>", "<bash-input>", "<bash-stdout>", "<bash-stderr>",
)


def human_prompt(text: str) -> str:
    """What a person typed in this turn, or "". Judged by how the turn opens, after any leading system-reminder
    blocks, so a message that only quotes such a tag still counts."""
    rest = text[_REMINDERS_RE.match(text).end():]
    return "" if rest.startswith(_MACHINE_OPENINGS) else rest.rstrip()


@dataclass
class Event:
    """Harness-neutral hook input. Claude Code and Antigravity adapters both produce this."""
    name: str                       # session-start, post-tool, stop, pre-compact, prompt, pre-tool, subagent-start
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
    prompt: str = ""                # prompt: what the user just typed ("" for a turn the harness wrote)
    agent_id: str = ""              # set when the hook fired inside a subagent; its context is not the parent's
    agent_type: str = ""            # pre-tool (Agent): the type being launched; subagent-start: the type that started
    task: str = ""                  # pre-tool (Agent): the task text handed to the subagent; never stored

    @staticmethod
    def from_claude(data: dict) -> "Event":
        names = {"SessionStart": "session-start", "PostToolUse": "post-tool", "Stop": "stop",
                 "PreCompact": "pre-compact", "SessionEnd": "session-end", "UserPromptSubmit": "prompt",
                 "PreToolUse": "pre-tool", "SubagentStart": "subagent-start"}
        ti = data.get("tool_input") if isinstance(data.get("tool_input"), dict) else {}
        name = names.get(str(data.get("hook_event_name", "")), str(data.get("hook_event_name", "")))
        agent_type = task = ""
        if name == "pre-tool" and data.get("tool_name") in AGENT_TOOLS:
            agent_type = str(ti.get("subagent_type") or DEFAULT_AGENT)
            task = str(ti.get("prompt") or ti.get("description") or "")
        elif name == "subagent-start":
            agent_type = str(data.get("agent_type") or "")
        return Event(
            name=name,
            agent_type=agent_type,
            task=task,
            session=re.sub(r"[^A-Za-z0-9_-]", "", str(data.get("session_id", ""))),
            cwd=str(data.get("cwd", "")),
            source=str(data.get("source", "")),
            tool=str(data.get("tool_name", "")),
            file_path=str(ti.get("file_path") or ti.get("notebook_path") or ""),
            command=str(ti.get("command", "")),
            skill=str(ti.get("skill", "")),
            stop_active=bool(data.get("stop_hook_active", False)),
            prompt=human_prompt(str(data.get("prompt") or ""))[:PROMPT_MAX],
            agent_id=re.sub(r"[^A-Za-z0-9_-]", "", str(data.get("agent_id") or "")),
        )

    @staticmethod
    def from_normalized(data: dict) -> "Event":
        keys = ("name", "session", "cwd", "source", "tool", "file_path", "command", "skill", "agent", "prompt", "agent_id")
        ev = Event(**{k: str(data.get(k, "")) for k in keys if k in data})
        ev.prompt = human_prompt(ev.prompt)[:PROMPT_MAX]
        ev.agent_id = re.sub(r"[^A-Za-z0-9_-]", "", ev.agent_id)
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

TRACE_TTL = 12 * 3600       # a trace older than this belongs to a finished session and is removed


def _sessions_dir(brain: Brain) -> Path:
    d = brain.ensure_local() / "sessions"
    d.mkdir(exist_ok=True)
    return d


def trace(brain: Brain, session: str, kind: str, value: str) -> None:
    """Append one line to the session trace (what this session was already told, which brain files it wrote)."""
    if not session:
        return
    with open(_sessions_dir(brain) / (session + ".tsv"), "a", encoding="utf-8", newline="\n") as f:
        f.write("%d\t%s\t%s\n" % (time.time(), kind, value.replace("\t", " ").replace("\n", " ")))


def read_trace(brain: Brain, session: str) -> List[Tuple[int, str, str]]:
    rows: List[Tuple[int, str, str]] = []
    if not session:
        return rows
    try:
        with open(_sessions_dir(brain) / (session + ".tsv"), encoding="utf-8") as f:
            for line in f:
                p = line.rstrip("\n").split("\t", 2)
                if len(p) == 3 and p[0].isdigit():
                    rows.append((int(p[0]), p[1], p[2]))
    except OSError:
        pass
    return rows


def prune_traces(brain: Brain) -> None:
    d = brain.local / "sessions"
    if not d.is_dir():
        return
    now = time.time()
    for p in d.glob("*.tsv"):
        with contextlib.suppress(OSError):
            if now - p.stat().st_mtime > TRACE_TTL:
                os.remove(p)


# ---------------------------------------------------------------- git status

def parse_status(raw: str) -> List[Tuple[str, List[str]]]:
    """Parse `git status --porcelain=v1 -z`. A rename/copy record carries a second path field. A malformed listing
    raises ValueError."""
    if raw and not raw.endswith("\0"):
        raise ValueError("status output does not end in NUL")
    parts = raw.split("\0")[:-1] if raw else []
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


def git_status(brain: Brain, timeout: Optional[float] = 30) -> Optional[List[Tuple[str, List[str]]]]:
    """Every changed, new or deleted path, or None when git failed or the listing does not parse."""
    rc, out, _ = brain.git("status", "--porcelain=v1", "-z", "--untracked-files=all", timeout=timeout)
    if rc != 0:
        return None
    try:
        return parse_status(out)
    except ValueError:
        return None
