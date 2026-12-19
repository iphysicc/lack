#!/usr/bin/env python3
"""PreToolUse guard for Bash.

Two kinds of rule:
- ask: irreversible work that the owner approves case by case (npm publish,
  destructive SQL/Mongo, recursive rm in project roots, B2 delete/hide,
  Docker volume removal, git reset --hard / push --force / clean -f,
  pm2 delete all, find -delete in project roots, lack approve). Answers
  permissionDecision "ask", which prompts the user even under bypassPermissions.
  In Claude Code auto mode (hook input permission_mode "auto") only the gate
  asks remain (lack approve, lack update --apply, brain merge or remote
  checkout, npm publish); the rest is left to auto mode's own classifier.
- block, shared-server mode only: pkill, killall, jest or vitest without a
  worker limit, heavy jobs on low RAM. On when ~/lack/.local/guard-shared-server
  exists (or LACK_GUARD_SHARED_SERVER=1); meant for a server where several
  sessions and live services share one machine.
  Exit 2 blocks the command and shows stderr to the agent.

Brain git protections (the merge/remote approval gates, broad staging with `git add -A/-u/.` or
`git commit -a`, and a worker session's commit or push) act on the effective repository: -C (cumulative),
--git-dir/--work-tree, GIT_DIR/GIT_WORK_TREE (inline, via env, or exported earlier in the line), cd/pushd/popd,
env -C/--chdir, sudo -D, --bare (git's precedence: GIT_DIR and --git-dir win), linked worktrees and symlinks of the
brain. A target the guard cannot know (a variable in the path) counts as the brain.

The guard is a fail-closed mistake catcher, not a bash emulator. Four principles:
P1 never skip a command: every simple command in the text (top level, `bash -c`/eval strings, literal stdin
  scripts, function bodies, case arms, loop bodies, code after exit/return/break, alias and trap bodies) is judged
  at least once; reachability may only add states, and code no path reaches is judged from an unknown directory.
P2 model a small subset exactly, everything else is unknown: simple commands, cd with a literal path (or none, or
  -), ; && || |, ( ), { }, if/while/until/for/case (loops to a fixpoint), assignments and export/unset (a fact that
  permits something counts only when it holds on every path; an export that holds on some paths only makes the
  exported value unknown), `set -a`. pushd/popd, case fallthrough (;& ;;&), source/., eval, traps that may fire
  before the end, aliases, set/shopt options beyond the harmless ones, control flow through a wrapper (`builtin
  exit`), read/mapfile/printf -v/${X:=v}, CDPATH and functions that recurse or move the directory make the
  directory (and GIT_DIR/GIT_WORK_TREE where noted) unknown. An unknown directory counts as the brain.
  Exception: source/. keeps environment limits (VITEST_MAX_WORKERS: inherited or set, export status and value) as
  they were, and `set -a`/`set +a` do not touch them. Sourcing .env, nvm or a venv activate script is routine, and a
  cooperative agent does not source a file to undo a test limit; the directory and git's repository variables
  still become unknown.
P3 text the parser cannot follow is checked flat: lexed with its quoting kept (never split on whitespace), split at
  every operator, every command judged from an unknown directory with no facts from the line; `bash -c` strings,
  eval, substitutions, heredoc bodies and pipes into shells are still followed.
P4 bounded work: past 500 simple commands, 20,000 interpreter steps or 0.25 s the whole line is checked flat
  (linear); one `git config` alias lookup per repository per check; numeric environment values are validated.
Each `&&`/`||` element may run, be skipped or fail; a cd may fail; if/case branches are joined; pipeline elements,
( ), `&` and substitutions run on copies and never leak; more than 8 possible directories make the directory
unknown. Every command is judged in every directory it may run in. A shell reading its script from stdin (no -c and
no script operand, or -s; also through env/sudo/nice/timeout/exec and env -C) gets that script checked where it
runs; only descriptor 0 is stdin. xargs, find -exec/-execdir/-ok/-okdir, GNU parallel and watch run commands of
their own: each child is judged as a command (parallel and watch hand theirs to a shell), with an unknown operand
when the input supplies the first one, from an unknown directory for -execdir/-okdir/--workdir, and with the stdin
the child really gets (xargs and parallel reading their input from stdin give the child /dev/null, so `ls | xargs sh
-c '...'` reads no script; `xargs -a FILE`, `parallel --pipe`, find and watch pass stdin on). Stdin text counts when it is literal: a here-string, a heredoc,
cat of either, echo of literals without backslashes, printf of a format using only %s/%% and simple escapes, or
what a function, compound command or `bash -c` was itself given. A worker's shell fed anything else is blocked, a
lead's is NOT inspected (limit). A heredoc whose delimiter has a backslash (beyond the plain `<<\\EOF`) or `$`, an
unclosed quote, a missing terminator, or a terminator joined to the line before it by a backslash is refused.

Aliases: one defined on the command line or in the environment (-c alias.*/include.*, --config-env,
GIT_CONFIG_COUNT/KEY_n, GIT_CONFIG_PARAMETERS) is refused outright. Only git 2.43's builtins shadow an alias; any
other subcommand is looked up in git's config files (`git config --get alias.NAME` where git would run): a `!`
alias is refused in the brain and in worker sessions, one the guard cannot resolve (unknown directory, an option
first such as -C, a loop, too long a chain, a lookup that fails, warns on stderr or times out) everywhere. The lookup
runs in git's directory (-C) with --git-dir/--work-tree (else GIT_DIR/GIT_WORK_TREE) and the environment's
HOME/XDG_CONFIG_HOME/GIT_CONFIG_* choices, with git's path pinned once and stdin closed. Staging scope follows git's parse-options (short clusters,
unambiguous long prefixes, --no- negations; unknown or ambiguous options count as broad): -A/-u/--renormalize
without pathspecs, --pathspec-from-file, and any pathspec with a variable, `*`, `?`, a brace, `:` magic other than
`:(literal)`/`:(literal,top)`, or the whole tree is broad; a bracket class alone is narrow (`app/[id]/page.tsx`);
redirections are never pathspecs. A worker is LACK_WORKER=1 or a marker <brain>/.local/workers/<session_id>,
where session_id is the canonical id the harness adapter passes (the engine hooks' session id).

Fail closed: any error inside the guard (bad JSON, parse error) blocks the
command. The settings.json command (written by `lack setup`) wraps this script
so that a crash before main() (syntax or import error, timeout) also exits 2.
If every Bash call is blocked, fix this file with the Edit tool, not Bash.

Lives in the brain repo (~/lack/engine/guard) so it reaches every machine;
the hook entry is in each machine's local ~/.claude/settings.json, never in
managed settings. Without the brain repo or a working Python 3 that command
blocks every Bash call except a plain `git clone` of the brain's own repo.
"""
import json
import os
import posixpath
import re
import shlex
import shutil
import subprocess
import sys
import time

MIN_FREE_GB = 4.0

# Tokens that run the next word as the real command, and their options that take a value.
WRAPPERS = {
    "sudo": {"-u", "-g", "-C", "-h", "-p", "-t", "-r", "-U", "-D", "--chdir"},
    "env": {"-u", "-C", "--unset", "--chdir"},
    "nice": {"-n", "--adjustment"},
    "nohup": set(),
    "time": {"-f", "-o", "--format", "--output"},
    "timeout": {"-k", "-s", "--kill-after", "--signal"},
    "exec": {"-a"},
    "command": set(),
    "builtin": set(),
    "xvfb-run": {"-n", "-f", "-e", "-s", "-w", "-p"},
    "setsid": set(),
    "stdbuf": {"-i", "-o", "-e"},
    "ionice": {"-c", "-n", "-p", "-P", "-u", "--class", "--classdata"},
    "chrt": {"-T", "-P", "-D", "--sched-runtime", "--sched-period", "--sched-deadline"},
    "taskset": set(),
}
# Wrappers whose first plain argument (CPU mask/list, priority) comes before the command; with these
# flags they act on a pid instead and run nothing.
WRAPPER_POSITIONALS = {"taskset": {"-p", "--pid"}, "chrt": {"-p", "--pid", "-m", "--max"}}
FLOCK_VALUE_OPTS = {"-w", "--wait", "--timeout", "-E", "--conflict-exit-code"}
RUNNERS = {"npx", "bunx", "pnpx"}
RUNNER_VALUE_OPTS = {"-p", "--package", "--cwd", "-C", "--dir", "--prefix", "--filter", "-F"}
# Package-manager options that take a value (pnpm --filter X, -C dir; npm --workspace X).
PM_VALUE_OPTS = {"--filter", "-F", "-C", "--dir", "--prefix", "--workspace", "--cwd"}
PM_REGISTRY_SUBCMDS = {"publish", "unpublish", "deprecate"}
PM_REGISTRY_VALUE_OPTS = PM_VALUE_OPTS | {
    "--registry", "--tag", "--access", "--otp", "--userconfig", "--globalconfig",
    "--cache", "--loglevel", "--config", "--env-file", "--scope", "--location",
    "--cafile", "--proxy", "--https-proxy", "--noproxy", "--reporter",
    "--store-dir", "--modules-dir", "--cache-dir", "--virtual-store-dir",
    "--workspace-concurrency", "--filter-prod", "--test-pattern", "--publish-branch",
    "--modules-folder", "--cache-folder", "--global-folder", "--link-folder",
    "--preferred-cache-folder", "--use-yarnrc", "--output-file", "--mutex",
    "--network-timeout", "--network-concurrency",
    "--include", "--exclude", "--since", "--from", "--jobs",
    "--define", "--loader", "--preload", "--tsconfig-override", "--conditions",
    "--script-shell", "--shell", "--before", "--cpu", "--os", "--libc",
    "--maxsockets", "--fetch-retries", "--fetch-timeout", "--provenance-file",
}
PM_SHORT_VALUE_OPTS = {"npm": {"-w"}, "bun": {"-c", "-r", "-d"}, "yarn": {"-j"}}
REGISTRY_ASK = "npm registry: a published version can't be taken back"
# Binaries pnpm/yarn run directly when no script has that name.
PNPM_BINS = {"vitest", "jest", "playwright", "turbo"}
# Package-manager scripts that commonly spawn Vitest workers on this server.
PM_TEST_SCRIPTS = {"test", "check"}
# Shell control keywords that can introduce a command at the start of a segment.
SHELL_LEAD_KEYWORDS = {
    "if", "then", "elif", "else", "fi", "do", "done", "while", "until", "esac", "{", "}", "!",
}

# One quote-aware pass finds what the shell runs besides the plain words: command substitutions ($(...), `...`,
# <(...), >(...), $((...))), heredoc bodies (delimiters matched exactly, like the shell) and comments. Each
# substitution becomes a placeholder word ($__LACKSUBn__) and each heredoc operator a `<< __LACKDOCn__` redirection,
# so their commands can be checked where they run: with the directory and environment of the command they belong to.
SUB_MARK = "$__LACKSUB%d__"
SUB_MARK_RE = re.compile(r"\$__LACKSUB(\d+)__")
DOC_MARK_RE = re.compile(r"^__LACKDOC(\d+)__$")
SHELL_META = set(" \t\n;&|()<>")
SCAN_MAX_NESTING = 40          # deeper substitutions are not followed (the text is then checked too deep: blocked)


def _scan(s, mode="top"):
    """Scan shell text. Returns (text, subs, docs): text with each substitution replaced by a placeholder, each
    heredoc operator by a marker and comments dropped; subs the substitutions as (command text, mode) where mode
    "arith" marks an arithmetic expression (only the substitutions inside it run); docs the heredocs as dicts
    (body, expand: the body is expanded because the delimiter is unquoted). mode "body" scans an expanded heredoc
    body (quotes are plain text there, only substitutions count), "arith" an arithmetic expression (never a heredoc
    or a comment). Linear: every character is read once per call, nesting is followed with a bounded recursion."""
    n = len(s)
    out, subs, docs = [], [], []

    def put(o, t):
        if o is not None:
            o.append(t)

    def read_delim(i):
        """The heredoc delimiter word at s[i:]: (word with quotes removed, quoted, end index, doubt). doubt names
        what the guard cannot read with certainty (a backslash-newline, `$`, a backquote, an open quote, an empty
        word): such a heredoc is refused rather than guessed, so a misread end can never swallow later commands."""
        w, quoted, doubt, start = [], False, None, i
        while i < n and s[i] not in SHELL_META:
            c = s[i]
            if c == "\\" and i + 1 < n:
                if not (i == start and re.match(r"\\[A-Za-z0-9_]+(?=[\s;&|()<>]|$)", s[i:])):
                    doubt = doubt or "a backslash in its delimiter (quote it: <<'EOF')"
                w.append(s[i + 1])                # <<\EOF alone is the plain quoted form
                quoted, i = True, i + 2
            elif c in "'\"":
                j = s.find(c, i + 1)
                if j < 0:
                    doubt, j = "an unclosed quote in its delimiter", n
                w.append(s[i + 1:j])
                quoted, i = True, j + 1
            elif c in "$`":
                doubt = "`$` or a backquote in its delimiter"
                w.append(c)
                i += 1
            else:
                w.append(c)
                i += 1
        word = "".join(w)
        if i > start and not word and doubt is None:
            doubt = "an empty delimiter"
        if "\n" in word:
            doubt = doubt or "a line break in its delimiter"
        return word, quoted, min(i, n), doubt

    def read_bodies(i, pending, record):
        """Consume the bodies of the pending heredocs starting at s[i] (just after a newline). A body whose
        terminator never comes is marked: the guard refuses it (the shell would run whatever follows as text). In
        an unquoted heredoc a line ending in a backslash joins the next one before the terminator is looked for,
        as bash does; a joined piece that alone equals the delimiter is ambiguous and is marked too."""
        for delim, strip, k in pending:
            lines, ended, doubt = [], False, None
            expand = record and docs[k]["expand"]
            while i < n:
                j = s.find("\n", i)
                end = n if j < 0 else j
                line = s[i:end]
                i = n if j < 0 else j + 1
                while expand and (len(line) - len(line.rstrip("\\"))) % 2 and i < n:
                    j = s.find("\n", i)
                    end = n if j < 0 else j
                    piece = s[i:end]
                    i = n if j < 0 else j + 1
                    if (piece.lstrip("\t") if strip else piece) == delim:
                        doubt = "a terminator joined to the line before it by a backslash"
                    line = line[:-1] + piece
                if (line.lstrip("\t") if strip else line) == delim:
                    ended = True
                    break
                lines.append(line)
            if record:
                docs[k]["body"] = "\n".join(lines)
                if doubt:
                    docs[k]["doubt"] = docs[k]["doubt"] or doubt
                if not ended:
                    docs[k]["doubt"] = docs[k]["doubt"] or "no terminator line before the end of the command"
        del pending[:]
        return i

    def unfinished(pending):
        for _delim, _strip, k in pending:
            if k < len(docs):
                docs[k]["doubt"] = docs[k]["doubt"] or "no terminator line before the end of the command"

    def arith(i, o, level):
        """s[i:] is the inside of $(( or ((: record it as an arithmetic substitution, return the index past `))`."""
        end, closed = scan(i, "arith", None, level + 1)
        text = s[i:end - 1] if closed else s[i:end]
        if closed and end < n and s[end] == ")":
            end += 1
        if o is not None:
            subs.append((text, "arith"))
            o.append(SUB_MARK % (len(subs) - 1))
        return end

    def substitution(i, o, level):
        """s[i] starts a substitution ($(, $((, <(, >( or a backtick): record it when collecting, return the index
        past it."""
        if s.startswith("$((", i):
            return arith(i + 3, o, level)
        if s[i] == "`":
            end, closed = scan(i + 1, "bt", None, level + 1)
            raw = s[i + 1:end - 1] if closed else s[i + 1:end]
            text = re.sub(r"\\([\\`$])", r"\1", raw)
        else:
            end, closed = scan(i + 2, "sub", None, level + 1)
            text = s[i + 2:end - 1] if closed else s[i + 2:end]
        if o is not None:
            subs.append((text, "top"))
            o.append(SUB_MARK % (len(subs) - 1))
        return end

    def scan(i, md, o, level):
        """Scan from s[i] in mode md (top, sub, arith, dq, bt, body). Returns (end, closed)."""
        if level > SCAN_MAX_NESTING:
            return n, False
        depth, pending, wstart, cases = 1, [], True, 0
        code = md in ("top", "sub", "arith")
        while i < n:
            c = s[i]
            if md == "bt":
                if c == "\\" and i + 1 < n:
                    i += 2
                    continue
                if c == "`":
                    return i + 1, True
                i += 1
                continue
            if c == "\\":
                if s.startswith("\n", i + 1) and md != "body":
                    i += 2                                # a backslash-newline joins the lines
                    continue
                put(o, s[i:i + 2])
                i += 2
                wstart = False
                continue
            if md == "dq" and c == '"':
                put(o, c)
                return i + 1, True
            if (c == "$" and s.startswith("$(", i)) or c == "`" \
                    or (code and md != "arith" and c in "<>" and s.startswith("(", i + 1)):
                i = substitution(i, o, level)
                wstart = False
                continue
            if not code:                                   # dq, body: everything else is text
                put(o, c)
                i += 1
                continue
            if c == "'" or (c == "$" and s.startswith("$'", i)):
                j, k = i + (2 if c == "$" else 1), None
                while j < n:
                    if s[j] == "\\" and c == "$":
                        j += 2
                        continue
                    if s[j] == "'":
                        k = j
                        break
                    j += 1
                j = n if k is None else k + 1
                put(o, s[i:j])
                i, wstart = j, False
                continue
            if c == '"':
                put(o, c)
                i, _ = scan(i + 1, "dq", o, level + 1)
                wstart = False
                continue
            if md == "arith":
                if c == "(":
                    depth += 1
                elif c == ")":
                    depth -= 1
                    if depth == 0:
                        return i + 1, True
                i += 1
                continue
            if c == "(" and wstart and s.startswith("((", i):     # an arithmetic command: never a heredoc
                i = arith(i + 2, o, level)
                wstart = False
                continue
            if c == "#" and wstart:
                j = s.find("\n", i)
                i = n if j < 0 else j
                continue
            if c == "<" and s.startswith("<<", i):
                if s.startswith("<<<", i):
                    put(o, "<<<")
                    i, wstart = i + 3, True
                    continue
                j = i + 2
                strip = s.startswith("-", j)
                j += 1 if strip else 0
                while j < n and s[j] in " \t":
                    j += 1
                delim, quoted, end, doubt = read_delim(j)
                if delim or quoted or doubt:
                    k = len(docs)
                    if o is not None:
                        docs.append({"body": "", "expand": not quoted, "doubt": doubt})
                    pending.append((delim, strip, k))
                    put(o, " <<__LACKDOC%d__ " % k)
                    i, wstart = end, True
                    continue
            if c == "\n" and pending:
                put(o, c)
                i, wstart = read_bodies(i + 1, pending, o is not None), True
                continue
            if md == "sub" and wstart and CASE_WORD_RE.match(s, i):
                word = CASE_WORD_RE.match(s, i).group(1)
                cases = cases + 1 if word == "case" else max(cases - 1, 0)
            if md == "sub":
                if c == "(":
                    depth += 1
                elif c == ")" and depth == 1 and cases:
                    pass                                   # a case pattern's `)`: the substitution goes on
                elif c == ")":
                    depth -= 1
                    if depth == 0:
                        if o is not None:
                            unfinished(pending)
                        return i + 1, True
            put(o, c)
            wstart = c in SHELL_META
            i += 1
        if o is not None:
            unfinished(pending)
        return n, False

    scan(0, mode, out, 0)
    return "".join(out), subs, docs


CASE_WORD_RE = re.compile(r"(case|esac)(?=[\s;&|)]|$)")
# A redirection operator word as the lexer splits it (2>&1 gives `2`, `>&`, `1`).
REDIR_OP = re.compile(r"^(<<<|&>>?|[<>][<>&|]?)$")
PUNCT_PIECES = re.compile(r"<<<|&>>?|[<>][<>&|]?|&&|\|\||\|&|;;&?|;&|[;&|()\n]")
UNKNOWN_VALUE = "$__LACKUNKNOWN__"


def _strip_redirections(words):
    """Drop redirections (operator, its target and a file-descriptor number before it): they are never operands."""
    out, i = [], 0
    while i < len(words):
        w = words[i]
        if REDIR_OP.match(w):
            if out and out[-1].isdigit():
                out.pop()
            i += 2
            continue
        out.append(w)
        i += 1
    return out
MSYS_DRIVE_RE = re.compile(r"^/([A-Za-z])(/.*|$)")

HOME = os.path.expanduser("~")
# Project roots where recursive rm asks first. Per machine: one path per line in
# ~/lack/.local/guard-protected (~ allowed, # comments). Without the
# file the common project roots below are used; the brain itself is always protected.
PROTECTED_FILE = os.path.join(HOME, "lack", ".local", "guard-protected")
DEFAULT_PROTECTED = ("~/projects", "~/code", "~/src", "~/dev", "~/work", "~/repos")


def load_protected():
    try:
        with open(PROTECTED_FILE, encoding="utf-8") as f:
            lines = [l.split("#", 1)[0].strip() for l in f]
        paths = [l for l in lines if l]
    except OSError:
        paths = list(DEFAULT_PROTECTED)
    paths.append("~/lack")
    return [os.path.normpath(os.path.expanduser(p)) for p in paths]


PROTECTED = load_protected()
# Shared-server mode: stricter process and resource rules (see the module docstring). Only enabling is
# possible from the environment; nothing turns it off once the marker file exists.
SHARED_SERVER = (os.path.exists(os.path.join(HOME, "lack", ".local", "guard-shared-server"))
                 or os.environ.get("LACK_GUARD_SHARED_SERVER") == "1")
# Generated folders: deleting these inside a project is routine.
# ALWAYS_GENERATED may also be cleaned via subpaths (e.g. target/debug);
# LEAF_GENERATED (build, dist, out, tmp) only exempts deleting that folder itself
# so paths like scripts/build/important stay protected.
ALWAYS_GENERATED = {
    "node_modules", ".next", ".turbo", ".cache", "target", ".gradle", ".kotlin",
    "coverage", "test-results", "playwright-report", ".svelte-kit", ".vite",
}
LEAF_GENERATED = {"dist", "build", "out", "tmp"}
SQL_DROP = re.compile(r"\b(DROP\s+(TABLE|DATABASE|SCHEMA|VIEW|INDEX|COLUMN|TYPE|FUNCTION)|TRUNCATE)\b", re.I)
SQL_STMT = re.compile(r"\b(DELETE\s+FROM|UPDATE\s+[\w.\"]+\s+SET)\b(.*?)(;|$)", re.I | re.S)
MONGO_BULK = re.compile(r"\.(drop|dropDatabase|deleteMany|updateMany|remove|bulkWrite)\s*\(")


SHELLS_WITH_C = {"bash", "sh", "zsh", "dash", "ksh"}
SHELL_VALUE_OPTS = {"-o", "+o", "-O", "+O", "--rcfile", "--init-file"}


def _shell_args(args):
    """Parse a shell's own arguments once, as bash does: (has -c, has -s, index of the first operand or None).
    Options end at the first operand, at `--` or at a lone `-`; -o/-O (alone or ending a cluster) and
    --rcfile/--init-file take the next word."""
    i, c, s = 0, False, False
    while i < len(args):
        a = args[i]
        if a in SHELL_VALUE_OPTS:
            i += 2
            continue
        if a in ("--", "-"):
            i += 1
            break
        if a.startswith("--"):
            i += 1
            continue
        if a.startswith(("-", "+")) and len(a) > 1:
            if a[0] == "-":
                c, s = c or "c" in a[1:], s or "s" in a[1:]
            i += 2 if a[-1] in "oO" else 1
            continue
        break
    return c, s, (i if i < len(args) else None)


def _inline_script(prog, args):
    """The script string of `bash -c '...'` / `sh -lc '...'` (prog and args after real_command), else None."""
    if prog not in SHELLS_WITH_C:
        return None
    c, _s, op = _shell_args(args)
    return args[op] if c and op is not None else None


def _shell_reads_stdin(args):
    """True when a shell started with these arguments reads its script from stdin: -s, or no -c and no script
    operand, or a script operand that names stdin (`bash /dev/stdin`, `bash -- /dev/fd/0`)."""
    c, s, op = _shell_args(args)
    if c:
        return False
    if s or op is None:
        return True
    return args[op] in STDIN_PATHS or bool(PROC_STDIN_RE.match(args[op]))


STDIN_PATHS = {"/dev/stdin", "/dev/fd/0", "/proc/self/fd/0"}
PROC_STDIN_RE = re.compile(r"^/proc/(?:\$\$|\$\{\$\}|\$BASHPID|\$\{BASHPID\}|self|thread-self)/fd/0$")
FD_SCRIPT_RE = re.compile(r"^/(?:dev/fd|proc/[^/]+/fd)/")


def _script_operand(args):
    """The script file operand of a shell started with these arguments (no -c/-s), else None; the same parse as
    _shell_reads_stdin."""
    c, s, op = _shell_args(args)
    return None if c or s or op is None else args[op]


class _Unchecked(Exception):
    """Text the guard cannot check (too deep, too complex, an uncertain heredoc): check() blocks it."""


class _Blocked(Exception):
    """A rule blocks the command; the message goes to the agent."""

    def __init__(self, msg):
        super().__init__(msg)
        self.msg = msg


PARSE_MAX_DEPTH = 30        # nested compound commands; deeper text is refused rather than followed
INTERP_MAX_STEPS = 20000    # interpreter steps for one command line (loops, functions); beyond: checked flat
CMD_BUDGET = 500            # simple commands in one command line, nested scripts included; beyond: checked flat
TIME_BUDGET = 0.25          # seconds of interpretation; beyond: checked flat
LOOP_ROUNDS = 4             # loop passes before the state is widened to "any directory"
NESTED_MAX = 3              # nested scripts (substitutions, bash -c, eval, a shell fed on stdin)


ANSI_ESCAPES = {"n": "\n", "t": "\t", "r": "\r", "a": "\a", "b": "\b", "e": "\x1b", "E": "\x1b", "f": "\f",
                "v": "\v", "\\": "\\", "'": "'", '"': '"', "?": "?"}
ARRAY_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(\[[^]]*\])?\+?=$")


def _tokens(text, strict=True):
    """Lex scanned shell text into ("w", word), ("o", operator) and ("r", redirection) tokens, keeping the shell's
    quoting: a quoted `)` or `;` is part of a word, never an operator, and quotes are removed from words as the
    shell removes them. A redirection carries its descriptor number when one is attached (`2>`, `3<<<`).
    `NAME=(...)` (an array assignment) stays one word. strict raises ValueError on an unclosed quote; lenient (the
    flat fallback) takes the rest of the text as quoted."""
    out, buf = [], []
    state = {"word": False, "quoted": False}
    n, i = len(text), 0

    def end_word():
        if state["word"]:
            out.append(("w", "".join(buf)))
        del buf[:]
        state["word"] = state["quoted"] = False

    def unclosed():
        if strict:
            raise ValueError("unclosed quote")

    while i < n:
        c = text[i]
        if c in " \t\r":
            end_word()
            i += 1
        elif c == "\\":
            if i + 1 < n:
                buf.append(text[i + 1])
            state["word"] = state["quoted"] = True
            i += 2
        elif c == "'":
            j = text.find("'", i + 1)
            if j < 0:
                unclosed()
                j = n
            buf.append(text[i + 1:j])
            state["word"] = state["quoted"] = True
            i = j + 1
        elif c == "$" and text.startswith("$'", i):
            j, piece = i + 2, []
            while j < n and text[j] != "'":
                if text[j] == "\\" and j + 1 < n:
                    piece.append(ANSI_ESCAPES.get(text[j + 1], "\\" + text[j + 1]))
                    j += 2
                else:
                    piece.append(text[j])
                    j += 1
            if j >= n:
                unclosed()
            buf.append("".join(piece))
            state["word"] = state["quoted"] = True
            i = j + 1
        elif c == '"':
            j, piece = i + 1, []
            while j < n and text[j] != '"':
                if text[j] == "\\" and j + 1 < n:
                    piece.append(text[j + 1] if text[j + 1] in '$`"\\' else text[j:j + 2])
                    j += 2
                else:
                    piece.append(text[j])
                    j += 1
            if j >= n:
                unclosed()
            buf.append("".join(piece))
            state["word"] = state["quoted"] = True
            i = j + 1
        elif c in ";&|()<>\n":
            op = PUNCT_PIECES.match(text, i).group(0)
            if op == "(" and state["word"] and not state["quoted"] and ARRAY_ASSIGN_RE.match("".join(buf)):
                j, depth = i, 0                      # NAME=(a b c): one word, quotes skipped over
                while j < n:
                    if text[j] in "'\"":
                        k = text.find(text[j], j + 1)
                        j = n if k < 0 else k + 1
                        continue
                    if text[j] == "\\":
                        j += 2
                        continue
                    depth += {"(": 1, ")": -1}.get(text[j], 0)
                    j += 1
                    if depth == 0:
                        break
                buf.append(text[i:j])
                i = j
                continue
            if REDIR_OP.match(op):
                fd = "".join(buf) if state["word"] and not state["quoted"] and "".join(buf).isdigit() else ""
                if fd:
                    del buf[:]
                    state["word"] = False
                end_word()
                out.append(("r", fd + op))
            else:
                end_word()
                out.append(("o", op))
            i += len(op)
        else:
            buf.append(c)
            state["word"] = True
            i += 1
    end_word()
    return out


def _redir_fd(op):
    """(descriptor, operator) of a redirection token: `3<<<` -> ("3", "<<<"); no number -> ("", op)."""
    m = re.match(r"^(\d*)(.*)$", op, re.S)
    return m.group(1), m.group(2)


NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.:-]*$")


class _Parser:
    """Recursive descent over the tokens of one script. Nodes:
    ("list", [(andor, background)]), ("andor", pipe, [(op, pipe)]), ("pipe", [command], negated),
    ("simple", words, redirs), ("group", list, redirs), ("sub", list, redirs), ("if", [(cond, body)], else, redirs),
    ("loop", kind, cond or None, words or None, body, redirs), ("case", words, [(patterns, body, term)], redirs),
    ("func", name, body). Reserved words count only where a command starts. Raises ValueError on text it cannot
    follow (the caller then checks every command flat) and _Unchecked on nesting deeper than PARSE_MAX_DEPTH."""

    def __init__(self, toks):
        self.t, self.i, self.depth = toks, 0, 0

    def peek(self, k=0):
        j = self.i + k
        return self.t[j] if j < len(self.t) else (None, None)

    def at_word(self, *words):
        kind, v = self.peek()
        return kind == "w" and v in words

    def at_op(self, *ops):
        kind, v = self.peek()
        return kind == "o" and v in ops

    def expect(self, word):
        if not self.at_word(word):
            raise ValueError(f"expected {word}")
        self.i += 1

    def skip_nl(self):
        while self.at_op("\n"):
            self.i += 1

    def program(self):
        tree = self.list_(())
        if self.i < len(self.t):
            raise ValueError("unexpected token")
        return tree

    def list_(self, stop):
        items = []
        while True:
            kind, v = self.peek()
            if kind is None or (kind == "o" and v in (")", ";;", ";&", ";;&")) or (kind == "w" and v in stop):
                break
            if kind == "o" and v in ("\n", ";", "&"):
                self.i += 1
                continue
            node = self.andor()
            bg = self.at_op("&")
            if bg or self.at_op(";"):
                self.i += 1
            items.append((node, bg))
        return ("list", items)

    def andor(self):
        first, rest = self.pipeline(), []
        while self.at_op("&&", "||"):
            op = self.peek()[1]
            self.i += 1
            self.skip_nl()
            rest.append((op, self.pipeline()))
        return ("andor", first, rest)

    def pipeline(self):
        neg = False
        while self.at_word("!"):
            neg, self.i = not neg, self.i + 1
        cmds = [self.command()]
        while self.at_op("|", "|&"):
            self.i += 1
            self.skip_nl()
            cmds.append(self.command())
        return ("pipe", cmds, neg)

    def redirs(self):
        out = []
        while True:
            kind, v = self.peek()
            if kind != "r":
                return out
            self.i += 1
            k2, target = self.peek()
            if k2 != "w":
                raise ValueError("redirection without a target")
            self.i += 1
            out.append((v, target))

    def command(self):
        kind, v = self.peek()
        if kind is None:
            raise ValueError("missing command")
        self.depth += 1
        if self.depth > PARSE_MAX_DEPTH:
            raise _Unchecked("nested too deep")
        try:
            if kind == "o" and v == "(":
                self.i += 1
                body = self.list_(())
                if not self.at_op(")"):
                    raise ValueError("unclosed (")
                self.i += 1
                return ("sub", body, self.redirs())
            if kind == "r":                       # `2>/dev/null git ...`: redirections may lead a command
                return self.simple()
            if kind != "w":
                raise ValueError("unexpected operator")
            if v == "{":
                self.i += 1
                body = self.list_(("}",))
                self.expect("}")
                return ("group", body, self.redirs())
            if v == "if":
                return self.if_()
            if v in ("while", "until"):
                self.i += 1
                cond = self.list_(("do",))
                self.expect("do")
                body = self.list_(("done",))
                self.expect("done")
                return ("loop", v, cond, None, body, self.redirs(), None)
            if v in ("for", "select"):
                return self.for_(v)
            if v == "case":
                return self.case_()
            if v == "function":
                self.i += 1
                k2, name = self.peek()
                if k2 != "w":
                    raise ValueError("function without a name")
                self.i += 1
                if self.at_op("(") and self.peek(1) == ("o", ")"):
                    self.i += 2
                self.skip_nl()
                return ("func", name, self.command())
            if self.peek(1) == ("o", "(") and self.peek(2) == ("o", ")") and NAME_RE.match(v):
                self.i += 3
                self.skip_nl()
                return ("func", v, self.command())
            if v == "[[":
                words = []
                while True:
                    k2, w = self.peek()
                    if k2 is None:
                        raise ValueError("unclosed [[")
                    self.i += 1
                    words.append(w)
                    if k2 == "w" and w == "]]":
                        break
                return ("simple", words, self.redirs())
            return self.simple()
        finally:
            self.depth -= 1

    def simple(self):
        words, redirs = [], []
        while True:
            kind, v = self.peek()
            if kind == "w":
                words.append(v)
                self.i += 1
            elif kind == "r":
                redirs.extend(self.redirs())
            else:
                break
        if not words and not redirs:
            raise ValueError("empty command")
        return ("simple", words, redirs)

    def if_(self):
        self.i += 1
        branches, els = [], None
        while True:
            cond = self.list_(("then",))
            self.expect("then")
            branches.append((cond, self.list_(("elif", "else", "fi"))))
            if self.at_word("elif"):
                self.i += 1
                continue
            if self.at_word("else"):
                self.i += 1
                els = self.list_(("fi",))
            self.expect("fi")
            return ("if", branches, els, self.redirs())

    def for_(self, kw):
        self.i += 1
        k2, name = self.peek()
        if k2 != "w":
            raise ValueError("for without a name")
        self.i += 1
        words = []
        self.skip_nl()
        if self.at_word("in"):
            self.i += 1
            while self.peek()[0] == "w":
                words.append(self.peek()[1])
                self.i += 1
        if self.at_op(";"):
            self.i += 1
        self.skip_nl()
        if self.at_word("{"):
            self.i += 1
            body = self.list_(("}",))
            self.expect("}")
        else:
            self.expect("do")
            body = self.list_(("done",))
            self.expect("done")
        return ("loop", kw, None, words, body, self.redirs(), name)

    def case_(self):
        self.i += 1
        k2, word = self.peek()
        if k2 != "w":
            raise ValueError("case without a word")
        self.i += 1
        self.skip_nl()
        self.expect("in")
        arms = []
        while True:
            self.skip_nl()
            if self.at_word("esac"):
                self.i += 1
                break
            if self.at_op("("):
                self.i += 1
            pats = []
            while True:
                k3, p = self.peek()
                if k3 != "w":
                    raise ValueError("bad case pattern")
                self.i += 1
                pats.append(p)
                if self.at_op("|"):
                    self.i += 1
                    continue
                break
            if not self.at_op(")"):
                raise ValueError("bad case pattern")
            self.i += 1
            body = self.list_(("esac",))
            term = None
            if self.at_op(";;", ";&", ";;&"):
                term = self.peek()[1]
                self.i += 1
            arms.append((pats, body, term))
            if term is None:
                self.skip_nl()
                self.expect("esac")
                break
        return ("case", [word], arms, self.redirs())


def _join(a, b):
    """The state after one of two paths; None is a path that never gets there (after exit)."""
    if a is None:
        return b
    if b is None:
        return a
    return _merge(a, b)


def _state_key(c):
    return (c.known, frozenset({c.cwd} | c.alts) if c.known else None, c.cleared,
            tuple(sorted(((k, str(v)) for k, v in c.env.items()))), tuple(sorted(c.vars.items())),
            frozenset(c.marked), frozenset(c.maybe), c.allexport, tuple(map(str, c.dirs)), c.oldpwd)


def _widen(c):
    w = c.copy()
    w.known, w.alts, w.dirs, w.oldpwd = False, frozenset(), [], None
    return w


class _Frame:
    """One scanned script: its substitutions and heredocs, and how deep it is nested."""

    def __init__(self, subs, docs, depth):
        self.subs, self.docs, self.depth = subs, docs, depth
        self.done_subs, self.done_docs = set(), set()


class _Budget(Exception):
    """The interpreter's work budget ran out: check() checks the whole command flat instead (P4)."""


def _walk(node):
    """Every node of a parse tree (iteratively: deep trees do not recurse here)."""
    stack = [node]
    while stack:
        nd = stack.pop()
        yield nd
        kind = nd[0]
        if kind == "list":
            stack.extend(item for item, _bg in nd[1])
        elif kind == "andor":
            stack.append(nd[1])
            stack.extend(p for _op, p in nd[2])
        elif kind == "pipe":
            stack.extend(nd[1])
        elif kind in ("group", "sub"):
            stack.append(nd[1])
        elif kind == "if":
            for cond, body in nd[1]:
                stack += [cond, body]
            if nd[2] is not None:
                stack.append(nd[2])
        elif kind == "loop":
            if nd[2] is not None:
                stack.append(nd[2])
            stack.append(nd[4])
        elif kind == "case":
            stack.extend(body for _p, body, _t in nd[2])
        elif kind == "func":
            stack.append(nd[2])


TARGET_VARS = ("GIT_DIR", "GIT_WORK_TREE")
FLAT_OPAQUE = {"source", ".", "eval"}          # flat mode: commands that may change variables the text never names
PERMISSIVE_VARS = ("VITEST_MAX_WORKERS",)       # a fact that allows a command the guard would otherwise block


def _opaque(S, keep_env=False):
    """The state after something the guard does not follow (a sourced file, eval, a trap, an alias): any directory,
    git's repository variables unknown, and no permissive environment fact trusted (any of them may now be
    exported with any value, or unset). keep_env (source/.): permissive environment facts stay as they were."""
    T = _widen(S)
    for k in TARGET_VARS + (() if keep_env else PERMISSIVE_VARS):
        T.env[k] = UNKNOWN_VALUE
        T.vars.pop(k, None)
        T.maybe.add(k)
        T.marked.discard(k)
    return T


STDIN_ECHOES = {"echo", "printf"}
CONTROL = ("exit", "return", "break", "continue")
SET_SAFE_FLAGS = set("eubxvfnhmBCHPET")
SET_SAFE_OPTS = {"errexit", "nounset", "pipefail", "xtrace", "verbose", "noglob", "noclobber", "errtrace",
                 "functrace", "notify", "hashall", "monitor", "braceexpand", "histexpand", "physical", "noexec",
                 "ignoreeof", "emacs", "vi", "history", "interactive-comments", "onecmd"}
SHOPT_SAFE = {"globstar", "nullglob", "extglob", "dotglob", "nocaseglob", "failglob", "nocasematch",
              "inherit_errexit", "globasciiranges", "checkwinsize", "histappend", "progcomp", "promptvars",
              "sourcepath", "xpg_echo", "checkhash", "cmdhist", "lithist", "huponexit"}
VAR_SETTERS = {"read", "mapfile", "readarray", "getopts"}
PARAM_ASSIGN_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*):?=")
TRAP_AT_END = {"EXIT", "0", "SIGEXIT"}


def _set_effect(args):
    """`set` arguments -> (opaque, allexport) where opaque means an option the guard does not model and allexport is
    True/False when -a/+a (or -o/+o allexport) is given, else None."""
    opaque, allexport, i = False, None, 0
    while i < len(args):
        a = args[i]
        if a in ("--", "-") or not a.startswith(("-", "+")) or len(a) < 2:
            break
        on = a[0] == "-"
        if a in ("-o", "+o"):
            name = args[i + 1] if i + 1 < len(args) else ""
            if name == "allexport":
                allexport = on
            elif name and name not in SET_SAFE_OPTS:
                opaque = True
            i += 2
            continue
        takes = 0
        for ch in a[1:]:
            if ch == "a":
                allexport = on
            elif ch == "o":
                takes += 1
            elif ch not in SET_SAFE_FLAGS:
                opaque = True
        for name in args[i + 1:i + 1 + takes]:
            if name == "allexport":
                allexport = on
            elif name not in SET_SAFE_OPTS:
                opaque = True
        i += 1 + takes
    return opaque, allexport


class _Interp:
    """An abstract interpreter over the parse tree. A state is a _Ctx (the directories the shell may be in and its
    environment) or None (a path that never gets here). Each node maps a state to (state if it succeeds, state if
    it fails); every possible path is kept, so a later command is judged in every directory it may run in:
    - `a && b`, `a || b`: b runs from a's success (failure) state; a skipped b leaves a's state; cd may fail.
    - pipeline elements, ( ), `&` and substitutions run on copies: nothing they change leaks.
    - if/case: every branch, joined; loops run zero or more times: passes are joined to a fixpoint (widened to
      "any directory" after LOOP_ROUNDS), then checked once from it.
    - a fact that permits something (a test-worker limit) holds after a join only when every path has it.
    P1: after a script runs, every simple command it contains that no path reached (after exit or return, a
    function never called) is judged from an unknown directory with no facts from the line.
    P2: what is not modelled exactly makes the state unknown (see _opaque, _widen): pushd/popd, case fallthrough,
    source/., eval, traps that may fire before the end, aliases, set/shopt options beyond the harmless ones,
    control flow reached through a wrapper (`builtin exit`), functions that recurse or move the directory.
    P4: past CMD_BUDGET commands, INTERP_MAX_STEPS steps or TIME_BUDGET seconds, _Budget makes check() redo the
    whole line in flat mode."""

    def __init__(self, worker, flat_only=False):
        self.worker, self.ask, self.heavy = worker, None, None
        self.funcs, self.calls, self.loop_exits, self.func_exits, self.inherit = {}, [], [], [], []
        self.dry, self.steps, self.cmds = 0, 0, 0
        self.flat_only, self.seen, self.rec_checked = flat_only, set(), set()
        self.t0 = time.monotonic()

    # -- scripts ------------------------------------------------------------------------------------------------
    def script(self, text, S, depth, mode="top"):
        if depth > NESTED_MAX:
            raise _Unchecked("nested too deep")
        body, subs, docs = _scan(text, mode)
        for d in docs:
            if d.get("doubt"):
                raise _Unchecked(f"a heredoc with {d['doubt']}; write the heredoc plainly")
        F = _Frame(subs, docs, depth)
        if mode == "arith":                    # an arithmetic expression runs only its substitutions
            for k in range(len(subs)):
                self.run_sub(F, k, S)
            return S, S
        if self.flat_only:
            return self.flat(F, body, S)
        try:
            tree = _Parser(_tokens(body)).program()
        except ValueError:
            return self.flat(F, body, S)
        simples = [nd for nd in _walk(tree) if nd[0] == "simple"]
        self.cmds += len(simples)
        if self.cmds > CMD_BUDGET:
            raise _Budget()
        out = self.run(tree, S, F)
        if not self.dry:                       # P1: what no path reached is judged too, from an unknown state
            U = self.unknown(S)                # (a whole pipeline at a time, so a pipe still feeds stdin)
            if any(id(nd) not in self.seen for nd in simples):
                for nd in _walk(tree):
                    if nd[0] == "pipe" and any(x[0] == "simple" and id(x) not in self.seen for x in _walk(nd)):
                        self.run(nd, U, F)
            for k in range(len(subs)):
                if k not in F.done_subs:
                    self.run_sub(F, k, U)
            for k in range(len(docs)):
                if k not in F.done_docs:
                    self.doc_subs(F, k, U)
        return out

    @staticmethod
    def unknown(S):
        """Any directory and no facts from the command line (only the environment the guard was started with),
        except that a repository variable or a limit the line changed (set, exported, unset, possibly exported)
        stays changed, with an unknown value: a nested or flat check never starts from a cleaner state than the
        line it is in."""
        U = _Ctx(S.cwd, None, S.cleared, False)
        for k in TARGET_VARS + PERMISSIVE_VARS:
            if k in S.env or k in S.maybe or k in S.marked or (k in S.vars and S.allexport):
                U.env[k] = UNKNOWN_VALUE
                U.maybe.add(k)
        return U

    def flat(self, F, text, S):
        """P3, text the parser cannot follow (or past the budget): lexed with its quoting kept, split at every
        operator, and every simple command judged from an unknown directory with no facts from the line; `bash -c`
        strings, eval, substitutions and heredoc bodies are still followed, a pipe still feeds the next command's
        stdin."""
        U = self.unknown(S)
        if self.dry:
            return U, U
        toks = _tokens(text, strict=False)
        words = {v for kind, v in toks if kind == "w"}
        opaque = bool(words & FLAT_OPAQUE)
        for name in TARGET_VARS + PERMISSIVE_VARS:
            widen = opaque if name in TARGET_VARS else "eval" in words     # source/. keep limits (see P2)
            if widen or name in text:           # set, exported or unset somewhere: any value, or none
                U.env[name] = UNKNOWN_VALUE
                U.maybe.add(name)
        for k in range(len(F.subs)):
            self.run_sub(F, k, U)
        for k in range(len(F.docs)):
            self.doc_subs(F, k, U)
        if F.docs and any(kind == "w" and basename(v) in SHELLS_WITH_C for kind, v in toks):
            for d in F.docs:                     # a heredoc may feed a shell in a way the split misses
                self.nested(d["body"], self.fresh(U), F)
        words, redirs, upstream, i = [], [], None, 0
        while i <= len(toks):
            kind, v = toks[i] if i < len(toks) else ("o", ";")
            i += 1
            if kind == "w":
                words.append(v)
                continue
            if kind == "r":
                if i < len(toks) and toks[i][0] == "w":
                    redirs.append((v, toks[i][1]))
                    i += 1
                continue
            node = ("simple", words, redirs) if words or redirs else None
            if node is not None:
                self.simple(node, U, F, upstream)
            upstream = (node, F) if node is not None and v in ("|", "|&") else None
            words, redirs = [], []
        return U, U

    def nested(self, text, S, F, mode="top"):
        if text.strip():
            return self.script(text, S, F.depth + 1, mode)
        return S, S

    @staticmethod
    def fresh(S):
        """A new shell: it sees only exported variables."""
        c = S.copy()
        c.vars, c.marked, c.maybe = {}, set(), set()
        return c

    def run_sub(self, F, k, S):
        if self.dry or k >= len(F.subs) or S is None:
            return
        F.done_subs.add(k)
        text, mode = F.subs[k]
        self.nested(text, S.copy(), F, mode)

    def doc_subs(self, F, k, S):
        if self.dry or k >= len(F.docs) or S is None:
            return
        F.done_docs.add(k)
        if F.docs[k]["expand"]:
            for sub, mode in _scan(F.docs[k]["body"], "body")[1]:
                self.nested(sub, S.copy(), F, mode)

    def redir_subs(self, redirs, F, S):
        for _op, target in redirs:
            for m in SUB_MARK_RE.finditer(target):
                self.run_sub(F, int(m.group(1)), S)
            m = DOC_MARK_RE.match(target)
            if m:
                self.doc_subs(F, int(m.group(1)), S)

    # -- the tree -------------------------------------------------------------------------------------------------
    def run(self, node, S, F, upstream=None):
        if S is None:
            return None, None
        self.steps += 1
        if self.steps > INTERP_MAX_STEPS or (not self.steps & 127 and time.monotonic() - self.t0 > TIME_BUDGET):
            raise _Budget()
        kind = node[0]
        if kind == "list":
            cur, out = S, (S, S)
            for item, bg in node[1]:
                if cur is None:
                    return None, None
                if bg:
                    if not self.dry:
                        self.run(item, cur.copy(), F)
                    out = (cur, cur)
                    continue
                out = self.run(item, cur, F)
                cur = _join(*out)
            return out if cur is not None else (None, None)
        if kind == "andor":
            s, f = self.run(node[1], S, F)
            for op, pipe in node[2]:
                if op == "&&":
                    s2, f2 = self.run(pipe, s, F) if s is not None else (None, None)
                    s, f = s2, _join(f, f2)
                else:
                    s2, f2 = self.run(pipe, f, F) if f is not None else (None, None)
                    s, f = _join(s, s2), f2
            return s, f
        if kind == "pipe":
            cmds, neg = node[1], node[2]
            if len(cmds) == 1:
                s, f = self.run(cmds[0], S, F, upstream)
            else:
                if not self.dry:              # every element runs in a subshell: nothing it changes leaks
                    prev = upstream
                    for c in cmds:
                        self.run(c, S.copy(), F, prev)
                        prev = (c, F)
                s, f = S, S
            return (f, s) if neg else (s, f)
        if kind == "simple":
            return self.simple(node, S, F, upstream)
        if kind in ("group", "sub"):
            return self.compound(node, node[2], S, F, upstream, lambda T: self.run(node[1], T, F),
                                 sub=kind == "sub")
        if kind == "if":
            return self.compound(node, node[3], S, F, upstream, lambda T: self.if_(node, T, F))
        if kind == "loop":
            return self.compound(node, node[5], S, F, upstream, lambda T: self.loop(node, T, F))
        if kind == "case":
            return self.compound(node, node[3], S, F, upstream, lambda T: self.case_(node, T, F))
        if kind == "func":
            self.funcs.setdefault(node[1], []).append((node[2], F))
            if not self.dry:                  # checked where it is defined too (it may run from anywhere)
                self.call(node[1], S.copy())
            return S, S
        raise ValueError(f"unknown node {kind}")

    def compound(self, node, redirs, S, F, upstream, body, sub=False):
        if not self.dry:
            self.redir_subs(redirs, F, S)
        src = self.stdin_source(redirs, F, upstream)
        if src is not None:
            self.inherit.append(src)
        try:
            if sub:
                if not self.dry:
                    body(S.copy())
                return S, S
            return body(S)
        finally:
            if src is not None:
                self.inherit.pop()

    def if_(self, node, S, F):
        acc, cur = None, S
        for cond, body in node[1]:
            if cur is None:
                break
            cs, cf = self.run(cond, cur, F)
            acc = _join(acc, _join(*self.run(body, cs, F)))
            cur = cf
        acc = _join(acc, _join(*self.run(node[2], cur, F)) if node[2] is not None else cur)
        return acc, acc

    def loop(self, node, S, F):
        _kind, kw, cond, words, body = node[:5]
        var = node[6] if len(node) > 6 else None
        if not self.dry and words:
            for w in words:
                for m in SUB_MARK_RE.finditer(w):
                    self.run_sub(F, int(m.group(1)), S)

        def once(X):
            if var:                            # the loop variable takes values the guard does not follow
                X = X.copy()
                X.assign(var, UNKNOWN_VALUE)
            self.loop_exits.append([])
            try:
                if cond is None:
                    out, start = X, X
                else:
                    cs, cf = self.run(cond, X, F)
                    start, out = (cs, cf) if kw == "while" else (cf, cs)
                end = _join(*self.run(body, start, F)) if start is not None else None
                for st in self.loop_exits[-1]:
                    end = _join(end, st)
                return out, end
            finally:
                self.loop_exits.pop()

        X = S
        self.dry += 1
        try:
            if self.dry > 1:                 # inside another loop's passes: one pass, widened (stays linear)
                X = _widen(S)
                out, end = once(X)
                X = _join(_join(X, end), out)
            else:
                for _ in range(LOOP_ROUNDS):
                    out, end = once(X)
                    nxt = _join(X, end)
                    if _state_key(nxt) == _state_key(X):
                        break
                    X = nxt
                else:
                    X = _widen(_join(X, end))
        finally:
            self.dry -= 1
        out, end = once(X)                   # the checking pass, from every state a pass may start in
        res = _join(_join(X, out), end)
        return res, res

    def case_(self, node, S, F):
        if not self.dry:
            for w in node[1] + [p for pats, _b, _t in node[2] for p in pats]:
                for m in SUB_MARK_RE.finditer(w):
                    self.run_sub(F, int(m.group(1)), S)
        acc, fell, prev_term = S, False, None
        for _pats, body, term in node[2]:
            fell = fell or prev_term in (";&", ";;&")
            start = _widen(acc) if fell else S  # after a fallthrough (;& or ;;&): not followed exactly
            acc = _join(acc, _join(*self.run(body, start, F)))
            prev_term = term
        return acc, acc

    def call(self, name, S):
        if name in self.calls:                # recursion: the body is judged once more from an unknown state
            if name not in self.rec_checked and not self.dry:
                self.rec_checked.add(name)
                U = self.unknown(S)
                for body, F in self.funcs[name]:
                    self.run(body, U, F)
            T = _opaque(S)
            return T, T
        self.calls.append(name)
        self.func_exits.append([])
        try:
            acc = None
            for body, F in self.funcs[name]:
                acc = _join(acc, _join(*self.run(body, S, F)))
            for st in self.func_exits[-1]:
                acc = _join(acc, st)
            if acc is not None and (acc.cwd, acc.alts, acc.known) != (S.cwd, S.alts, S.known):
                acc = _widen(acc)              # a function that moves the directory: not followed exactly
            return acc, acc
        finally:
            self.calls.pop()
            self.func_exits.pop()

    # -- simple commands ------------------------------------------------------------------------------------------
    def simple(self, node, S, F, upstream):
        words, redirs = node[1], node[2]
        if not self.dry:
            self.seen.add(id(node))
            for w in words:
                for m in SUB_MARK_RE.finditer(w):
                    self.run_sub(F, int(m.group(1)), S)
            self.redir_subs(redirs, F, S)
        if not words:
            return S, S
        defaults = [m.group(1) for w in words for m in PARAM_ASSIGN_RE.finditer(w)]
        if defaults:                            # ${NAME:=value} assigns NAME as the word expands
            S = S.copy()
            for name in defaults:
                S.assign(name, UNKNOWN_VALUE)
        if all(ASSIGN_RE.match(w) for w in words):
            T = S.copy()
            for w in words:                     # NAME=value alone: the shell's own variable
                m = ASSIGN_RE.match(w)
                T.assign(m.group(1), m.group(2))
            return T, T
        lead = next((w for w in words if not ASSIGN_RE.match(w)), None)
        if lead in self.funcs:
            src = self.stdin_source(redirs, F, upstream)
            if src is not None:                 # what the function's commands read on stdin
                self.inherit.append(src)
            prefix = [ASSIGN_RE.match(w) for w in words[:words.index(lead)]]
            C = S
            if prefix:                          # `NAME=v f`: the body (and its children) see NAME=v for this call
                C = S.copy()
                for m in prefix:
                    C.export(m.group(1), m.group(2))
            try:
                T, U = self.call(lead, C)
            finally:
                if src is not None:
                    self.inherit.pop()
            if prefix:                          # afterwards the names are as before (bash; POSIX mode keeps them)
                outs = []
                for st in (T, U):
                    if st is not None:
                        st = st.copy()
                        for m in prefix:
                            n = m.group(1)
                            st.env[n] = UNKNOWN_VALUE
                            st.maybe.add(n)
                    outs.append(st)
                T, U = outs
            return T, U
        ctx = S.copy()
        prog, args = real_command(words, ctx)
        if prog == "flock-unparsable":
            raise _Blocked("bash-guard: unrecognized flock option; use -o, -w N, -n, -x, -s or -c.")
        if prog == "env-split-unparsable":
            raise _Blocked("bash-guard: `env -S` with `$` or `\\c` in its value is not checked; write the command "
                           "out without env -S.")
        if not prog:
            return S, S
        if prog.startswith(UNKNOWN_VALUE) and self.worker and not self.dry:   # named by a spawner's input
            raise _Blocked(SPAWN_BLOCK)
        if prog in CONTROL:
            if lead != prog:                    # through a wrapper (builtin exit, command return): not followed
                T = _widen(S)
                return T, T
            if prog == "exit":
                return None, None
            if prog in ("break", "continue") and self.loop_exits:
                self.loop_exits[-1].append(S)
                return None, None
            if prog == "return" and self.func_exits:
                self.func_exits[-1].append(S)
                return None, None
            return S, S
        if prog == "eval":
            s, f = self.nested(" ".join(args), S, F)
            T = _opaque(_join(s, f) or S)
            return T, T
        if prog in ("source", "."):
            T = _opaque(S, keep_env=True)       # a sourced file may move anywhere; limits are kept (see P2)
            return T, T
        if prog == "trap":
            return self.trap(args, S, F)
        if prog == "alias":
            values = [a.split("=", 1)[1] for a in args if "=" in a and not a.startswith("-")]
            if not values:
                return S, S
            if not self.dry:
                for v in values:                # an alias body is a script the shell may run later
                    self.nested(v, self.unknown(S), F)
            T = _opaque(S)
            return T, T
        if prog == "set":
            opaque, allexport = _set_effect(args)
            T = _opaque(S) if opaque else S.copy()
            if allexport is not None:
                T.allexport = allexport
            return T, T
        if prog == "shopt":
            names = [a for a in args if not a.startswith("-")]
            changes = any(a.startswith("-") and set(a[1:]) & set("su") for a in args)
            if changes and any(n not in SHOPT_SAFE for n in names):
                T = _opaque(S)
                return T, T
            return S, S
        T = S.copy()
        if prog in VAR_SETTERS or (prog == "printf" and "-v" in args):
            names = ([args[args.index("-v") + 1]] if prog == "printf" and args.index("-v") + 1 < len(args)
                     else [a for a in args if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", a)] or ["REPLY"])
            for name in names:                  # read/mapfile/getopts/printf -v: a value the guard cannot know
                T.assign(name, UNKNOWN_VALUE)
            S = T
            T = S.copy()
        if _shell_builtin(prog, args, words, T):
            if prog == "cd" and ctx.get("CDPATH") and any(not a.startswith("-") and not _abs_raw(a) for a in args):
                _goto(T, None)                  # `CDPATH=... cd rel`: any CDPATH entry
            if prog in ("cd", "pushd", "popd"):
                return T, S                     # it may fail and leave the directory as it was
            return T, T
        if not self.dry:
            self.judge(words, prog, args, ctx, S)
            inline = _inline_script(prog, args)
            if inline and inline.strip():
                src = self.stdin_source(redirs, F, upstream)
                if src is not None:             # `bash -c 'bash'`: the inner shell reads the outer one's stdin
                    self.inherit.append(src)
                try:
                    self.nested(inline, self.fresh(ctx), F)
                finally:
                    if src is not None:
                        self.inherit.pop()
            self.stdin_scripts(words, prog, args, ctx, redirs, F, upstream)
            self.spawn(prog, args, ctx, redirs, F, upstream)
        return S, S

    def spawn(self, prog, args, ctx, redirs, F, upstream):
        """xargs, find -exec, parallel and watch start commands of their own: judge each child in a new process
        environment, fed the stdin it really gets ("null": nothing a shell could read as a script)."""
        if prog not in SPAWNERS:
            return
        src = self.stdin_source(redirs, F, upstream)
        for kind, payload, stdin, moved in _spawned(prog, args, src):
            S2 = self.fresh(ctx)
            if moved:
                S2 = _widen(S2)
            if kind == "stdin":                 # parallel without a command: its input lines are the commands
                if src is None:
                    continue
                text, certain = src
                if not certain and self.worker:
                    raise _Blocked(STDIN_BLOCK)
                if text:
                    self.nested(text, S2, F)
                continue
            feed = ("", True) if stdin == "null" else src
            if feed is not None:
                self.inherit.append(feed)
            try:
                if kind == "words":
                    self.simple(("simple", payload, []), S2, F, None)
                else:
                    self.nested(payload, S2, F)
            finally:
                if feed is not None:
                    self.inherit.pop()

    def trap(self, args, S, F):
        """trap ACTION SIGNAL...: the action is a script that runs later, from wherever the shell is then. One that
        runs only at the end (EXIT) changes nothing after it here; any other may run between later commands."""
        rest = args[1:] if args[:1] == ["--"] else args
        if not rest or rest[0].startswith("-") or len(rest) < 2:
            return S, S                         # listing, -p, -l, or resetting one signal
        action, sigs = rest[0], [x.upper() for x in rest[1:]]
        if not self.dry and action.strip() and action != "-":
            self.nested(action, self.unknown(S), F)
        if all(x in TRAP_AT_END for x in sigs) or action in ("", "-"):
            return S, S
        T = _opaque(S)
        return T, T

    def judge(self, words, prog, args, ctx, S):
        variants = [ctx] if not S.alts else []
        for v in ([S.cwd] + sorted(S.alts)) if S.alts else []:
            vctx = S.copy()                     # each directory the shell may be in, judged on its own
            vctx.cwd, vctx.alts = v, frozenset()
            variants.append(vctx)
        for vctx in variants:
            vprog, vargs = (prog, args) if vctx is ctx else real_command(words, vctx)
            if not vprog:
                continue
            # unwrapping (env -C, sudo -D, a runner's -C) may itself leave several directories: each on its own
            for wctx in _each_dir(vctx):
                kind, out = _judge(words, vprog, vargs, wctx, self.worker)
                if kind == "block":
                    raise _Blocked(out)
                reason, h = out
                self.heavy = self.heavy or h
                ask = self.ask
                if reason and ask != REGISTRY_ASK and (reason == REGISTRY_ASK or ask is None
                                                       or (reason in GATE_ASKS and ask not in GATE_ASKS)):
                    self.ask = reason

    # -- stdin ----------------------------------------------------------------------------------------------------
    def stdin_source(self, redirs, F, upstream):
        """What a command reads on stdin: (text or None, certain) or None for nothing the command line feeds.
        Only descriptor 0 counts (`3<<<x` is not stdin)."""
        src = None
        for op, target in redirs:
            fd, base = _redir_fd(op)
            if fd not in ("", "0"):
                continue
            m = DOC_MARK_RE.match(target)
            if base == "<<" and m and int(m.group(1)) < len(F.docs):
                d = F.docs[int(m.group(1))]
                src = (d["body"], not (d["expand"] and any(c in d["body"] for c in "$`")))
            elif base == "<<<":
                src = (target, not any(c in target for c in "$`"))
            elif base in ("<", "<>", "<&"):
                src = (None, False)
        if src is None and upstream is not None:
            src = self.upstream_text(*upstream)
        if src is None and self.inherit:
            src = self.inherit[-1]
        return src

    def upstream_text(self, node, F):
        """The output of a pipeline element when the guard can read it from the command line: echo of literals
        without backslashes, printf of a format _printf can follow, cat of a heredoc or here-string. Anything else
        (a function, a compound command, another program) is (None, False)."""
        if node is None or node[0] != "simple" or not node[1] or node[1][0] in self.funcs:
            return None, False
        prog, args = real_command(node[1], _Ctx(HOME))
        if prog == "echo":
            while args and re.fullmatch(r"-[neE]+", args[0]):
                args = args[1:]
            text = " ".join(args)
            return (None, False) if "\\" in text else (text, not any(c in text for c in "$`"))
        if prog == "printf":
            if args[:1] == ["--"]:
                args = args[1:]
            if not args:
                return "", True
            text = None if args[0].startswith("-") else _printf(args[0], args[1:])
            if text is None:
                return None, False
            return text, not any(c in w for w in args for c in "$`")
        if prog == "cat" and not [a for a in args if a != "-" and not a.startswith("-")]:
            return self.stdin_source(node[2], F, None) or (None, False)
        return None, False

    def stdin_scripts(self, words, prog, args, ctx, redirs, F, upstream):
        """A shell that reads its script from stdin runs that text: check it as a script where the shell runs. Any
        other program's stdin is data and is not inspected (xargs and parallel: see spawn)."""
        if prog not in SHELLS_WITH_C:
            return
        op = _script_operand(args)
        if (op is not None and (FD_SCRIPT_RE.match(op) or SUB_MARK_RE.fullmatch(op))
                and not _shell_reads_stdin(args) and self.worker):
            raise _Blocked("bash-guard: a shell runs a script from a file descriptor the guard cannot read (%s). "
                           "Workers run the commands directly or with `bash -c '...'`." % op)
        if not _shell_reads_stdin(args):
            return
        src = self.stdin_source(redirs, F, upstream)
        if src is None:
            return
        text, certain = src
        if not certain and self.worker:
            raise _Blocked(STDIN_BLOCK)
        if text:
            self.nested(text, self.fresh(ctx), F)


SPAWNERS = {"xargs", "find", "parallel", "watch"}
XARGS_FLAGS = set("0prtxo")
XARGS_VALUE = set("aEILnPsdJRS")                 # J, R, S: BSD xargs
XARGS_OPTIONAL = set("eil")                      # -e[EOF], -i[REPL], -l[N]: only an attached value
XARGS_LONG_FLAGS = {"--null", "--interactive", "--no-run-if-empty", "--verbose", "--exit", "--open-tty",
                    "--show-limits", "--help", "--version"}
XARGS_LONG_VALUE = {"--arg-file", "--delimiter", "--max-args", "--max-procs", "--max-chars", "--process-slot-var"}
XARGS_LONG_OPTIONAL = {"--eof", "--replace", "--max-lines"}
FIND_EXEC = {"-exec", "-execdir", "-ok", "-okdir"}
PARALLEL_SEPS = {":::", ":::+", "::::", "::::+"}
PARALLEL_MAX_CANDIDATES = 8      # command starts tried after an unknown parallel option
SPAWN_MAX_ITEMS = 100            # literal input items or ::: values a spawner runs; more: a controlled block
SPAWN_MAX_CHILDREN = 256
PARALLEL_VALUE = {"-a", "-j", "-P", "-S", "-d", "-E", "-I", "-n", "-N", "-L", "-s", "-C"}
PARALLEL_LONG_VALUE = {
    "--arg-file", "--jobs", "--max-procs", "--sshlogin", "--sshloginfile", "--slf", "--delimiter", "--colsep",
    "--max-args", "--max-replace-args", "--max-lines", "--max-chars", "--block", "--block-size", "--tmpdir",
    "--tempdir", "--results", "--res", "--joblog", "--env", "--workdir", "--wd", "--halt", "--timeout", "--delay",
    "--retries", "--tagstring", "--memfree", "--memsuspend", "--load", "--nice", "--basefile", "--bf", "--return",
    "--transferfile", "--tf", "--header", "--rpl", "--termseq", "--sql", "--sqlmaster", "--sqlworker",
    "--compress-program", "--decompress-program", "--ctagstring", "--limit", "--hostgroups", "--sshdelay", "--ssh",
    "--profile", "--arg-sep", "--arg-file-sep", "--recstart", "--recend", "--group-by", "--semaphorename",
    "--semaphoretimeout", "--id", "--shuf-seed"}
PARALLEL_LONG_FLAGS = {
    "--progress", "--bar", "--eta", "--files", "--files0", "--group", "--ungroup", "--line-buffer", "--linebuffer",
    "--keep-order", "--keeporder", "--quote", "--pipe", "--pipepart", "--cat", "--fifo", "--tag", "--verbose",
    "--dry-run", "--no-run-if-empty", "--null", "--xargs", "--will-cite", "--silent", "--shuf", "--round-robin",
    "--semaphore", "--fg", "--bg", "--plus", "--retry-failed", "--resume-failed", "--resume", "--compress",
    "--no-notice", "--version", "--help", "--number-of-cpus", "--number-of-cores", "--number-of-threads",
    "--number-of-sockets", "--nonall", "--onall", "--cleanup", "--transfer", "--trc", "--shebang",
    "--shebang-wrap", "--embed", "--ctag", "--color-failed", "--latest-line", "--trim", "--parens", "--eof",
    "--replace"}
PARALLEL_FLAGS = set("0kmXqrtuvg")
PARALLEL_REPLACE_RE = re.compile(r"\{(\d*|\.|/|//|/\.|#|%|\d+[./]*)\}")
WATCH_SHORT_VALUE = set("nqs")
WATCH_LONG_VALUE = {"--interval", "--equexit", "--shotsdir"}


def _needs_operand(words):
    """True when the input would supply a child's first operand (`xargs git -C dir`, `xargs rm -f`): the guard
    then judges the child with an unknown operand."""
    prog, args = real_command(words, _Ctx(HOME))
    if prog == "git":
        return _git_globals(args, _Ctx(HOME))[0] >= len(args)
    return not any(a and not a.startswith("-") for a in args)


def _xargs_child(args):
    """xargs OPTIONS [command [initial-arguments]]: (command words, reads its input from a file, input delimiter:
    None for blanks and quotes, else the character, readings). Each reading is (replacement token or None,
    batching); batching is ("n", N) for -n/--max-args, ("L", N) for -L/-l/--max-lines, ("any", None) when a size
    limit (-s/--max-chars) or a value that is not a literal number may split the input anywhere, else None (all
    items in one invocation). Options apply left to right as in GNU findutils: -I/-i/--replace turns replacement on
    and clears -n/-L; -n 1 while replacement is on is ignored; any other -n, and -L/-l, turn replacement off. A count
    that is not plain ASCII decimal is unknown: with replacement on, both of its readings are kept (every reading is
    checked). An option the guard does not know blocks: it decides where the command starts."""
    i, arg_file, delim = 0, False, None
    states = [(None, None, False)]               # (repl, batch, sized) for every reading still possible

    def count(v, default=None):
        return int(v) if re.fullmatch(r"[0-9]{1,6}", v, re.ASCII) and int(v) > 0 else default

    def on_repl(tok):
        states[:] = [(tok, None, False) for _ in states[:1]]

    def on_n(n):
        out = []
        for repl, batch, sized in states:
            if repl is not None and n == 1:
                out.append((repl, batch, sized))                     # GNU ignores -n1 next to -I
            elif repl is not None and n is None:
                out += [(repl, batch, sized), (None, batch, True)]   # unknown count: both readings
            else:
                out.append((None, ("n", n) if n else batch, sized or not n))
        states[:] = out

    def on_l(n):
        states[:] = [(None, ("L", n) if n else batch, sized or not n) for _repl, batch, sized in states]

    def on_sized():
        states[:] = [(repl, batch, True) for repl, batch, _sized in states]

    while i < len(args):
        a = args[i]
        if a == "--":
            i += 1
            break
        if not a.startswith("-") or a == "-":
            break
        if a.startswith("--"):
            name, eq, val = a.partition("=")
            nxt = args[i + 1] if i + 1 < len(args) else ""
            if name == "--replace":
                on_repl(val if eq and val else "{}")
            elif name == "--arg-file":
                arg_file = True
            elif name == "--null":
                delim = "\0"
            elif name == "--delimiter":
                delim = _xargs_delim(val if eq else nxt)
            elif name == "--max-args":
                on_n(count(val if eq else nxt))
            elif name == "--max-lines":
                on_l(count(val, 1) if eq else 1)
            elif name == "--max-chars":
                on_sized()
            if name in XARGS_LONG_FLAGS or name in XARGS_LONG_OPTIONAL or ("=" in a and name in XARGS_LONG_VALUE):
                i += 1
            elif name in XARGS_LONG_VALUE:
                i += 2
            else:
                raise _Blocked("bash-guard: unrecognized xargs option %s; write the xargs options out plainly "
                               "(-0 -r -n N -I {} -P N -d D -a FILE -L N ...)." % name)
            continue
        j, step = 1, 1
        while j < len(a):
            c = a[j]
            if c in XARGS_FLAGS:
                if c == "0":
                    delim = "\0"
                j += 1
                continue
            rest = a[j + 1:]
            val = rest if rest else (args[i + 1] if i + 1 < len(args) else "")
            if c == "i":
                on_repl(rest or "{}")
            elif c == "I":
                on_repl(val)
            elif c == "J":
                states[:] = [(val, batch, sized) for _repl, batch, sized in states]
            elif c == "a":
                arg_file = True
            elif c == "d":
                delim = _xargs_delim(val)
            elif c == "n":
                on_n(count(val))
            elif c in "Ll":
                on_l(count(val, None if c == "L" else 1) if (rest or c == "L") else 1)
            elif c == "s":
                on_sized()
            if c in XARGS_OPTIONAL:
                break                            # the rest of the word is its value
            if c in XARGS_VALUE:
                if not rest:
                    step = 2                     # the value is the next word
                break
            raise _Blocked("bash-guard: unrecognized xargs option -%s; write the xargs options out plainly "
                           "(-0 -r -n N -I {} -P N -d D -a FILE -L N ...)." % c)
        i += step
    modes = []
    for repl, batch, sized in states:
        m = (repl, None if repl is not None else (("any", None) if sized else batch))
        if m not in modes:
            modes.append(m)
    return args[i:] or ["echo"], arg_file, delim, modes


def _xargs_delim(v):
    """The input delimiter an xargs/parallel -d value names (a character, or an escape such as \\n, \\t, \\0)."""
    if v.startswith("\\") and len(v) > 1:
        return {"n": "\n", "t": "\t", "0": "\0", "\\": "\\"}.get(v[1], v[1])
    return v[:1] or "\n"


def _parallel_child(args):
    """GNU parallel OPTIONS [command] [::: args | :::: files]: a dict with the candidate command word lists
    ("candidates"), quoted (-q), pipe (--pipe and friends), from_args (arguments from ::: or a file), from_file
    (:::: or -a), moved (--wd), sep (the first separator's index), repl (-I), delim (-0/-d). An option the guard does
    not know may take a value: each later word (up to PARALLEL_MAX_CANDIDATES) may then start the command."""
    sep = next((k for k, a in enumerate(args) if a in PARALLEL_SEPS), len(args))
    r = {"quoted": False, "pipe": False, "from_args": sep < len(args), "from_file": False, "moved": False,
         "sep": sep, "repl": None, "delim": None}
    r["from_file"] = any(a in ("::::", "::::+") for a in args[sep:])
    i, unknown_at = 0, None
    while i < sep:
        a = args[i]
        if a == "--":
            i += 1
            break
        if not a.startswith("-") or a == "-":
            break
        name, eq, val = a.partition("=")
        nxt = args[i + 1] if i + 1 < sep else ""
        if a.startswith("--"):
            if name in ("--pipe", "--pipepart", "--cat", "--fifo"):
                r["pipe"] = True
            elif name == "--quote":
                r["quoted"] = True
            elif name == "--arg-file":
                r["from_args"] = r["from_file"] = True
            elif name in ("--workdir", "--wd"):
                r["moved"] = True
            elif name == "--null":
                r["delim"] = "\0"
            elif name == "--delimiter":
                r["delim"] = _xargs_delim(val if eq else nxt)
            elif name == "--replace":
                r["repl"] = val if eq and val else "{}"
            if name in PARALLEL_LONG_FLAGS or eq:
                i += 1
            elif name in PARALLEL_LONG_VALUE:
                i += 2
            else:
                unknown_at = i if unknown_at is None else unknown_at
                i += 1
            continue
        if a[:2] in PARALLEL_VALUE:
            v = a[2:] if len(a) > 2 else nxt
            if a[:2] == "-a":
                r["from_args"] = r["from_file"] = True
            elif a[:2] == "-I":
                r["repl"] = v
            elif a[:2] == "-d":
                r["delim"] = _xargs_delim(v)
            i += 1 if len(a) > 2 else 2
            continue
        if all(c in PARALLEL_FLAGS for c in a[1:]):
            r["quoted"] = r["quoted"] or "q" in a
            if "0" in a:
                r["delim"] = "\0"
            i += 1
            continue
        unknown_at = i if unknown_at is None else unknown_at
        i += 1
    starts = [i]
    if unknown_at is not None:
        starts += [k for k in range(unknown_at + 1, sep) if not args[k].startswith("-") and k != i]
    if len(starts) > PARALLEL_MAX_CANDIDATES:      # past the cap the command cannot be told: a controlled block
        raise _Budget()
    r["candidates"] = [args[k:sep] for k in starts]
    return r


def _watch_child(args):
    """watch OPTIONS command...: (command words, exec mode). Short options cluster (`-tn 2`, `-n2`, `-xd`); -n, -q
    and -s take a value (attached or the next word), -d only an attached one. Without -x/--exec watch runs `sh -c`
    on the words joined by spaces."""
    i, exec_mode = 0, False
    while i < len(args):
        a = args[i]
        if a == "--":
            i += 1
            break
        if not a.startswith("-") or a == "-":
            break
        if a.startswith("--"):
            name, eq, _v = a.partition("=")
            if name == "--exec":
                exec_mode = True
            i += 2 if name in WATCH_LONG_VALUE and not eq else 1
            continue
        step, j = 1, 1
        while j < len(a):
            c = a[j]
            if c == "x":
                exec_mode = True
            if c in WATCH_SHORT_VALUE:
                if j + 1 >= len(a):
                    step = 2                     # the value is the next word
                break
            if c == "d":
                break                            # -d[permanent]: the rest of the word is its value
            j += 1
        i += step
    return args[i:], exec_mode


def _input_items(feed, delim, lines):
    """The items a spawner reads from its literal input: lines (xargs -I, parallel), the input split at delim, or
    xargs's blank-and-quote splitting; None when the input is not literal or unparsable. More than SPAWN_MAX_ITEMS
    items raise _Budget (never dropped)."""
    if feed is None:
        return []
    text, certain = feed
    if text is None or not certain:
        return None
    if delim is not None:
        items = text.split(delim)
        if items and items[-1] in ("", "\n"):
            items.pop()
    elif lines:
        items = []
        for x in text.split("\n"):
            if not x.strip():
                continue
            x = x.lstrip(" \t")
            items.append(x)
            if any(c in x for c in "'\"\\"):      # xargs strips quotes and backslashes from a line (no -0/-d)
                u = _xargs_unquote(x)
                items.append(UNKNOWN_VALUE if u is None else u)
    else:
        try:
            items = shlex.split(text)
        except ValueError:
            return None
    if len(items) > SPAWN_MAX_ITEMS:            # never drop an item: past the cap the line is not followed (P4)
        raise _Budget()
    return items


def _xargs_unquote(line):
    """A line as GNU xargs passes it without -0/-d: quotes removed, backslashes escaping the next character; None
    when a quote is left open (xargs refuses the input)."""
    out, quote, i = [], "", 0
    while i < len(line):
        c = line[i]
        if quote:
            if c == quote:
                quote = ""
            else:
                out.append(c)
        elif c in "'\"":
            quote = c
        elif c == "\\" and i + 1 < len(line):
            i += 1
            out.append(line[i])
        else:
            out.append(c)
        i += 1
    return None if quote else "".join(out)


def _xargs_batches(items, feed, delim, batch):
    """The item lists of each xargs invocation for literal input: -n N takes N items at a time, -L N takes N input
    lines (a line ending in a blank continues on the next), and "any" (a size limit or an unknown count) may start
    an invocation at any item, so every suffix is judged (each item may come first: the executable or a -c
    script)."""
    kind, n = batch
    if feed is None or feed[0] is None:          # no literal input text: the items are all there is
        return [items] if items else [[]]
    if kind == "n":
        return [items[k:k + n] for k in range(0, len(items), n)] or [[]]
    if kind == "L":
        if delim is not None:
            lines = [[x] for x in items]
        else:
            lines, cur = [], ""
            for ln in feed[0].split("\n"):
                cur += ln + "\n"
                if ln.endswith((" ", "\t")):
                    continue
                try:
                    words = shlex.split(cur)
                except ValueError:
                    return [items[k:] for k in range(len(items))] or [[]]
                cur = ""
                if words:
                    lines.append(words)
            if cur.strip():
                lines.append(shlex.split(cur) if cur.count("'") % 2 == 0 and cur.count('"') % 2 == 0 else [cur])
        return [sum(lines[k:k + n], []) for k in range(0, len(lines), n)] or [[]]
    return [items[k:] for k in range(len(items))] or [[]]


def _fill(words, token, value):
    return [w.replace(token, value) for w in words]


def _spawned(prog, args, feed=None):
    """The commands a spawner runs: a list of (kind, payload, stdin, moved). kind "words" is a command's words,
    "script" is shell text, "stdin" means the spawner's own stdin lines are the commands; stdin is "null" (the
    child reads nothing a shell could take as a script) or "inherit"; moved means an unknown directory.
    Input-derived values (a replacement token, an appended operand, find's {}) are filled in from literal input
    (feed: the spawner's stdin, as stdin_source gives it) and are UNKNOWN_VALUE otherwise."""
    out = []
    if prog == "xargs":
        words, arg_file, delim, modes = _xargs_child(args)
        stdin = "inherit" if arg_file else "null"
        for repl, batch in modes:                # -I with -n/-L: every reading is checked
            items = None if arg_file else _input_items(feed, delim, repl is not None)
            if repl is None and items is not None and batch is not None:
                for b in _xargs_batches(items, feed, delim, batch):
                    out.append(("words", words + b, stdin, False))
            elif repl is not None:
                if repl and any(repl in w for w in words):
                    for v in (items if items is not None else [UNKNOWN_VALUE]):
                        out.append(("words", _fill(words, repl, v), stdin, False))
                else:
                    out.append(("words", words, stdin, False))
            else:
                out.append(("words", words + (items if items is not None else [UNKNOWN_VALUE]), stdin, False))
                if arg_file:                     # an empty -a FILE runs the bare command on the inherited stdin
                    out.append(("words", words, stdin, False))
    elif prog == "find":
        i = 0
        while i < len(args):
            if args[i] in FIND_EXEC:
                j = i + 1
                while j < len(args) and not (args[j] == ";" or (args[j] == "+" and args[j - 1] == "{}")):
                    j += 1
                if j > i + 1:                    # {} is a path find visits: unknown
                    out.append(("words", _fill(args[i + 1:j], "{}", UNKNOWN_VALUE), "inherit",
                                args[i] in ("-execdir", "-okdir")))
                i = j
            i += 1
    elif prog == "parallel":
        r = _parallel_child(args)
        sep, pipe = r["sep"], r["pipe"]
        stdin = "inherit" if pipe or r["from_args"] else "null"
        if r["from_file"]:
            values = None                        # :::: FILE or -a FILE: unknown values
        elif sep < len(args):
            values = [a for a in args[sep + 1:] if a not in PARALLEL_SEPS]
            if len(values) > SPAWN_MAX_ITEMS:    # never drop a job: past the cap the line is not followed (P4)
                raise _Budget()
        else:
            values = _input_items(feed, r["delim"], True)
        for words in r["candidates"]:
            if not words:
                if sep < len(args) and not r["from_file"]:
                    for v in values or [UNKNOWN_VALUE]:          # the ::: arguments are the commands
                        out.append(("script", v, stdin, r["moved"]))
                elif not r["from_args"]:
                    out.append(("stdin", None, stdin, r["moved"]))
                else:
                    out.append(("script", UNKNOWN_VALUE, stdin, r["moved"]))
                continue
            tokens = [r["repl"]] if r["repl"] else []
            has_token = any(PARALLEL_REPLACE_RE.search(w) or any(t in w for t in tokens) for w in words)
            for v in (values if values is not None else [UNKNOWN_VALUE]) if not pipe else [None]:
                if v is None:
                    filled = [words]
                elif has_token:
                    raw = [PARALLEL_REPLACE_RE.sub(lambda m: v, w) for w in words]
                    for t in tokens:
                        raw = _fill(raw, t, v)
                    filled = [raw]
                else:
                    filled = [words + [v]]
                for ws in filled:
                    # parallel joins the words with spaces for its shell (-q quotes them first) and quotes a
                    # replacement value; the raw reading is judged too
                    texts = [" ".join(shlex.quote(w) for w in ws)] + ([] if r["quoted"] else [" ".join(ws)])
                    for text in dict.fromkeys(texts):
                        out.append(("script", text, stdin, r["moved"]))
                if len(out) > SPAWN_MAX_CHILDREN:
                    raise _Budget()
    elif prog == "watch":
        words, exec_mode = _watch_child(args)
        if words:
            out.append(("words", words, "inherit", False) if exec_mode
                       else ("script", " ".join(words), "inherit", False))
    return out


PRINTF_ESCAPES = {"n": "\n", "t": "\t", "\\": "\\", '"': '"', "'": "'"}


def _printf(fmt, args):
    """printf's output for a format that uses only %s, %% and the escapes \\n \\t \\\\ \\" \\' (the format is
    reused while arguments remain, as printf does); None for anything else (other conversions, widths, escapes)."""
    pieces, i = [], 0                            # literal strings and None for each %s
    while i < len(fmt):
        c = fmt[i]
        if c == "%":
            nxt = fmt[i + 1:i + 2]
            if nxt == "%":
                pieces.append("%")
            elif nxt == "s":
                pieces.append(None)
            else:
                return None
            i += 2
        elif c == "\\":
            e = PRINTF_ESCAPES.get(fmt[i + 1:i + 2])
            if e is None:
                return None
            pieces.append(e)
            i += 2
        else:
            pieces.append(c)
            i += 1
    slots = pieces.count(None)
    out, args = [], list(args)
    while True:
        for p in pieces:
            out.append(p if p is not None else (args.pop(0) if args else ""))
        if not slots or not args:
            break
    return "".join(out)


SPAWN_BLOCK = ("bash-guard: xargs, parallel or find runs a command named by input the guard cannot read. Workers "
               "run the commands directly, or feed literal input (echo/printf of literals, ::: values).")
STDIN_BLOCK = ("bash-guard: a shell reads a script from stdin that the guard cannot read (a file, a variable, "
               "another program's output). Workers run the commands directly or with `bash -c '...'`.")


def basename(w):
    b = w.replace("\\", "/").rsplit("/", 1)[-1]
    if os.name == "nt":
        for ext in (".exe", ".cmd", ".bat"):
            if b.lower().endswith(ext):
                b = b[:-len(ext)]
                break
    return b


HOME_VAR = re.compile(r"\$(?:HOME(?![A-Za-z0-9_])|\{HOME\})")


def _expand_raw(raw):
    """A path word as the shell hands it over: $HOME, ~ and, on Windows, the MSYS drive form (`/c/...` -> `C:/...`)."""
    expanded = HOME_VAR.sub(lambda _m: HOME, raw)
    if os.name == "nt":
        m = MSYS_DRIVE_RE.match(expanded)
        if m:
            expanded = f"{m.group(1).upper()}:{m.group(2) or '/'}"
    return os.path.expanduser(expanded)


def resolve_path(raw, cur_cwd):
    """The lexical form of a path word (`..` removed by name, symlinks not followed): the shell's logical `cd` and
    the paths a command names. Git's own directory is physical: see _phys_walk."""
    return os.path.normpath(os.path.join(cur_cwd, _expand_raw(raw)))


# realpath per path, once per process: the hook runs one check() per process, so this is per check there; an
# in-process caller that changes links between checks must clear it. On Windows each realpath opens a handle.
_REALPATHS = {}


# isdir/isfile/exists per path, once per process (as _REALPATHS: the hook runs one check() per process). On Windows
# each answer is a GetFileAttributes call; the same few directories are asked about on every cd and git command.
_FSTAT = {}


def _stat_kind(path):
    """'d' (directory), 'f' (file), 'o' (exists, neither) or '' (missing or unreadable) for path, cached."""
    key = str(path)
    r = _FSTAT.get(key)
    if r is None:
        r = _FSTAT[key] = "d" if os.path.isdir(key) else "f" if os.path.isfile(key) else "o" if os.path.exists(key) else ""
    return r


def _isdir(path):
    return _stat_kind(path) == "d"


def _isfile(path):
    return _stat_kind(path) == "f"


def _exists(path):
    return _stat_kind(path) != ""


def _phys(path):
    """The physical form of an absolute path (os.path.realpath: every symlink and junction followed, `..` applied after
    the symlink before it, as chdir() does), or None when it cannot be established."""
    try:
        path = str(path)
        if os.name == "nt":
            m = MSYS_DRIVE_RE.match(path.replace("\\", "/"))
            if m:
                path = f"{m.group(1).upper()}:{m.group(2) or '/'}"
        r = _REALPATHS.get(path)
        if r is None:
            r = _REALPATHS[path] = os.path.realpath(path)
            _REALPATHS.setdefault(r, r)             # a physical path is its own realpath: later reads are free
        return r
    except (OSError, ValueError, RuntimeError, TypeError):
        return None


def _phys_walk(base, raw, ctx=None):
    """THE resolver for a directory change done by chdir(): git's -C (each one from the last), the work tree and
    repository directory git reads relative to that directory, `cd -P`, env -C and sudo -D. base is the physical
    directory it starts from (None: unknown). Returns the physical path, or None when unknown: an unresolvable word
    (a variable, a glob, ~user), a missing directory named before a `..` in raw (chdir would fail there), or a
    realpath that fails. Never falls back to the lexical form."""
    if raw is None or base is None or _unresolvable(raw, ctx):
        return None
    try:
        expanded = _expand_raw(raw)
        drive, rest = os.path.splitdrive(expanded)
        if rest[:1] in ("/", "\\") or (os.name != "nt" and expanded.startswith("/")):
            prefix, rest = drive + rest[:1], rest[1:]
        elif drive:
            return None                                   # drive-relative (`C:x`): depends on that drive's cwd
        else:
            prefix = base
        named = False
        for part in re.split(r"[\\/]+" if os.name == "nt" else r"/+", rest):
            if part in ("", "."):
                continue
            if part == ".." and named and not _isdir(prefix):
                return None
            named = part != ".."
            prefix = os.path.join(prefix, part)
        return _phys(os.path.join(base, expanded))
    except (OSError, ValueError, RuntimeError, TypeError):
        return None


def is_protected_path(path):
    """Return the protected root string if `path` is protected (or an ancestor of one), else None."""
    for root in PROTECTED:
        if path == root:
            return root
        # Ancestor check: rm -rf ~ / /home/alice / / would wipe a protected root.
        prefix = path if path.endswith(os.sep) else path + os.sep
        if root.startswith(prefix):
            return root
        if path.startswith(root + os.sep):
            rel_parts = os.path.relpath(path, root).split(os.sep)
            if set(rel_parts) & ALWAYS_GENERATED:
                return None
            if rel_parts[-1] in LEAF_GENERATED:
                return None
            return root
    return None


FLOCK_LONG = {"shared": False, "exclusive": False, "unlock": False, "nonblock": False, "nb": False,
              "close": False, "no-fork": False, "verbose": False, "help": False, "version": False,
              "timeout": True, "wait": True, "conflict-exit-code": True, "command": True}


def _flock_command(args):
    """Parse flock's options like getopt (clusters, attached values, unique long prefixes) and return the
    command it runs: the words after FILE, ["sh", "-c", script] for -c, [] for none, or
    ["flock-unparsable"] for an option it cannot resolve, which check() blocks (fail closed)."""
    i = 0
    while i < len(args):
        t = args[i]
        if t == "--":
            i += 1
            break
        if t.startswith("--"):
            name, eq, val = t[2:].partition("=")
            hits = [k for k in FLOCK_LONG if k == name] or [k for k in FLOCK_LONG if k.startswith(name)]
            if len(hits) != 1:
                return ["flock-unparsable"]
            if FLOCK_LONG[hits[0]] and not eq:
                val = args[i + 1] if i + 1 < len(args) else ""
                i += 1
            if hits[0] == "command":
                return ["sh", "-c", val]
            i += 1
            continue
        if t.startswith("-") and len(t) > 1:
            for k, ch in enumerate(t[1:], 1):
                if ch in "wEc":
                    val = t[k + 1:]
                    if not val:
                        val = args[i + 1] if i + 1 < len(args) else ""
                        i += 1
                    if ch == "c":
                        return ["sh", "-c", val]
                    break
                if ch not in "sexunoFvhV":
                    return ["flock-unparsable"]
            i += 1
            continue
        break
    i += 1  # FILE or FD
    rest = args[i:]
    if rest[:1] == ["--"]:
        rest = rest[1:]
    if rest and rest[0] in ("-c", "--command"):
        return ["sh", "-c", rest[1] if len(rest) > 1 else ""]
    if rest and rest[0].startswith("--command="):
        return ["sh", "-c", rest[0].split("=", 1)[1]]
    return rest


ASSIGN_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)=(.*)$", re.S)


def _unresolvable(raw, ctx=None):
    """True when a path word depends on something the guard cannot know (a variable other than HOME, matched as a
    whole name; a substitution, a glob, a brace expansion, ~user; $HOME or ~ once the command line changed HOME)."""
    home_changed = ctx is not None and ("HOME" in ctx.env or "HOME" in ctx.vars or ctx.cleared)
    s = raw if home_changed else HOME_VAR.sub("", raw)
    return ("$" in s or "`" in s or any(c in s for c in "*?[{")
            or (raw.startswith("~") and (home_changed or (raw != "~" and not raw.startswith("~/")))))


class _Ctx:
    """What a command will see: its working directory (and whether the guard knows it for sure) and the
    environment changes made on the way to it (None marks an unset variable; cleared: env -i and the like).
    vars holds the shell's own variables that are not exported (a command does not see them) and marked the names
    `export NAME` flagged before they had a value on every path (maybe: on some paths only; an assignment to such a
    name reaches the environment only possibly, so its value there is unknown). allexport: `set -a` is on (True, False, or "maybe").
    """

    def __init__(self, cwd, env=None, cleared=False, known=True):
        self.cwd, self.env, self.cleared, self.known = cwd, dict(env or {}), cleared, known
        self.alts = frozenset()                  # other directories the shell may be in (after an unsure branch)
        self.rel_moves = 0                       # relative directory changes so far (a loop may repeat them)
        self.dirs, self.oldpwd = [], None
        self.vars, self.marked, self.maybe, self.allexport = {}, set(), set(), False
        # for pathspecs: the directories a git command's whole tree is rooted at (its directory after -C and its
        # work tree, from _GitCmd), and whether they are known; None: just cwd
        self.git_cmd = None

    def copy(self):
        c = _Ctx(self.cwd, self.env, self.cleared, self.known)
        c.dirs, c.oldpwd, c.alts, c.rel_moves = list(self.dirs), self.oldpwd, self.alts, self.rel_moves
        c.vars, c.marked, c.maybe, c.allexport = dict(self.vars), set(self.marked), set(self.maybe), self.allexport
        c.git_cmd = self.git_cmd
        return c

    def assign(self, name, value):
        """NAME=value as a command of its own: it reaches the environment only when NAME is already exported (or
        `set -a` is on); when that holds on some paths only, the environment's value becomes unknown."""
        if name in self.maybe or (self.allexport == "maybe" and name not in self.marked):
            self.env[name] = UNKNOWN_VALUE      # exported on some paths only: the environment's value is unknown
            self.vars[name] = value
        elif name in self.marked or self.get(name) is not None or self.allexport is True:
            self.env[name] = value
            self.vars.pop(name, None)
        elif self.allexport:
            self.env[name] = UNKNOWN_VALUE
            self.vars[name] = value
        else:
            self.vars[name] = value

    def export(self, name, value=None):
        if value is not None:
            self.env[name] = value
        elif name in self.vars:
            self.env[name] = self.vars[name]
        elif self.get(name) is None:
            self.marked.add(name)
        self.vars.pop(name, None)
        self.maybe.discard(name)

    def unexport(self, name):
        value = self.get(name)
        if value is not None:
            self.vars[name] = value
        self.env[name] = None
        self.marked.discard(name)
        self.maybe.discard(name)

    def get(self, name):
        if name in self.env:
            return self.env[name]
        return None if self.cleared else os.environ.get(name)

    def set(self, name, value):
        self.env[name] = value

    def unset(self, name):
        self.env[name] = None
        self.vars.pop(name, None)
        self.marked.discard(name)
        self.maybe.discard(name)

    def clear(self):
        self.env, self.cleared = {}, True

    def certain(self):
        """The directory is one known value (not unknown, not one of several)."""
        return self.known and not self.alts

    def chdir(self, raw, physical=False, fallback=True):
        """cd to raw: an absolute path settles the directory whatever came before; a relative one moves every
        possible directory along (and stays unknown from an unknown base). The shell's `cd` is logical (`..` by
        name); physical=True is a chdir() (cd -P, env -C, sudo -D): resolved by _phys_walk, unknown when it cannot
        be, never the lexical form alone (on Windows the lexical form stays an alternative: see _dir_forms)."""
        if physical:
            if raw is not None and _abs_raw(raw):
                base = os.sep                     # an absolute word does not depend on where it starts
            else:
                base = _phys(self.cwd) if self.certain() else None
            self.chdir(raw, fallback=False)       # the logical bookkeeping (unknown, CDPATH) first
            if self.known:
                p = _phys_walk(base, raw, self)
                if p is None or self.alts:
                    self.known, self.alts = False, frozenset()
                else:
                    lex, self.cwd = self.cwd, p
                    if os.name == "nt" and _lex_keys(lex)[0] != _lex_keys(p)[0]:
                        self.alts = frozenset({lex})   # Windows may keep the logical path (see _dir_forms)
            return
        if raw is None or _unresolvable(raw, self):
            self.known, self.alts = False, frozenset()
            if raw is not None:
                self.cwd = resolve_path(raw, self.cwd)
            return
        if _abs_raw(raw):
            self._land([self._logical(raw, self.cwd, fallback)])
            return
        if self.get("CDPATH") or "CDPATH" in self.vars:   # a relative cd may land in any CDPATH entry
            self.known, self.alts = False, frozenset()
            self.cwd = resolve_path(raw, self.cwd)
            return
        if self.known:
            self._land([self._logical(raw, d, fallback) for d in [self.cwd] + sorted(self.alts)])
        else:
            self.cwd = resolve_path(raw, self.cwd)  # from an unknown directory: still unknown
        self.rel_moves += 1

    def _logical(self, raw, base, fallback=True):
        """Where bash's logical cd to raw from base may land: the lexical destination; when that is not an existing
        directory, bash retries chdir() on the word as given, which the kernel resolves physically, so the
        physical destination too (None when it cannot be established). A cd that fails altogether leaves the
        directory as it was (the caller merges that path)."""
        lex = resolve_path(raw, base)
        if not fallback or _isdir(lex):
            return [lex]
        p = _phys_walk(os.sep if _abs_raw(raw) else _phys(base), raw, self)
        if p is None:
            return None
        return [lex] if _lex_keys(p)[0] == _lex_keys(lex)[0] else [lex, p]

    def _land(self, dests):
        """Set the directory to every possible destination (the first is the primary); unknown when one is unknown
        or there are more than MAX_ALTS."""
        if any(d is None for d in dests):
            self.known, self.alts = False, frozenset()
            return
        flat = list(dict.fromkeys(x for d in dests for x in d))
        if len(flat) > MAX_ALTS:
            self.known, self.alts = False, frozenset()
            self.cwd = flat[0]
            return
        self.cwd, self.alts, self.known = flat[0], frozenset(flat[1:]), True


MAX_ALTS = 8


def _each_dir(ctx):
    """ctx itself, or one copy per directory it may be in (cwd and every alternative), each certain."""
    if not ctx.alts:
        return [ctx]
    out = []
    for d in [ctx.cwd] + sorted(ctx.alts):
        c = ctx.copy()
        c.cwd, c.alts = d, frozenset()
        out.append(c)
    return out


def _abs_raw(raw):
    """A path word that names the same place from any directory: /..., ~ or ~/..., $HOME/..., C:\\... or C:/..."""
    return (raw.startswith(("/", "~")) or bool(HOME_VAR.match(raw)) or bool(re.match(r"^[A-Za-z]:[\\/]", raw))
            or (os.name == "nt" and raw.startswith("\\")))


def _merge(a, b):
    """The shell state after one of two possible paths (a branch that may or may not have run): the directory
    becomes the set of both (up to MAX_ALTS, beyond that unknown); any other difference becomes unknown (a
    variable, the directory stack)."""
    m = b.copy()
    m.known = a.known and b.known
    m.rel_moves = max(a.rel_moves, b.rel_moves)
    poss = {a.cwd, b.cwd} | a.alts | b.alts
    m.alts = frozenset(poss - {m.cwd})
    if len(poss) > MAX_ALTS:
        m.known, m.alts = False, frozenset()
    names = set(a.env) | set(b.env)
    if a.cleared != b.cleared:                  # one path cleared the environment: compare every inherited name
        names |= set(os.environ)
        m.cleared = False
        for k in names:
            m.env[k] = a.get(k) if a.get(k) == b.get(k) else UNKNOWN_VALUE
    presence = set()
    for k in names:
        if a.get(k) != b.get(k):
            m.env[k] = UNKNOWN_VALUE
            if (a.get(k) is None) != (b.get(k) is None):
                presence.add(k)                 # exported on one path only: export status is uncertain too
    for k in set(a.vars) | set(b.vars):
        if a.vars.get(k) != b.vars.get(k):
            m.vars[k] = UNKNOWN_VALUE
    m.marked = a.marked & b.marked              # exported on every path; on some only: maybe
    m.maybe = (a.marked ^ b.marked) | a.maybe | b.maybe | presence
    m.allexport = a.allexport if a.allexport == b.allexport else "maybe"
    if a.dirs != b.dirs:
        m.dirs = []
        m.known = m.known and not (a.dirs or b.dirs)
    if a.oldpwd != b.oldpwd:
        m.oldpwd = None
    return m


ENV_LONG = {"ignore-environment": False, "null": False, "unset": True, "chdir": True, "split-string": True,
            "argv0": True, "default-signal": False, "ignore-signal": False, "block-signal": False,
            "list-signal-handling": False, "debug": False, "help": False, "version": False}


ENV_S_ESCAPES = {"f": "\f", "n": "\n", "r": "\r", "t": "\t", "v": "\v", "#": "#", "$": "$", '"': '"', "'": "'",
                 "\\": "\\"}


def _env_split(s, ctx):
    """Split an env -S/--split-string value like GNU env does: blanks and \\_ separate arguments (inside double
    quotes \\_ is a space), single quotes keep everything but \\\\ and \\', double quotes and bare text take the
    escapes \\f \\n \\r \\t \\v \\# \\$ \\" \\' \\\\, a # starting an argument comments out
    the rest and \\c ends the string. Raises ValueError where env would refuse the string."""
    args, cur, have, q, i, n = [], [], False, None, 0, len(s)

    def cut():
        if have:
            args.append("".join(cur))
        return [], False
    while i < n:
        c = s[i]
        if q is None and c in " \t\n\r\f\v":
            cur, have = cut()
            i += 1
        elif q is None and c == "#" and not have:
            break
        elif c == "'" and q != '"':
            q, have, i = (None if q == "'" else "'"), True, i + 1
        elif c == '"' and q != "'":
            q, have, i = (None if q == '"' else '"'), True, i + 1
        elif c == "\\":
            if i + 1 >= n:
                raise ValueError("trailing backslash")
            e, i = s[i + 1], i + 2
            if q == "'":
                cur.append(e if e in "\\'" else "\\" + e)
            elif e == "_":
                if q == '"':
                    cur.append(" ")
                else:
                    cur, have = cut()
            elif e == "c":
                if q:
                    raise ValueError("\\c inside quotes")
                break
            elif e in ENV_S_ESCAPES:
                cur.append(ENV_S_ESCAPES[e])
                have = True
            else:
                raise ValueError("invalid escape")
        elif c == "$" and q != "'":
            raise ValueError("expansion")        # callers refuse `$` before splitting; never emulate it
        else:
            cur.append(c)
            have, i = True, i + 1
    if q:
        raise ValueError("unterminated quote")
    cut()
    return args


def _env_args(words, i, ctx):
    """Parse env's options from words[i] like env does (clusters, attached values, unique long prefixes) and apply
    them to ctx. Returns (words, index of the first operand); -S/--split-string splices its split value in, so
    the options inside it (-u NAME, -C DIR, -i, nested -S) count as env's own."""
    while i < len(words):
        t = words[i]
        if t == "--":
            return words, i + 1
        if t == "-":
            ctx.clear()
            i += 1
            continue
        opt, val, nxt = None, None, i + 1
        if t.startswith("--"):
            name, eq, v = t[2:].partition("=")
            hits = [k for k in ENV_LONG if k == name] or [k for k in ENV_LONG if k.startswith(name)]
            if len(hits) != 1:
                i += 1
                continue
            opt = {"ignore-environment": "i", "unset": "u", "chdir": "C", "split-string": "S"}.get(hits[0])
            if ENV_LONG[hits[0]]:
                val = v if eq else (words[i + 1] if i + 1 < len(words) else "")
                nxt = i + 1 if eq else i + 2
        elif t.startswith("-") and len(t) > 1:
            for k, ch in enumerate(t[1:], 1):
                if ch in "uCSaP":          # value options (P: BSD env's search path)
                    opt, val = ch, t[k + 1:]
                    if not val:
                        val = words[i + 1] if i + 1 < len(words) else ""
                        nxt = i + 2
                    break
                if ch == "i":
                    ctx.clear()
        else:
            return words, i
        if opt == "i":
            ctx.clear()
        elif opt == "u":
            ctx.unset(val)
        elif opt == "C":
            ctx.chdir(val, physical=True)               # chdir(): physical
        elif opt == "S":
            if "$" in val or "\\c" in val:   # ${NAME} expansion and \c: what runs depends on more than the text
                return ["env-split-unparsable"], 0
            try:
                split = _env_split(val, ctx)
            except ValueError:            # env would reject it too; check the text as a script all the same
                return ["sh", "-c", " ".join([val] + [shlex.quote(w) for w in words[nxt:]])], 0
            return _env_args(split + words[nxt:], 0, ctx)
        i = nxt
    return words, i


def _unwrap(words, ctx=None):
    """Drop leading env assignments, shell keywords, and wrapper commands (sudo, env, timeout, ...). Their effect
    on the command's environment and working directory goes into ctx (a _Ctx) when one is given."""
    ctx = ctx if ctx is not None else _Ctx(HOME)
    i = 0
    while i < len(words):
        w = words[i]
        wb = basename(w)
        if w in SHELL_LEAD_KEYWORDS:
            i += 1
        elif ASSIGN_RE.match(w):
            m = ASSIGN_RE.match(w)
            ctx.set(m.group(1), m.group(2))
            i += 1
        elif wb == "flock":
            words, i = _flock_command(words[i + 1:]), 0
        elif wb == "env":
            words, i = _env_args(words, i + 1, ctx)
        elif wb in WRAPPERS:
            val_opts = WRAPPERS[wb]
            keep_env, keep_names = False, None
            i += 1
            # Skip the wrapper's own flags (including value-taking ones like sudo -u root / timeout -s KILL)
            while i < len(words):
                t = words[i]
                if t == "--":
                    i += 1
                    break
                if wb in WRAPPER_POSITIONALS and t in WRAPPER_POSITIONALS[wb]:
                    return []
                if wb == "command" and t.startswith("-") and ("v" in t or "V" in t):
                    return []                     # command -v/-V looks a name up and runs nothing
                if wb == "sudo" and t in ("-E", "--preserve-env"):
                    keep_env = True
                elif wb == "sudo" and t.startswith("--preserve-env="):
                    keep_names = (keep_names or set()) | set(filter(None, t.split("=", 1)[1].split(",")))
                if wb == "sudo" and t.startswith("--chdir="):
                    ctx.chdir(t.split("=", 1)[1], physical=True)
                if wb == "exec" and t.startswith("-") and "c" in t[1:]:
                    ctx.clear()                   # exec -c runs the command with an empty environment
                if t in val_opts:
                    if wb == "sudo" and t in ("-D", "--chdir"):
                        ctx.chdir(words[i + 1] if i + 1 < len(words) else None, physical=True)
                    i += 2
                elif t.startswith("-") or (wb == "timeout" and re.match(r"^\d+(\.\d+)?[smhd]?$", t)):
                    i += 1
                elif wb in WRAPPER_POSITIONALS:
                    i += 1  # the mask, CPU list or priority; the command follows
                    break
                else:
                    break
            if wb == "sudo" and not keep_env:
                kept = {n: ctx.get(n) for n in keep_names or ()}
                ctx.clear()                       # sudo resets the environment (env_reset) unless told otherwise
                for n, v in kept.items():         # --preserve-env=LIST keeps only the names it lists
                    if v is not None:
                        ctx.set(n, v)
        else:
            break
    return words[i:]


def _strip_wrappers(words):
    """Drop leading env assignments, shell keywords, and wrapper commands (sudo, env, timeout, ...)."""
    return _unwrap(words)


# Package-manager and runner options that move the command to another directory.
PM_CWD_OPTS = {"-C", "--dir", "--cwd", "--prefix"}
PM_UNKNOWN_CWD_OPTS = {"--filter", "-F", "--workspace", "-w"}


def _pm_dir_opts(args, j, ctx):
    """Apply a runner's/package manager's directory option at args[j] to ctx."""
    a = args[j]
    name, eq, val = a.partition("=")
    if name in PM_CWD_OPTS:
        ctx.chdir(val if eq else (args[j + 1] if j + 1 < len(args) else None))
    elif name in PM_UNKNOWN_CWD_OPTS:
        ctx.known = False                         # a workspace package's directory


def real_command(words, ctx=None):
    """Drop env assignments, wrappers, and runners/pm-exec repeatedly; return (program, args). Their effect on the
    environment and directory goes into ctx when one is given."""
    ctx = ctx if ctx is not None else _Ctx(HOME)
    rest = list(words)
    for _ in range(6):
        rest = _unwrap(rest, ctx)
        if not rest:
            return None, []
        prog = basename(rest[0])
        args = rest[1:]
        unwrapped = None
        if prog in RUNNERS and args:
            j = 0
            while j < len(args) and args[j].startswith("-") and args[j] != "--":
                _pm_dir_opts(args, j, ctx)
                if args[j] in RUNNER_VALUE_OPTS:
                    j += 1
                j += 1
            if j < len(args) and args[j] == "--":
                j += 1
            if j < len(args):
                unwrapped = args[j:]
        elif prog in {"pnpm", "npm", "bun", "yarn"}:
            j = 0
            while j < len(args) and args[j].startswith("-") and args[j] != "--":
                _pm_dir_opts(args, j, ctx)
                if args[j] in PM_VALUE_OPTS or (prog == "npm" and args[j] == "-w"):
                    j += 1
                j += 1
            if j + 1 < len(args) and args[j] in {"exec", "dlx", "x"}:
                j += 2 if args[j + 1] == "--" else 1
                if j < len(args):
                    unwrapped = args[j:]
            elif prog in {"pnpm", "yarn"} and j < len(args) and basename(args[j]) in PNPM_BINS:
                unwrapped = args[j:]
        if unwrapped is not None:
            rest = unwrapped
            continue
        return prog, args
    rest = _unwrap(rest, ctx)
    if not rest:
        return None, []
    return basename(rest[0]), rest[1:]


def vitest_limited(ctx, args, turbo=False):
    """vitest (directly or through turbo/pm scripts) runs with a worker limit of 1.

    Vitest 5 reads VITEST_MAX_WORKERS over its config; turbo passes it on only
    because the monorepo's turbo.json lists it in globalPassThroughEnv. On the
    server ~/.claude/settings.json "env" sets it to 1 for every Claude command.
    ctx is the command's environment, computed in order (assignments, env -i/-u, sudo, export, unset), so a
    limit that was cleared on the way does not count and one restored afterwards does.
    """
    if turbo:  # turbo hands only the arguments after `--` to the task
        args = args[args.index("--") + 1:] if "--" in args else []
    cli = None
    for idx, a in enumerate(args):
        if a in ("--no-file-parallelism", "--fileParallelism=false"):
            return True
        if a.startswith("--maxWorkers="):
            cli = a.split("=", 1)[1]
        elif a == "--maxWorkers" and idx + 1 < len(args):
            cli = args[idx + 1]
    if cli is not None:                        # the command line overrides the environment; the last one counts
        return cli == "1"
    return ctx.get("VITEST_MAX_WORKERS") == "1"


def turbo_runs_tests(args):
    """turbo run test / turbo test / turbo run pkg#test (task names before `--`)."""
    args = args[:args.index("--")] if "--" in args else args
    plain = [a for a in args if not a.startswith("-")]
    if plain and plain[0] == "run":
        plain = plain[1:]
    return any(t == "test" or t.endswith("#test") for t in plain)


def pm_runs_test_script(prog, args):
    """pnpm/npm/bun/yarn test | check."""
    if prog not in {"pnpm", "npm", "bun", "yarn"}:
        return False
    j = 0
    while j < len(args) and args[j].startswith("-") and args[j] != "--":
        if args[j] in PM_VALUE_OPTS or (prog == "npm" and args[j] == "-w"):
            j += 1
        j += 1
    if j < len(args) and args[j] == "run":
        j += 1
    return j < len(args) and args[j] in PM_TEST_SCRIPTS


def node_runs_vitest(prog, args):
    """node ... node_modules/vitest/vitest.mjs run ..."""
    if prog != "node":
        return False
    return any(basename(a) in {"vitest.mjs", "vitest.js"} or a.endswith("/vitest/vitest.mjs") for a in args)


def free_gb():
    try:
        with open("/proc/meminfo") as f:
            for line in f:
                if line.startswith("MemAvailable:"):
                    return int(line.split()[1]) / 1024 / 1024
    except OSError:
        pass
    return None


def _skip_pm_opts(pm, args, j):
    """Advance past PM options starting at j, stopping at the first positional arg."""
    short_val = PM_SHORT_VALUE_OPTS.get(pm, set())
    while j < len(args) and args[j].startswith("-"):
        opt = args[j]
        if "=" not in opt and (opt in PM_REGISTRY_VALUE_OPTS or opt in short_val):
            j += 2
        else:
            j += 1
    return j


def pm_registry_cmd(pm, args):
    """True if npm/pnpm/yarn/bun runs publish, unpublish, or deprecate before `--`."""
    if "--" in args:
        args = args[:args.index("--")]
    j = _skip_pm_opts(pm, args, 0)
    if j >= len(args):
        return False
    sub = args[j]
    if pm == "yarn":
        if sub == "workspace":
            j = _skip_pm_opts(pm, args, j + 2)
            if j >= len(args):
                return False
            sub = args[j]
        elif sub == "workspaces":
            j = _skip_pm_opts(pm, args, j + 1)
            if j >= len(args):
                return False
            if args[j] == "foreach":
                j = _skip_pm_opts(pm, args, j + 1)
                if j >= len(args):
                    return False
                sub = args[j]
            elif args[j] == "run":
                j = _skip_pm_opts(pm, args, j + 1)
                return j < len(args) and args[j] in PM_REGISTRY_SUBCMDS
            else:
                return False
        if sub == "npm":
            pm = "npm"
            j = _skip_pm_opts(pm, args, j + 1)
            if j >= len(args):
                return False
            sub = args[j]
    if pm == "pnpm" and sub in {"recursive", "m", "multi"}:
        j = _skip_pm_opts(pm, args, j + 1)
        if j >= len(args):
            return False
        sub = args[j]
    if sub in PM_REGISTRY_SUBCMDS:
        return True
    if sub in {"run", "run-script"}:
        j = _skip_pm_opts(pm, args, j + 1)
        return j < len(args) and args[j] in PM_REGISTRY_SUBCMDS
    return False


def _pg_restore_clean(args):
    """True if pg_restore has --clean or short -c (excluding -Fc / -F c format flags)."""
    skip_next = False
    for a in args:
        if skip_next:
            skip_next = False
            continue
        if a == "--":
            break
        if a == "--clean":
            return True
        if a == "-F":
            skip_next = True
            continue
        if a.startswith("-F"):
            continue
        if a.startswith("-") and not a.startswith("--") and "c" in a[1:]:
            return True
    return False


LACK_UPDATE_ASK = "lack update --apply replaces the engine with the public template's version; only the owner approves it"
LACK_APPROVE_ASK = "lack approve merges remote changes to rules, skills or engine code; only the owner approves it"
LACK_SCRIPTS = {"lack", "lack.py"}
LACK_INTERPRETERS = {"sh", "bash", "dash", "zsh", "ksh", "python", "python3", "py"}


def _inline_code_mentions(args, text):
    """True when the interpreter runs inline code (`-c CODE`) that contains `text`. The word as an argument of
    `-m unittest -k approve_remote`, a script or a test runner does not count."""
    i = 0
    while i < len(args):
        a = args[i]
        if a.startswith("-") and not a.startswith("--") and a.endswith("c") and len(a) > 1 and a[1:].isalpha():
            return any(text in x for x in args[i + 1:])
        if a in {"-W", "-X"}:
            i += 2
            continue
        if a == "-m" or not a.startswith("-"):
            return False
        i += 1
    return False


def runs_lack_approve(prog, args):
    """`lack approve ...`, `lack.py approve ...`, or `sh|bash|python3 <path>/lack[.py] approve ...`."""
    if prog in LACK_SCRIPTS:
        rest = args
    elif prog in LACK_INTERPRETERS or re.match(r"^python3?\.\d+$", prog):
        if prog.startswith("py") and _inline_code_mentions(args, "approve_remote"):
            return True
        idx = [i for i, a in enumerate(args) if basename(a) in LACK_SCRIPTS]
        if not idx:
            return False
        rest = args[idx[0] + 1:]
    else:
        return False
    plain = [a for a in rest if not a.startswith("-")]
    if bool(plain) and plain[0] == "update" and any(a == "--apply" or a.startswith("--apply=") for a in rest):
        return "update"
    return bool(plain) and plain[0] == "approve"


BRAIN = os.path.normpath(os.path.join(HOME, "lack"))
BRAIN_MERGE_SUBCMDS = {"merge", "pull", "rebase", "cherry-pick"}
BRAIN_MERGE_EXEMPT = {"--abort", "--continue", "--skip", "--quit"}     # they end or resume a merge, bring nothing in
BRAIN_REMOTE_SUBCMDS = {"checkout", "restore", "switch", "reset", "branch", "update-ref"}
BRAIN_REMOTE_ASK = ("git checkout/restore/switch/reset/branch -f/update-ref with origin/ or FETCH_HEAD in the brain "
                    "brings remote content in without the approval gate; lack sync does that. "
                    "Approve only the exact command a lack sync message gave")
BRAIN_MERGE_ASK = ("git merge/pull in the brain skips the approval gate; lack sync does merges. "
                   "Approve only the exact command a lack sync conflict message gave")
# Asks that stay on in auto mode: the brain's approval gates and npm publish. In auto mode every other ask
# is left to Claude Code's own auto-mode classifier (owner's call, 2026-12-04: the prompts broke auto runs).
GATE_ASKS = {REGISTRY_ASK, LACK_UPDATE_ASK, LACK_APPROVE_ASK, BRAIN_REMOTE_ASK, BRAIN_MERGE_ASK}


def _brain_key(path):
    """Comparison form of a path for in_brain.

    On Windows the hook's cwd can be a native path (`C:\\Users\\x\\lack`, any case, either slash) or an MSYS
    path (`/c/Users/x/lack`), while BRAIN is a normalised native path; compare them as lower-case forward-slash
    strings with the drive form of MSYS paths. Elsewhere the path is returned unchanged.
    """
    if os.name != "nt":
        return path
    key = str(path)
    r = _BRAINKEYS.get(key)
    if r is None:
        p = key.replace("\\", "/")
        m = MSYS_DRIVE_RE.match(p)
        if m:
            p = f"{m.group(1)}:{m.group(2) or '/'}"
        p = posixpath.normpath(p)
        if _exists(p):                         # expands 8.3 short names (RUNNER~1) when the path is real
            p = os.path.realpath(p).replace("\\", "/")
        r = _BRAINKEYS[key] = p.lower()
    return r


_BRAINKEYS = {}                 # nt _brain_key per path, once per process (as _REALPATHS: one check() per process)


def _get_long_path(path):
    """nt: GetLongPathNameW(path) (8.3 short names expanded; reparse points are not followed), or None."""
    try:
        import ctypes
        fn = ctypes.windll.kernel32.GetLongPathNameW
        buf = ctypes.create_unicode_buffer(32768)
        n = fn(str(path), buf, 32768)
        return buf.value if 0 < n < 32768 else None
    except Exception:  # noqa: BLE001
        return None


def _lex_keys(path):
    """Identity of a directory FORM, never following links (unlike _brain_key, which resolves for containment):
    the keys it compares as. POSIX: (normpath,). nt: MSYS drive mapped, forward slashes, normpath, 8.3 short names
    expanded on the longest existing prefix (GetLongPathNameW does not follow links), lower case; when the
    expansion fails or changes the path, the unexpanded key is kept too (fail closed: more matches)."""
    if os.name != "nt":
        return (os.path.normpath(str(path)),)
    r = _LEXKEYS.get(path)
    if r is None:
        r = _LEXKEYS[path] = _nt_lex_keys(path)
    return r


_LEXKEYS = {}                   # _lex_keys per path, once per process (as _REALPATHS: one check() per process)


def _nt_lex_keys(path):
    p = str(path).replace("\\", "/")
    m = MSYS_DRIVE_RE.match(p)
    if m:
        p = f"{m.group(1)}:{m.group(2) or '/'}"
    p = posixpath.normpath(p)
    raw = p.lower()
    long = None
    try:
        head, tail = p, ""
        for _ in range(256):
            if _exists(head):
                lp = _get_long_path(head.replace("/", "\\"))
                if lp:
                    long = posixpath.normpath(lp.replace("\\", "/") + ("/" + tail if tail else ""))
                break
            up = posixpath.dirname(head)
            if up == head:
                break
            tail = posixpath.basename(head) + ("/" + tail if tail else "")
            head = up
    except Exception:  # noqa: BLE001
        long = None
    if long is None or long.lower() == raw:
        return (raw,)
    return (long.lower(), raw)


def _lex_under(f, r):
    """r equals f or lies under it (keys from _lex_keys or _brain_key)."""
    return r == f or r.startswith(f.rstrip("/\\") + "/")


def in_brain(path):
    """True if `path` is the brain repo (~/lack) or inside it."""
    p, b = _brain_key(path), _brain_key(BRAIN)
    if os.name == "nt":
        return p == b or p.startswith(b.rstrip("/") + "/")
    return p == b or p.startswith(b + os.sep)


def _lack_subcommand(prog, args):
    """Return the first plain subcommand of a `lack` / `lack.py` invocation, or None."""
    if prog in LACK_SCRIPTS:
        rest = args
    elif prog in LACK_INTERPRETERS or re.match(r"^python3?\.\d+$", prog):
        idx = [i for i, a in enumerate(args) if basename(a) in LACK_SCRIPTS]
        if not idx:
            return None
        rest = args[idx[0] + 1:]
    else:
        return None
    plain = [a for a in rest if not a.startswith("-")]
    return plain[0] if plain else None


# git's own commands: exactly `git --list-cmds=builtins` of git 2.43. An alias with one of these names is ignored by
# git (`-c alias.push=status push` still pushes); any other name may be an alias.
GIT_BUILTINS = frozenset((
    "add", "am", "annotate", "apply", "archive", "bisect", "blame", "branch", "bugreport", "bundle", "cat-file",
    "check-attr", "check-ignore", "check-mailmap", "check-ref-format", "checkout", "checkout--worker",
    "checkout-index", "cherry", "cherry-pick", "clean", "clone", "column", "commit", "commit-graph", "commit-tree",
    "config", "count-objects", "credential", "credential-cache", "credential-cache--daemon", "credential-store",
    "describe", "diagnose", "diff", "diff-files", "diff-index", "diff-tree", "difftool", "fast-export",
    "fast-import", "fetch", "fetch-pack", "fmt-merge-msg", "for-each-ref", "for-each-repo", "format-patch", "fsck",
    "fsck-objects", "fsmonitor--daemon", "gc", "get-tar-commit-id", "grep", "hash-object", "help", "hook",
    "index-pack", "init", "init-db", "interpret-trailers", "log", "ls-files", "ls-remote", "ls-tree", "mailinfo",
    "mailsplit", "maintenance", "merge", "merge-base", "merge-file", "merge-index", "merge-ours", "merge-recursive",
    "merge-recursive-ours", "merge-recursive-theirs", "merge-subtree", "merge-tree", "mktag", "mktree",
    "multi-pack-index", "mv", "name-rev", "notes", "pack-objects", "pack-redundant", "pack-refs", "patch-id",
    "pickaxe", "prune", "prune-packed", "pull", "push", "range-diff", "read-tree", "rebase", "receive-pack",
    "reflog", "remote", "remote-ext", "remote-fd", "repack", "replace", "rerere", "reset", "restore", "rev-list",
    "rev-parse", "revert", "rm", "send-pack", "shortlog", "show", "show-branch", "show-index", "show-ref",
    "sparse-checkout", "stage", "stash", "status", "stripspace", "submodule--helper", "switch", "symbolic-ref",
    "tag", "unpack-file", "unpack-objects", "update-index", "update-ref", "update-server-info", "upload-archive",
    "upload-archive--writer", "upload-pack", "var", "verify-commit", "verify-pack", "verify-tag", "version",
    "whatchanged", "worktree", "write-tree",
))

# git's global options that take the next word as their value.
GIT_VALUE_OPTS = {"-c", "--config-env", "--namespace", "--super-prefix", "--list-cmds", "--attr-source", "--exec-path"}
GIT_ALIAS_MAX = 10
# Configuration keys that can define an alias (directly or by including another file).
ALIAS_KEY_RE = re.compile(r"^(alias\.|include\.|includeif\.)", re.I)


def _env_defines_alias(ctx):
    """True when the environment may hand git an alias: GIT_CONFIG_PARAMETERS naming alias/include keys,
    GIT_CONFIG_COUNT with such a key (or one the guard cannot read)."""
    params = ctx.get("GIT_CONFIG_PARAMETERS")
    if params is not None and (params == UNKNOWN_VALUE or "$" in params or "`" in params
                               or re.search(r"(?i)(^|['\s])(alias|include|includeif)\.", params)):
        return True
    count = ctx.get("GIT_CONFIG_COUNT")
    if count is None:
        return False
    if not re.fullmatch(r"[0-9]{1,3}", count) or int(count) > 100:
        return True                              # huge, signed or not a number: an alias may hide in it
    for n in range(int(count)):
        key = ctx.get(f"GIT_CONFIG_KEY_{n}")
        if key is None or "$" in key or "`" in key or ALIAS_KEY_RE.match(key):
            return True
    return False


MAX_GIT_FORMS = 8


def _dir_forms(bases, raw, ctx):
    """Every directory a chdir to raw can land in from any of bases, or None when one is unknown (or there are more
    than MAX_GIT_FORMS). POSIX: the physical one (_phys_walk). Windows also counts the lexical one: Win32 path
    handling and the MSYS runtime collapse `..` by name before anything is opened, and a current directory keeps the
    link path it was given, so a later relative step starts from the link, not its target. Both count (fail closed)."""
    out, seen = [], set()
    for b in bases:
        p = _phys_walk(b, raw, ctx)
        if p is None:
            return None
        for c in (p, os.path.normpath(os.path.join(b, _expand_raw(raw)))) if os.name == "nt" else (p,):
            k = _lex_keys(c)[0]                 # never _brain_key: it follows the link and merges the forms
            if k not in seen:
                seen.add(k)
                out.append(c)
    return out if len(out) <= MAX_GIT_FORMS else None


class _GitDirs:
    """git's directory after its -C words: THE resolver's one result for a git command, computed only when read
    (forms()) and then kept. forms() is the list of directories git may be in, physical one first, or None when
    unknown. POSIX: [realpath(cwd) walked through each -C by _phys_walk]. Windows: also the lexical chain from the
    shell's logical cwd and each step's forms (see _dir_forms). An absolute -C after an unknown one starts afresh."""

    def __init__(self, ctx, steps):
        self.ctx, self.steps, self._forms = ctx, tuple(steps), False

    def forms(self):
        if self._forms is False:
            ctx, f = self.ctx, None
            if ctx.cwd and ctx.known:                # every directory the context may be in (cwd and alternatives)
                f, seen = [], set()
                for d in [ctx.cwd] + sorted(ctx.alts):
                    p = _phys(d)
                    if p is None:
                        f = None
                        break
                    cands = [p]
                    if os.name == "nt":
                        m = MSYS_DRIVE_RE.match(str(d).replace("\\", "/"))
                        cands.append(os.path.normpath(f"{m.group(1).upper()}:{m.group(2) or '/'}" if m else d))
                    for c in cands:
                        k = _lex_keys(c)[0]
                        if k not in seen:
                            seen.add(k)
                            f.append(c)
            for v in self.steps:
                if f is not None:
                    f = _dir_forms(f, v, ctx)
                elif _abs_raw(v):
                    f = _dir_forms([os.sep], v, ctx)
            self._forms = f
        return self._forms

    def first(self):
        """The physical directory (a placeholder, never trusted, when unknown)."""
        f = self.forms()
        return f[0] if f else self.ctx.cwd


def _git_globals(args, ctx):
    """Walk `git <global options>`: returns (index of the subcommand, dirs, git_dir, work_tree, cmdline_alias).
    Follows git's own order: -C (repeated, each relative to the last), --git-dir/--work-tree (`=` or separate value,
    overriding), --bare (the directory at that point, only when neither --git-dir nor GIT_DIR is set: git does not
    overwrite it); a relative --git-dir/--work-tree stays relative to the final directory. cmdline_alias is True when
    `-c`/`--config-env` (or GIT_CONFIG_* in the environment) may define an alias or include a file that does.
    The directory is a _GitDirs: the -C words, resolved only when something reads it (see there). --bare's git_dir
    is the _GitDirs of the -C words before it."""
    steps = []
    git_dir = work_tree = None
    alias = _env_defines_alias(ctx)
    j = 0
    while j < len(args) and args[j].startswith("-") and args[j] != "--":
        a = args[j]
        name, eq, val = a.partition("=") if a.startswith("--") else (a, "", "")
        if a == "-C":
            v = args[j + 1] if j + 1 < len(args) else ""
            if v:
                steps.append(v)
            j += 2
        elif name in ("--git-dir", "--work-tree"):
            v = val if eq else (args[j + 1] if j + 1 < len(args) else "")
            j += 1 if eq else 2
            if name == "--git-dir":
                git_dir = v
            else:
                work_tree = v
        elif a == "--bare":
            if git_dir is None and ctx.get("GIT_DIR") is None:
                git_dir = _GitDirs(ctx, steps)     # the directory at this point
            j += 1
        elif a == "-c" or name == "--config-env":
            v = val if eq else (args[j + 1] if j + 1 < len(args) else "")
            j += 1 if eq else 2
            key = v.partition("=")[0]
            if ALIAS_KEY_RE.match(key) or "$" in key or "`" in key:
                alias = True
        elif name in GIT_VALUE_OPTS and not eq and name != "--exec-path":
            j += 2
        else:
            j += 1
    return j, _GitDirs(ctx, steps), git_dir, work_tree, alias


_ALIAS_MAPS = {}                # one `git config` run per effective repository and configuration, per check()
_GIT_EXE = []
ALIAS_OUTPUT_MAX = 1 << 20


def _git_exe():
    """git's absolute path, looked up once (before any cwd is used), or None."""
    if not _GIT_EXE:
        _GIT_EXE.append(shutil.which("git"))
    return _GIT_EXE[0]


def _run_bounded(argv, cwd, env, limit, timeout):
    """Run argv with stdin from /dev/null; (exit code, stdout, stderr), or None when it runs past timeout seconds or
    writes more than limit bytes to either stream (the reading stops there and the process is killed)."""
    import threading
    p = subprocess.Popen(argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                         stderr=subprocess.PIPE)
    bufs, over = [bytearray(), bytearray()], []

    def pump(f, buf):
        while True:
            chunk = f.read1(65536) if hasattr(f, "read1") else f.read(65536)
            if not chunk:
                return
            buf.extend(chunk)
            if len(buf) > limit:
                over.append(True)
                p.kill()
                return

    threads = [threading.Thread(target=pump, args=(f, b), daemon=True) for f, b in zip((p.stdout, p.stderr), bufs)]
    for t in threads:
        t.start()
    deadline = time.monotonic() + timeout
    for t in threads:
        t.join(max(0.0, deadline - time.monotonic()))
    try:
        rc = p.wait(max(0.0, deadline - time.monotonic()))
    except subprocess.TimeoutExpired:
        rc = None
    if rc is None or over or any(t.is_alive() for t in threads):
        p.kill()
        p.wait()
        return None
    return rc, bytes(bufs[0]), bytes(bufs[1])


def _alias_map(cwd, known, git_dir, work_tree, ctx):
    """{alias name: body} from git's configuration files as git would read them for this invocation: in cwd (after
    -C), with --git-dir/--work-tree (relative to cwd) or else GIT_DIR/GIT_WORK_TREE, and the environment's
    HOME/XDG_CONFIG_HOME/GIT_CONFIG_* choices. None when the guard cannot tell: an unknown directory or variable,
    git missing, any exit code but 0 or 1, anything on stderr (a warning may mean a file was skipped), a timeout or
    too much output."""
    if not known or not _isdir(cwd):
        return None
    exe = _git_exe()
    if not exe:
        return None
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_") and k not in ("HOME", "XDG_CONFIG_HOME")}
    for k in ("HOME", "XDG_CONFIG_HOME", "GIT_DIR", "GIT_WORK_TREE", "GIT_CONFIG_GLOBAL", "GIT_CONFIG_SYSTEM",
              "GIT_CONFIG_NOSYSTEM", "GIT_COMMON_DIR", "GIT_CEILING_DIRECTORIES", "GIT_DISCOVERY_ACROSS_FILESYSTEM"):
        v = ctx.get(k)
        if v is not None:
            if v == UNKNOWN_VALUE or "$" in v or "`" in v:
                return None
            env[k] = v
    for k, raw in (("GIT_DIR", git_dir), ("GIT_WORK_TREE", work_tree)):
        if raw is not None:
            p = _phys_walk(cwd, raw, ctx)
            if p is None:
                return None
            env[k] = p
    key = (cwd, tuple(sorted((k, v) for k, v in env.items()
                             if k.startswith("GIT_") or k in ("HOME", "XDG_CONFIG_HOME"))))
    if key not in _ALIAS_MAPS:
        out = None
        try:
            r = _run_bounded([exe, "config", "-z", "--get-regexp", r"^alias\."], cwd, env, ALIAS_OUTPUT_MAX, 5)
            if r is not None and not r[2] and r[0] in (0, 1):
                out = {}
                for rec in r[1].decode("utf-8", "replace").split("\0") if r[0] == 0 else []:
                    k, _nl, v = rec.partition("\n")
                    if k.lower().startswith("alias."):
                        out[k[len("alias."):].lower()] = v
        except (OSError, subprocess.SubprocessError, ValueError):
            out = None
        _ALIAS_MAPS[key] = out
    return _ALIAS_MAPS[key]


def _config_alias(name, cwd, known, ctx, git_dir=None, work_tree=None):
    """The body of alias.NAME as git would read it: a string, "" for none, or None when the guard cannot tell."""
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]*", name or ""):
        return None
    m = _alias_map(cwd, known, git_dir, work_tree, ctx)
    return None if m is None else m.get(name.lower(), "")


class _GitCmd:
    """One git invocation resolved: sub and rest after configuration-file aliases, targets (None when unknown),
    cmdline_alias (an alias may come from -c/--config-env/GIT_CONFIG_*: refused outright), shell_alias (a `!` alias
    from a configuration file), unresolved (an alias the guard cannot settle: unknown body or directory, too long a
    chain, a loop, or a body that starts with an option, which may move git's repository)."""

    def __init__(self, args, ctx):
        j, self.dirs, git_dir, work_tree, self.cmdline_alias = _git_globals(args, ctx)
        sub = args[j] if j < len(args) else None
        rest = args[j + 1:]
        self.ctx = ctx
        self.chain, self.shell_alias, self.unresolved = [sub] if sub else [], False, False
        for step in range(GIT_ALIAS_MAX + 1):
            if sub is None or sub in GIT_BUILTINS or self.cmdline_alias:
                break                               # git runs its own command; an alias of that name is ignored
            body = self._alias_body(sub, git_dir, work_tree)
            if body == "":
                break                               # no alias: an external git-<sub> command
            if body is None or step == GIT_ALIAS_MAX:
                self.unresolved = True
                break
            if body.startswith("!"):
                self.shell_alias = True
                break
            try:
                parts = shlex.split(body)
            except ValueError:
                parts = []
            if not parts or parts[0].startswith("-"):
                self.unresolved = True
                break
            sub, rest = parts[0], parts[1:] + rest
            if sub in self.chain:
                self.unresolved = True
                break
            self.chain.append(sub)
        self.sub, self.rest = sub, rest
        self.literal = False
        if git_dir is None:
            git_dir = ctx.get("GIT_DIR")
        if work_tree is None:
            work_tree = ctx.get("GIT_WORK_TREE")
        self._git_dir, self._work_tree, self._resolved = git_dir, work_tree, None

    def _alias_body(self, sub, git_dir, work_tree):
        """alias.SUB as git would read it in every directory git may be in: one body, "" for none, or None when
        the directory is unknown or the forms disagree."""
        forms = self.dirs.forms()
        if isinstance(git_dir, _GitDirs):           # --bare: the directory at that point
            g = git_dir.forms()
            if not g or len(g) != 1:
                return None
            git_dir = g[0]
        if not forms:
            return _config_alias(sub, self.ctx.cwd, False, self.ctx, git_dir, work_tree)
        bodies = {_config_alias(sub, f, True, self.ctx, git_dir, work_tree) for f in forms}
        return bodies.pop() if len(bodies) == 1 else None

    def _resolve(self):
        """The one resolution of this git command, done on first read: target detection (targets), the staging
        roots (roots, roots_known: _root_wide through gctx) and git's directory (cwd) read it and nothing else. The
        repository directory and work tree are _dir_forms from every form of git's directory (after every -C).
        Where a pathspec's whole tree is: git's directory and the effective work tree (--work-tree,
        GIT_WORK_TREE; without one git works in its directory, as with --git-dir alone). Unknown when the
        directory or any value cannot be established."""
        if self._resolved is None:
            forms, ctx = self.dirs.forms(), self.ctx
            git_dir, work_tree = self._git_dir, self._work_tree
            resolved = {}
            for kind, raw in (("gitdir", git_dir), ("work", work_tree)):
                if isinstance(raw, _GitDirs):
                    resolved[kind] = raw.forms()
                elif raw:
                    resolved[kind] = (_dir_forms(forms, raw, ctx) if forms
                                      else _dir_forms([os.sep], raw, ctx) if _abs_raw(raw) else None)
            roots = list(forms or []) + list(resolved.get("work") or [])
            roots_known = bool(forms) and all(v is not None for v in resolved.values())
            targets = []
            sure, uses_cwd = True, not git_dir   # an absolute --git-dir/GIT_DIR settles the target on its own
            for kind, raw in (("gitdir", git_dir), ("work", work_tree)):
                if raw:
                    sure = sure and resolved[kind] is not None
                    uses_cwd = uses_cwd or (isinstance(raw, str) and not _abs_raw(raw))
                    targets.extend((kind, p) for p in resolved[kind] or [])
            if not git_dir:
                targets.extend(("work", f) for f in forms or [])
            self._resolved = (roots, roots_known,
                              targets if sure and (forms or not uses_cwd) and not self.unresolved else None)
        return self._resolved

    @property
    def cwd(self):
        return self.dirs.first()

    @property
    def roots(self):
        return self._resolve()[0]

    @property
    def roots_known(self):
        return self._resolve()[1]

    @property
    def targets(self):
        return self._resolve()[2]

    def alias_risk(self, worker):
        """Why this command's alias is refused, or None."""
        if self.cmdline_alias:
            return ("an alias may be defined on the command line or in the environment (-c alias.*, --config-env, "
                    "include, GIT_CONFIG_*)")
        if self.unresolved:
            return "an alias the guard cannot resolve"
        if self.shell_alias and (worker or targets_brain(self.targets)):
            return "a `!` alias (it runs a shell script) " + ("in a worker session" if worker else "in the brain")
        return None


def _read_gitfile(path):
    """The directory a `.git` file (`gitdir: ...`) points to, or None."""
    with open(path, encoding="utf-8", errors="replace") as f:
        line = f.readline().strip()
    if not line.startswith("gitdir:"):
        return None
    target = line[len("gitdir:"):].strip()
    return os.path.normpath(os.path.join(os.path.dirname(path), target))


def _brain_git_dirs():
    """The brain's repository directory (its .git, or where a .git file points) as real paths."""
    out = [os.path.join(BRAIN, ".git")]
    g = out[0]
    if _isfile(g):
        target = _read_gitfile(g)
        if target:
            out.append(target)
    return [_REALPATHS.get(p) or _REALPATHS.setdefault(p, os.path.realpath(p)) for p in out]


def _in_phys_brain(path):
    """True when a physical path is inside the brain's physical form (the brain itself may sit behind a symlink)."""
    b = _phys(BRAIN)
    if not b or not path or _brain_key(b) == _brain_key(BRAIN):
        return False                              # not behind a symlink: in_brain() already answered
    p, b = _brain_key(path), _brain_key(b)
    return p == b or p.startswith(b.rstrip("/\\") + ("/" if os.name == "nt" else os.sep))


def _gitdir_is_brain(path):
    """True when a repository directory is the brain's or one of its linked worktrees' (<brain git dir>/worktrees/x),
    also when it is reached through a symlink or a .git file."""
    if _isfile(path):
        target = _read_gitfile(path)
        path = target or path
    real = _phys(path) or os.path.realpath(path)
    if in_brain(path) or in_brain(real) or _in_phys_brain(real):
        return True
    for g in _brain_git_dirs():
        if _brain_key(real) == _brain_key(g) or _brain_key(real).startswith(_brain_key(g).rstrip("/\\") + ("/" if os.name == "nt" else os.sep)):
            return True
    return False


def _work_is_brain(path):
    """True when a directory is inside the brain or inside a linked worktree of it (through symlinks too)."""
    if in_brain(path):
        return True
    d0 = d = _phys(path) or os.path.realpath(path)
    if in_brain(d):
        return True
    for _ in range(256):
        g = os.path.join(d, ".git")
        if _isfile(g):
            target = _read_gitfile(g)
            return bool(target) and _gitdir_is_brain(target)
        if _isdir(g):
            return _in_phys_brain(d)                # a repository: the brain only if it is the brain's real one
        parent = os.path.dirname(d)
        if parent == d:
            break
        d = parent
    return _in_phys_brain(d0)


def targets_brain(targets):
    """True when a git command acts on the brain. Unknown targets (None) and lookup errors count as the brain:
    protected operations fail closed."""
    if targets is None:
        return True
    try:
        return any(_gitdir_is_brain(p) if kind == "gitdir" else _work_is_brain(p) for kind, p in targets)
    except Exception:  # noqa: BLE001
        return True


def _root_wide(p, ctx):
    """A pathspec that reaches the whole tree whatever the options: `.`, `..`, `*`, the directory or one of its
    ancestors, git's effective work tree or one of its ancestors (ctx.git_cmd.roots), and any absolute or rooted path
    when git's directory or work tree is unknown (`:` magic is judged by _narrow)."""
    if p.strip("/") in ("*", "**", "**/*", "./*", ".") or not p:
        return True
    norm = posixpath.normpath(p.replace("\\", "/"))     # posixpath: ntpath would bring back `..\..`
    if all(part in (".", "..") for part in norm.split("/")):
        return True
    # Rooted (`/x`, `\x`) and MSYS (`/c/...`) paths are absolute whatever the Python: since 3.13 ntpath.isabs says
    # False for them, which once let `git add -A /c/Users/x/lack` through on Windows.
    if os.path.isabs(p) or p.startswith("~") or p.startswith("/") or (os.name == "nt" and p.startswith("\\")):
        g = getattr(ctx, "git_cmd", None)
        if g is not None and not g.roots_known:
            return True                                 # git's directory or work tree unknown: fail closed
        # Both forms of the pathspec count (git resolves an absolute pathspec through symlinks into its work tree):
        # the lexical one and the physical one. The roots are _GitCmd's (without one: every form of the cwd).
        try:
            roots = g.roots if g is not None else _GitDirs(ctx, ()).forms()
            if not roots:
                return True                             # no directory we can establish: fail closed
            # The directory the pathspec is read from. On Windows a drive-less rooted pathspec (`/x`, `\x`) takes
            # the drive of whichever directory git is in, so every directory form and every root is a base there.
            bases = [g.cwd if g is not None else ctx.cwd]
            if os.name == "nt":
                bases += list((g.dirs.forms() if g is not None else None) or []) + list(roots)
            forms, lforms = set(), set()
            for base in dict.fromkeys(bases):
                if os.name == "nt":                     # an MSYS cwd gives `/` and `/x` its drive, as Git Bash does
                    m = MSYS_DRIVE_RE.match(str(base).replace("\\", "/"))
                    base = f"{m.group(1).upper()}:{m.group(2) or '/'}" if m else base
                phys = _phys(os.path.join(base, _expand_raw(p)))
                if phys is None:
                    return True                         # a physical form we cannot establish: fail closed
                lexical = resolve_path(p, base)
                # Two key spaces, either one counts: the resolved one (_brain_key: r23's comparison) and the one
                # that never follows links (_lex_keys), where a lexical root such as an unresolved link path survives.
                forms |= {_brain_key(lexical), _brain_key(phys)}
                lforms |= {k for f in (lexical, phys) for k in _lex_keys(f)}
            rkeys = [_brain_key(r) for r in roots]
            lroots = [k for r in roots for k in _lex_keys(r)]
        except Exception:  # noqa: BLE001
            return True                                 # a rooted pathspec we cannot resolve: fail closed
        return (any(_lex_under(f, r) for r in rkeys for f in forms)
                or any(_lex_under(f, r) for r in lroots for f in lforms))
    return False


LITERAL_MAGIC_RE = re.compile(r"^:\(([a-z,\s]*)\)(.*)$", re.S)


def _narrow(p, ctx):
    """A pathspec naming files: no variable, substitution, `*`, `?` or brace, not the whole tree. A bracket class is
    the one glob allowed (Next.js `app/[id]/page.tsx` names one file either way). `:` magic counts only as
    `:(literal)` or `:(literal,top)` with a narrow path; any other magic (`:/`, `:!`, `:(glob)`...) is broad."""
    if p.startswith(":"):
        m = LITERAL_MAGIC_RE.match(p)
        magic = {x.strip() for x in m.group(1).split(",")} if m else set()
        if not m or "literal" not in magic or not magic <= {"literal", "top"}:
            return False
        rest = m.group(2)
        return not (_root_wide(rest, ctx) or any(c in rest for c in "$`{") or rest.startswith(":"))
    return not (_root_wide(p, ctx) or any(c in p for c in "$`*?{"))


def _parse_opts(rest, spec):
    """Parse a git subcommand's options like git's parse-options: short clusters, attached or separate values, long
    options by exact name or unambiguous prefix (`--al` is --all), `--no-` negations, options after pathspecs, `--`
    and --end-of-options. spec maps a long name to (short letter or None, "flag"/"value"/"optional", negatable).
    Returns ([(name, negated, value)], pathspecs), or None for anything unknown or ambiguous (callers treat that as
    broad)."""
    spelled, shorts = {}, {}
    for name, (short, _kind, neg) in spec.items():
        spelled[name] = (name, False)
        if neg:
            spelled["no-" + name] = (name, True)
        if short:
            shorts[short] = name
    opts, paths, i = [], [], 0
    while i < len(rest):
        a = rest[i]
        i += 1
        if a in ("--", "--end-of-options"):
            paths.extend(rest[i:])
            break
        if a.startswith("--"):
            word, eq, val = a[2:].partition("=")
            if word in spelled:
                hit = spelled[word]
            else:
                hits = {spelled[k] for k in spelled if word and k.startswith(word)}
                if len(hits) != 1:
                    return None
                hit = hits.pop()
            name, neg = hit
            kind = spec[name][1]
            if neg or kind == "flag":
                if eq:
                    return None
                opts.append((name, neg, None))
            elif kind == "optional":
                opts.append((name, False, val if eq else None))
            else:
                if not eq:
                    if i >= len(rest):
                        return None
                    val, i = rest[i], i + 1
                opts.append((name, False, val))
            continue
        if a.startswith("-") and len(a) > 1:
            k = 1
            while k < len(a):
                ch = a[k]
                k += 1
                if ch not in shorts:
                    return None
                name = shorts[ch]
                kind = spec[name][1]
                if kind == "flag":
                    opts.append((name, False, None))
                    continue
                val, k = a[k:], len(a)
                if kind == "value" and not val:
                    if i >= len(rest):
                        return None
                    val, i = rest[i], i + 1
                opts.append((name, False, val or None))
            continue
        paths.append(a)
    return opts, paths


# git add's and git commit's options (git 2.43 `-h`): long name -> (short, kind, negatable).
ADD_OPTS = {
    "dry-run": ("n", "flag", True), "verbose": ("v", "flag", True), "interactive": ("i", "flag", True),
    "patch": ("p", "flag", True), "edit": ("e", "flag", True), "force": ("f", "flag", True),
    "update": ("u", "flag", True), "renormalize": (None, "flag", True), "intent-to-add": ("N", "flag", True),
    "all": ("A", "flag", True), "ignore-removal": (None, "flag", True), "refresh": (None, "flag", True),
    "ignore-errors": (None, "flag", True), "ignore-missing": (None, "flag", True), "sparse": (None, "flag", True),
    "chmod": (None, "value", True), "pathspec-from-file": (None, "value", True),
    "pathspec-file-nul": (None, "flag", True),
}
COMMIT_OPTS = {
    "quiet": ("q", "flag", True), "verbose": ("v", "flag", True), "file": ("F", "value", True),
    "author": (None, "value", True), "date": (None, "value", True), "message": ("m", "value", True),
    "reedit-message": ("c", "value", True), "reuse-message": ("C", "value", True), "fixup": (None, "value", True),
    "squash": (None, "value", True), "reset-author": (None, "flag", True), "trailer": (None, "value", False),
    "signoff": ("s", "flag", True), "template": ("t", "value", True), "edit": ("e", "flag", True),
    "cleanup": (None, "value", True), "status": (None, "flag", True), "gpg-sign": ("S", "optional", True),
    "all": ("a", "flag", True), "include": ("i", "flag", True), "interactive": (None, "flag", True),
    "patch": ("p", "flag", True), "only": ("o", "flag", True), "no-verify": ("n", "flag", False),
    "verify": (None, "flag", False), "dry-run": (None, "flag", True), "short": (None, "flag", True),
    "branch": (None, "flag", True), "ahead-behind": (None, "flag", True), "porcelain": (None, "flag", True),
    "long": (None, "flag", True), "null": ("z", "flag", True), "amend": (None, "flag", True),
    "no-post-rewrite": (None, "flag", False), "post-rewrite": (None, "flag", False),
    "untracked-files": ("u", "optional", True), "pathspec-from-file": (None, "value", True),
    "pathspec-file-nul": (None, "flag", True),
}
# Output formats that make git commit a dry run (nothing is committed).
COMMIT_INSPECT = {"dry-run", "short", "porcelain", "long"}


def _git_add_all(g_rest, ctx=None):
    """True for a `git add` that may stage more than the files it names: -A/--all/-u/--update/--renormalize without
    pathspecs, any pathspec that is not narrow (see _narrow), --pathspec-from-file, or options the parse cannot
    settle (unknown, ambiguous). A dry run (-n/--dry-run, the last of it and --no-dry-run winning) stages nothing."""
    ctx = ctx if ctx is not None else _Ctx(HOME)
    parsed = _parse_opts(g_rest, ADD_OPTS)
    if parsed is None:
        return True
    opts, paths = parsed
    flags = {"all": False, "update": False, "renormalize": False}
    dry = from_file = False
    for name, neg, _val in opts:
        if name in flags:
            flags[name] = not neg
        elif name == "ignore-removal":
            flags["all"] = neg                     # --ignore-removal is --no-all
        elif name == "dry-run":
            dry = not neg
        elif name == "pathspec-from-file":
            from_file = not neg
    if dry:
        return False
    if from_file or any(not _narrow(p, ctx) for p in paths):
        return True
    return any(flags.values()) and not paths


def _commit_walk(g_rest):
    """git commit's options: (all, dry run, pathspecs, from_file), or None when the parse cannot settle them."""
    parsed = _parse_opts(g_rest, COMMIT_OPTS)
    if parsed is None:
        return None
    opts, paths = parsed
    whole = dry = inspect = from_file = False
    for name, neg, _val in opts:
        if name == "all":
            whole = not neg
        elif name == "dry-run":
            dry = not neg
        elif name in COMMIT_INSPECT:
            inspect = inspect or not neg
        elif name == "pathspec-from-file":
            from_file = not neg
    return whole, dry or inspect, paths, from_file


def _git_commit_dry(g_rest):
    walk = _commit_walk(g_rest)
    return walk is not None and walk[1]


def _git_commit_all(g_rest, ctx=None):
    """True for `git commit -a/--all` (also inside clusters such as -am), which stages every tracked change
    including another session's, for --pathspec-from-file, for a commit of any pathspec that is not narrow
    (`git commit .`, `:/`, a glob, a variable) and for options the parse cannot settle. A dry run (--dry-run, or
    --short/--porcelain/--long, which imply it) commits nothing."""
    ctx = ctx if ctx is not None else _Ctx(HOME)
    walk = _commit_walk(g_rest)
    if walk is None:
        return True
    whole, dry, paths, from_file = walk
    return not dry and (whole or from_file or any(not _narrow(p, ctx) for p in paths))


def _is_worker_session(session_id=""):
    if os.environ.get("LACK_WORKER") == "1":
        return True
    if session_id and re.fullmatch(r"[A-Za-z0-9._-]+", session_id):
        return os.path.exists(os.path.join(BRAIN, ".local", "workers", session_id))
    return False


def ask_reason(words, prog, args, ctx):
    """Return why this simple command needs the owner's approval, or None. ctx (a _Ctx, or a directory) is the
    command's working directory and environment."""
    if not isinstance(ctx, _Ctx):
        ctx = _Ctx(ctx)
    cwd = ctx.cwd
    seg_text = " ".join(words)
    toks = {basename(w) for w in words}
    plain = [a for a in args if not a.startswith("-")]
    sub = plain[0] if plain else None
    # npm / pnpm / yarn / bun publish, unpublish, deprecate (including yarn workspace / npm publish)
    rest = _strip_wrappers(words)
    pm_plain = [a for a in (args[:args.index("--")] if "--" in args else args) if not a.startswith("-")]
    if (prog in {"npm", "pnpm", "yarn", "bun"}
            and (pm_registry_cmd(prog, args)
                 or (prog != "yarn" and any(x in PM_REGISTRY_SUBCMDS for x in pm_plain[:2])))) \
            or (rest and basename(rest[0]) == "yarn" and pm_registry_cmd("yarn", rest[1:])):
        return REGISTRY_ASK
    # SQL through psql (directly, via docker exec, sudo -u postgres ...)
    if "psql" in toks:
        if SQL_DROP.search(seg_text):
            return "SQL DROP/TRUNCATE"
        for m in SQL_STMT.finditer(seg_text):
            if not re.search(r"\bWHERE\b", m.group(2), re.I):
                return "SQL DELETE/UPDATE without WHERE"
    approve = runs_lack_approve(prog, args)
    if approve == "update":
        return LACK_UPDATE_ASK
    if approve:
        return LACK_APPROVE_ASK
    if prog == "dropdb":
        return "PostgreSQL dropdb"
    if prog == "pg_restore" and _pg_restore_clean(args):
        return "pg_restore --clean"
    if toks & {"mongosh", "mongo"} and MONGO_BULK.search(seg_text):
        return "MongoDB drop/deleteMany/updateMany"
    if prog == "rm":
        flags = "".join(a[1:] for a in args if a.startswith("-") and not a.startswith("--"))
        if "r" in flags.lower() or "--recursive" in args:
            for a in plain:
                root = is_protected_path(resolve_path(a, cwd))
                if root:
                    return f"recursive rm under {root.replace(HOME, '~')}"
    if prog == "find" and "-delete" in args:
        targets = [a for a in plain if not a.startswith(("(", ")", "!"))] or ["."]
        for a in targets[:3]:
            root = is_protected_path(resolve_path(a, cwd))
            if root:
                return f"find -delete under {root.replace(HOME, '~')}"
    if prog == "b2":
        if sub in {"rm", "hide"} or any("delete" in x or x == "hide" for x in plain[:2]) \
                or (sub == "sync" and any(a.startswith("--delete") for a in args)):
            return "B2 delete/hide"
    if prog == "docker":
        if (sub == "volume" and ("rm" in plain or "prune" in plain)) \
                or (sub == "system" and "prune" in plain) \
                or (sub == "compose" and "down" in plain and ("-v" in args or "--volumes" in args)):
            return "Docker volume removal"
    if prog == "pm2" and sub == "delete" and "all" in plain:
        return "pm2 delete all"
    if prog == "git":
        gcmd = _GitCmd(args, ctx)
        g_sub, g_rest = gcmd.sub, gcmd.rest
        g_flags = "".join(a[1:] for a in g_rest if a.startswith("-") and not a.startswith("--"))
        g_plain = [a for a in g_rest if not a.startswith("-")]
        if g_sub in BRAIN_MERGE_SUBCMDS and not BRAIN_MERGE_EXEMPT.intersection(g_rest) \
                and targets_brain(gcmd.targets):
            return BRAIN_MERGE_ASK
        if g_sub in BRAIN_REMOTE_SUBCMDS and any("origin/" in a or "FETCH_HEAD" in a for a in g_rest) \
                and (g_sub != "branch" or "f" in g_flags or "--force" in g_rest) and targets_brain(gcmd.targets):
            return BRAIN_REMOTE_ASK
        if g_sub == "reset" and "--hard" in g_rest:
            return "git reset --hard"
        if g_sub == "clean" and ("f" in g_flags or "--force" in g_rest):
            return "git clean -f"
        if g_sub == "push" and (
            "f" in g_flags
            or "--force" in g_rest
            or any(a.startswith("--force-with-lease") for a in g_rest)
            or any(a.startswith("+") and len(a) > 1 for a in g_plain)
        ):
            return "git push --force"
    return None


def _goto(shell, d):
    """Move to a remembered directory (OLDPWD, the directory stack); None is one the guard could not name."""
    shell.rel_moves += 1                         # where it lands depends on what ran before
    if d is None:
        shell.known, shell.alts = False, frozenset()
    else:
        shell.cwd, shell.alts, shell.known = d, frozenset(), True


def _shell_builtin(prog, args, words, shell):
    """Apply cd/pushd/popd/export/unset and assignment-only commands to the shell state. True when handled.
    pushd/popd (the directory stack) are not followed: the directory becomes unknown."""
    if prog in ("pushd", "popd"):
        shell.oldpwd = shell.cwd if shell.certain() else None
        _goto(shell, None)
        shell.dirs = []
        return True
    if prog == "cd":
        plain = [a for a in args if not a.startswith("-") or a == "-"]
        old = shell.cwd if shell.certain() else None
        # -P (physical, the last of -P/-L wins) resolves symlinks before `..`; the default -L is logical
        physical = False
        for a in args:
            if a == "--" or not a.startswith("-") or a == "-":
                break
            for ch in a[1:]:
                if ch in "PL":
                    physical = ch == "P"
        if not plain:
            shell.chdir("~", physical)
        elif plain[0] == "-":
            _goto(shell, shell.oldpwd)
        else:
            shell.chdir(plain[0], physical)
        shell.oldpwd = old
        return True
    if prog in ("export", "declare", "typeset", "local", "readonly"):
        flags = "".join(a[1:] for a in args if a.startswith("-"))
        exporting = prog == "export" or "x" in flags
        unexport = (prog == "export" and "n" in flags) or any(a.startswith("+") and "x" in a for a in args)
        for a in args:
            if a.startswith(("-", "+")):
                continue
            m = ASSIGN_RE.match(a)
            name, value = (m.group(1), m.group(2)) if m else (a, None)
            if unexport:
                if value is not None:
                    shell.vars[name] = value
                shell.unexport(name)
            elif exporting:
                shell.export(name, value)
            elif value is not None:
                shell.assign(name, value)
        return True
    if prog == "unset":
        for a in args:
            if not a.startswith("-"):
                shell.unset(a)
        return True
    return False


def _judge(words, prog, args, ctx, worker):
    """The rules for one simple command in one certain directory: ("block", message) or ("ok", (ask reason or
    None, heavy program or None))."""
    reason = ask_reason(words, prog, args, ctx)
    heavy = None
    if prog == "lack-guard-probe":
        return "block", ("`lack-guard-probe` blocked: the guard is live (this command exists only to prove it).")
    if prog == "git":
        gcmd = _GitCmd(args, ctx)
        risk = gcmd.alias_risk(worker)
        if risk:
            return "block", f"git blocked: {risk}. Run the git command directly."
        g_sub, g_rest = gcmd.sub, gcmd.rest
        gctx = ctx.copy()
        gctx.git_cmd = gcmd                     # pathspecs: git's directory and roots, resolved only if read
        if g_sub in ("add", "stage") and _git_add_all(g_rest, gctx) \
                and (SHARED_SERVER or targets_brain(gcmd.targets)):
            return "block", ("`git add -A/--all/-u/.` (or a glob, brace or variable pathspec) blocked: stage only "
                             "the files you changed by name "
                             "(parallel sessions and session-scoped brain commits depend on it).")
        if g_sub == "commit" and _git_commit_all(g_rest, gctx) and (SHARED_SERVER or targets_brain(gcmd.targets)):
            return "block", ("`git commit -a/--all` blocked: it stages every tracked change, including other "
                             "sessions'. Stage the files you changed by name, then commit.")
        if worker and (g_sub == "push" or (g_sub == "commit" and not _git_commit_dry(g_rest))) \
                and targets_brain(gcmd.targets):
            return "block", ("Blocked in worker session: workers do not commit or push in the brain. "
                             "Report findings to the lead session instead.")
    if worker and _lack_subcommand(prog, args) in ("sync", "approve", "update"):
        return "block", ("Blocked in worker session: workers do not sync, approve or update the brain. "
                         "Report findings to the lead session instead.")
    if SHARED_SERVER:
        if prog == "pkill":
            return "block", ("`pkill` blocked: it can match other sessions' or live PM2 processes "
                             "and has killed live services here. Stop by PID or port instead: "
                             "`ss -ltnp`, `fuser -k <port>/tcp`, `kill <pid>`.")
        if prog == "killall":
            return "block", ("`killall` blocked: it kills other sessions' processes too. "
                             "Stop by PID or port: `ss -ltnp`, `fuser -k <port>/tcp`, `kill <pid>`.")
        if prog == "jest" and not any(a == "--maxWorkers=1" or a in ("-i", "--runInBand") for a in args):
            # Also allow `--maxWorkers 1` or `-w 1`
            has_w1 = any(
                args[idx] in ("--maxWorkers", "-w") and idx + 1 < len(args) and args[idx + 1] == "1"
                for idx in range(len(args))
            )
            if not has_w1:
                return "block", ("jest blocked: run it with `--maxWorkers=1` (or `-i`); several sessions and live "
                                 "services share this server's RAM.")
        if (prog == "vitest" or node_runs_vitest(prog, args)) and not vitest_limited(ctx, args):
            return "block", ("vitest blocked: run it with `--maxWorkers=1` (or VITEST_MAX_WORKERS=1); several "
                             "sessions and live services share this server's RAM.")
        if prog == "turbo" and turbo_runs_tests(args) and not vitest_limited(ctx, args, turbo=True):
            return "block", ("turbo test blocked: prefix it with VITEST_MAX_WORKERS=1 (turbo.json passes it to "
                             "vitest) or pass `-- --maxWorkers=1`.")
        if pm_runs_test_script(prog, args) and not vitest_limited(ctx, args):
            return "block", (f"`{prog} test/check` blocked: prefix it with `VITEST_MAX_WORKERS=1` "
                             "(or pass `--maxWorkers=1`); several sessions and live services share this server's RAM.")
        if prog in ("playwright", "gradlew", "gradle", "jest", "vitest") \
                or node_runs_vitest(prog, args) \
                or (prog == "turbo" and turbo_runs_tests(args)) \
                or pm_runs_test_script(prog, args):
            heavy = prog
    return "ok", (reason, heavy)

def check(cmd, cwd=HOME, auto=False, worker=False):
    """Return (kind, message); kind is "block", "ask" or None. With auto (Claude Code auto mode) only
    GATE_ASKS still ask; blocks are unchanged."""
    _ALIAS_MAPS.clear()
    it = _Interp(worker)
    try:
        try:
            it.script(cmd, _Ctx(cwd), 0)
        except _Budget:                          # P4: too much work to follow exactly; check every command flat
            it = _Interp(worker, flat_only=True)
            it.script(cmd, _Ctx(cwd), 0)
    except _Blocked as b:
        return "block", b.msg
    except _Budget:                              # still too much in flat mode (P4): a controlled block
        return "block", ("bash-guard: command could not be checked (too much work even line by line: too many "
                         "commands, spawned children or candidates). Split it into smaller commands and retry.")
    except (_Unchecked, RecursionError) as u:
        why = str(u) if isinstance(u, _Unchecked) else "nested too deep"
        return "block", (f"bash-guard: command could not be checked ({why}). "
                         "Simplify it (fewer nested shells, balanced quotes, plain heredocs) and retry.")
    heavy, ask = it.heavy, it.ask
    if heavy:
        gb = free_gb()
        if gb is not None and gb < MIN_FREE_GB:
            return "block", (f"`{heavy}` blocked: only {gb:.1f} GB RAM available (minimum {MIN_FREE_GB:.0f} GB). "
                             "Wait for other heavy jobs to finish, check with `free -h`, then retry.")
    if ask and (not auto or ask in GATE_ASKS):
        return "ask", (f"bash-guard: {ask}. Irreversible; the owner approves this case by case. "
                       "If declined, stop and ask in chat; do not retry another way (script, wrapper, other tool).")
    return None, None


def main():
    for stream in (sys.stdout, sys.stderr):      # a legacy console code page must not break the guard
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    try:
        data = json.loads(sys.stdin.buffer.read().decode("utf-8", errors="replace"))
        cmd = data.get("tool_input", {}).get("command", "")
        auto = data.get("permission_mode") == "auto"
        sid = data.get("session_id") if isinstance(data.get("session_id"), str) else ""
        kind, msg = check(cmd, data.get("cwd") or HOME, auto=auto, worker=_is_worker_session(sid)) if cmd else (None, None)
    except Exception as e:  # fail closed: a broken guard must not wave commands through
        print(f"bash-guard errored ({type(e).__name__}: {e}); command blocked. "
              "Do not bypass; ask the owner.", file=sys.stderr)
        return 2
    if kind == "block":
        print(msg, file=sys.stderr)
        return 2
    if kind == "ask":
        print(json.dumps({"hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "ask",
            "permissionDecisionReason": msg,
        }}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
# bash-guard: end of file
