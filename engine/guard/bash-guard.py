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
import sys

MIN_FREE_GB = 4.0

# Tokens that run the next word as the real command, and their options that take a value.
WRAPPERS = {
    "sudo": {"-u", "-g", "-C", "-h", "-p", "-t", "-r", "-U"},
    "env": {"-u", "-C", "--unset", "--chdir"},
    "nice": {"-n", "--adjustment"},
    "nohup": set(),
    "time": {"-f", "-o", "--format", "--output"},
    "timeout": {"-k", "-s", "--kill-after", "--signal"},
    "exec": {"-a"},
    "command": set(),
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
    "if", "then", "elif", "else", "fi", "do", "done", "while", "until", "esac",
}

# Preserve remainder of the heredoc opening line (group 3) so `cat <<EOF && pkill node` isn't swallowed.
HEREDOC = re.compile(r"<<-?\s*(['\"]?)(\w+)\1([^\n]*)\n.*?^\s*\2\s*$", re.S | re.M)
COMMENT_START = set(" \t\n;&|()<>")


def _strip_comments(cmd):
    """Drop bash comments: a # that starts a word outside quotes, up to (not including) the newline.
    Quote-aware, so a # line inside a quoted string is kept (the old line-regex let a quoted
    newline + # hide a following command)."""
    out, i, n, quote, joined = [], 0, len(cmd), None, -1
    while i < n:
        c = cmd[i]
        if quote == "`":  # command substitution: its text is extracted and checked later, keep it whole
            out.append(c)
            if c == "\\" and i + 1 < n:
                out.append(cmd[i + 1])
                i += 1
            elif c == "`":
                quote = None
        elif quote == "'":
            out.append(c)
            if c == "'":
                quote = None
        elif quote == "$'":
            out.append(c)
            if c == "\\" and i + 1 < n:
                out.append(cmd[i + 1])
                i += 1
            elif c == "'":
                quote = None
        elif quote == '"':
            out.append(c)
            if c == "\\" and i + 1 < n:
                out.append(cmd[i + 1])
                i += 1
            elif c == '"':
                quote = None
        elif c == "\\":
            out.append(cmd[i:i + 2])
            i += 1
            joined = i  # a backslash-newline joins lines: the next character does not start a word
        elif c == "'":
            quote = "$'" if i and cmd[i - 1] == "$" else "'"
            out.append(c)
        elif c in '"`':
            quote = c
            out.append(c)
        elif c == "#" and (i == 0 or (cmd[i - 1] in COMMENT_START and joined != i - 1)):
            j = cmd.find("\n", i)
            i = n if j < 0 else j
            continue
        else:
            out.append(c)
        i += 1
    return "".join(out)
SEPARATORS = set(";&|()\n")
SHELL_WORD = re.compile(r"(^|[\s|;&(/])(bash|sh|zsh|dash|ksh)(\s|$)")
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


def _extract_substitutions(cmd):
    """Extract command text inside unquoted/double-quoted $(...) and `...`."""
    subs = []
    i = 0
    n = len(cmd)
    in_sq = False
    in_dq = False
    while i < n:
        ch = cmd[i]
        if ch == "\\" and not in_sq and i + 1 < n:
            i += 2
            continue
        if ch == "'" and not in_dq:
            in_sq = not in_sq
            i += 1
            continue
        if ch == '"' and not in_sq:
            in_dq = not in_dq
            i += 1
            continue
        if not in_sq and ch == "$" and i + 1 < n and cmd[i + 1] == "(":
            if i + 2 < n and cmd[i + 2] == "(":  # arithmetic $((...))
                i += 3
                continue
            start = i + 2
            depth = 1
            j = start
            sub_sq = False
            sub_dq = False
            while j < n and depth > 0:
                c = cmd[j]
                if c == "\\" and not sub_sq and j + 1 < n:
                    j += 2
                    continue
                if c == "'" and not sub_dq:
                    sub_sq = not sub_sq
                elif c == '"' and not sub_sq:
                    sub_dq = not sub_dq
                elif not sub_sq and not sub_dq:
                    if c == "(":
                        depth += 1
                    elif c == ")":
                        depth -= 1
                j += 1
            if depth == 0:
                subs.append(cmd[start:j - 1])
                i = j
                continue
        if not in_sq and ch == "`":
            start = i + 1
            j = start
            while j < n:
                if cmd[j] == "\\" and j + 1 < n:
                    j += 2
                    continue
                if cmd[j] == "`":
                    subs.append(cmd[start:j])
                    i = j + 1
                    break
                j += 1
            else:
                i += 1
            continue
        i += 1
    return subs


SHELLS_WITH_C = {"bash", "sh", "zsh", "dash", "ksh"}


def _inline_script(words):
    """Return the script string of `bash -c '...'` / `sh -lc '...'` / `eval ...`, else None."""
    rest = _strip_wrappers(words)
    if not rest:
        return None
    prog = basename(rest[0])
    args = rest[1:]
    if prog == "eval":
        return " ".join(args) or None
    if prog not in SHELLS_WITH_C:
        return None
    i = 0
    while i < len(args):
        a = args[i]
        if a in ("-o", "+o", "-O", "+O", "--rcfile", "--init-file"):
            i += 2
            continue
        if a == "--" or not a.startswith(("-", "+")):
            return None  # a script file (or end of options) before any -c
        if not a.startswith("--") and "c" in a[1:]:
            return args[i + 1] if i + 1 < len(args) else None
        i += 1
    return None


def _emit(words, depth):
    yield ("cmd", words)
    script = _inline_script(words)
    if script and script.strip():
        if depth >= 3:
            yield ("unchecked", "nested too deep")
            return
        yield ("sub_open", None)
        yield from _segment_events(script, depth + 1)
        yield ("sub_close", None)


def _segment_events(cmd, depth=0):
    """Yield ('cmd', words) or ('sub_open', None) / ('sub_close', None) events."""
    for m in HEREDOC.finditer(cmd):
        # a heredoc that feeds a shell (cat <<EOF | sh, bash <<EOF) is a script: check its body
        line = cmd[cmd.rfind("\n", 0, m.start()) + 1:m.start()] + m.group(3)
        if SHELL_WORD.search(line) and depth >= 3:
            yield ("unchecked", "nested too deep")
        elif SHELL_WORD.search(line):
            body = m.group(0).split("\n", 1)[1].rsplit("\n", 1)[0]
            yield ("sub_open", None)
            yield from _segment_events(body, depth + 1)
            yield ("sub_close", None)
    cmd = HEREDOC.sub(r"<<HEREDOC\3", cmd)
    cmd = _strip_comments(cmd)
    for sub in _extract_substitutions(cmd):
        if sub.strip() and depth >= 3:
            yield ("unchecked", "nested too deep")
        elif sub.strip():
            yield ("sub_open", None)
            yield from _segment_events(sub, depth + 1)
            yield ("sub_close", None)
    lex = shlex.shlex(cmd, posix=True, punctuation_chars=";&|()<>\n")
    lex.whitespace = " \t\r"
    lex.commenters = ""
    lex.whitespace_split = True
    words = []
    try:
        for tok in lex:
            if tok and set(tok) <= SEPARATORS:
                if words:
                    yield from _emit(words, depth)
                    words = []
                for ch in tok:
                    if ch == "(":
                        yield ("sub_open", None)
                    elif ch == ")":
                        yield ("sub_close", None)
            elif not words and (tok in ("{", "}", "!") or tok in SHELL_LEAD_KEYWORDS):
                continue
            elif tok in ("{", "}", "!"):
                continue
            else:
                words.append(tok)
    except ValueError:  # shlex cannot follow some valid nesting ("$(tr -d '"')", $'it\'s'): fall back to a
        # plain split, checked both whole (as before) and cut at every separator, so a quote it misreads
        # can neither merge two commands into one nor split one command's quoted SQL from its program
        for part in re.split(r"[;&|()\n]+", cmd):
            if part.split():
                yield from _emit(part.split(), depth)
        words = cmd.split()
    if words:
        yield from _emit(words, depth)


def segments(cmd):
    """Split a shell line into simple commands, respecting quotes."""
    for kind, payload in _segment_events(cmd):
        if kind == "cmd":
            yield payload


def basename(w):
    b = w.replace("\\", "/").rsplit("/", 1)[-1]
    if os.name == "nt":
        for ext in (".exe", ".cmd", ".bat"):
            if b.lower().endswith(ext):
                b = b[:-len(ext)]
                break
    return b


def resolve_path(raw, cur_cwd):
    expanded = raw.replace("${HOME}", HOME).replace("$HOME", HOME)
    if os.name == "nt":
        m = MSYS_DRIVE_RE.match(expanded)
        if m:
            expanded = f"{m.group(1).upper()}:{m.group(2) or '/'}"
    return os.path.normpath(os.path.join(cur_cwd, os.path.expanduser(expanded)))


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


def _strip_wrappers(words):
    """Drop leading env assignments, shell keywords, and wrapper commands (sudo, env, timeout, ...)."""
    i = 0
    while i < len(words):
        w = words[i]
        wb = basename(w)
        if w in SHELL_LEAD_KEYWORDS:
            i += 1
        elif re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", w):
            i += 1
        elif wb == "flock":
            words, i = _flock_command(words[i + 1:]), 0
        elif wb in WRAPPERS:
            val_opts = WRAPPERS[wb]
            i += 1
            # Skip the wrapper's own flags (including value-taking ones like sudo -u root / env -u VAR)
            while i < len(words):
                t = words[i]
                if t == "--":
                    i += 1
                    break
                script = None
                if wb == "env" and (t == "--split-string" or t.startswith("--split-string=")):
                    script, i = (t.split("=", 1)[1], i + 1) if "=" in t else \
                        ((words[i + 1] if i + 1 < len(words) else ""), i + 2)
                elif wb == "env" and t.startswith("-") and not t.startswith("--") and "S" in t:
                    # a short cluster like -iS or -vS'cmd': letters before S are flags (u/C take a value)
                    k = t.index("S")
                    if not set(t[1:k]) & {"u", "C"}:
                        rest = t[k + 1:]
                        script, i = (rest, i + 1) if rest else \
                            ((words[i + 1] if i + 1 < len(words) else ""), i + 2)
                if script is not None:
                    # env -S 'cmd args' splits its value into the command line: check it as a script
                    return ["sh", "-c", " ".join([script] + [shlex.quote(w) for w in words[i:]])]
                if wb in WRAPPER_POSITIONALS and t in WRAPPER_POSITIONALS[wb]:
                    return []
                if t in val_opts:
                    i += 2
                elif t.startswith("-") or (wb == "timeout" and re.match(r"^\d+(\.\d+)?[smhd]?$", t)):
                    i += 1
                elif wb == "env" and re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", t):
                    i += 1
                elif wb in WRAPPER_POSITIONALS:
                    i += 1  # the mask, CPU list or priority; the command follows
                    break
                else:
                    break
        else:
            break
    return words[i:]


def real_command(words):
    """Drop env assignments, wrappers, and runners/pm-exec repeatedly; return (program, args)."""
    rest = list(words)
    for _ in range(6):
        rest = _strip_wrappers(rest)
        if not rest:
            return None, []
        prog = basename(rest[0])
        args = rest[1:]
        unwrapped = None
        if prog in RUNNERS and args:
            j = 0
            while j < len(args) and args[j].startswith("-") and args[j] != "--":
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
    rest = _strip_wrappers(rest)
    if not rest:
        return None, []
    return basename(rest[0]), rest[1:]


def vitest_limited(words, args, turbo=False):
    """vitest (directly or through turbo/pm scripts) runs with a worker limit of 1.

    Vitest 5 reads VITEST_MAX_WORKERS over its config; turbo passes it on only
    because the monorepo's turbo.json lists it in globalPassThroughEnv. On the
    server ~/.claude/settings.json "env" sets it to 1 for every Claude command.
    """
    if turbo:  # turbo hands only the arguments after `--` to the task
        args = args[args.index("--") + 1:] if "--" in args else []
    for idx, a in enumerate(args):
        if a in ("--maxWorkers=1", "--no-file-parallelism", "--fileParallelism=false"):
            return True
        if a == "--maxWorkers" and idx + 1 < len(args) and args[idx + 1] == "1":
            return True
    for idx, w in enumerate(words):  # env -u VITEST_MAX_WORKERS drops the inherited limit
        if w in ("--unset=VITEST_MAX_WORKERS", "-uVITEST_MAX_WORKERS") or (
                w in ("-u", "--unset") and words[idx + 1:idx + 2] == ["VITEST_MAX_WORKERS"]):
            return False
    assigned = [w.split("=", 1)[1] for w in words if w.startswith("VITEST_MAX_WORKERS=")]
    if assigned:  # an assignment in the command overrides the inherited environment
        return assigned[-1] == "1"
    return os.environ.get("VITEST_MAX_WORKERS") == "1"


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
    p = str(path).replace("\\", "/")
    m = MSYS_DRIVE_RE.match(p)
    if m:
        p = f"{m.group(1)}:{m.group(2) or '/'}"
    p = posixpath.normpath(p)
    if os.path.exists(p):                      # expands 8.3 short names (RUNNER~1) when the path is real
        p = os.path.realpath(p).replace("\\", "/")
    return p.lower()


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


def _parse_git(args, cwd):
    """Return (git_dir, subcommand, rest) skipping global git flags."""
    j = 0
    git_dir = cwd
    while j < len(args) and args[j].startswith("-"):
        if args[j] in {"-C", "-c", "--git-dir", "--work-tree"}:
            if args[j] == "-C" and j + 1 < len(args):
                git_dir = resolve_path(args[j + 1], git_dir)
            j += 1
        j += 1
    return git_dir, (args[j] if j < len(args) else None), args[j + 1:]


def _git_add_all(g_rest):
    """True for `git add -A`, `--all`, `.`, or `./` (including combined short flags like `-Av`)."""
    after_dd = False
    for a in g_rest:
        if not after_dd and a == "--":
            after_dd = True
            continue
        if not after_dd and a.startswith("--"):
            if a == "--all":
                return True
            continue
        if not after_dd and a.startswith("-") and len(a) > 1:
            if "A" in a[1:]:
                return True
            continue
        if a in (".", "./"):
            return True
    return False


def _is_worker_session(session_id=""):
    if os.environ.get("LACK_WORKER") == "1":
        return True
    if session_id and re.fullmatch(r"[A-Za-z0-9._-]+", session_id):
        return os.path.exists(os.path.join(BRAIN, ".local", "workers", session_id))
    return False


def ask_reason(words, prog, args, cwd):
    """Return why this simple command needs the owner's approval, or None."""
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
        git_dir, g_sub, g_rest = _parse_git(args, cwd)
        g_flags = "".join(a[1:] for a in g_rest if a.startswith("-") and not a.startswith("--"))
        g_plain = [a for a in g_rest if not a.startswith("-")]
        if g_sub in BRAIN_MERGE_SUBCMDS and not BRAIN_MERGE_EXEMPT.intersection(g_rest) and in_brain(git_dir):
            return BRAIN_MERGE_ASK
        if g_sub in BRAIN_REMOTE_SUBCMDS and any("origin/" in a or "FETCH_HEAD" in a for a in g_rest) \
                and (g_sub != "branch" or "f" in g_flags or "--force" in g_rest) and in_brain(git_dir):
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


def check(cmd, cwd=HOME, auto=False, worker=False):
    """Return (kind, message); kind is "block", "ask" or None. With auto (Claude Code auto mode) only
    GATE_ASKS still ask; blocks are unchanged."""
    heavy = None
    ask = None
    cur_cwd = cwd
    cwd_stack = []
    for kind, words in _segment_events(cmd):
        if kind == "sub_open":
            cwd_stack.append(cur_cwd)
            continue
        if kind == "sub_close":
            if cwd_stack:
                cur_cwd = cwd_stack.pop()
            continue
        if kind == "unchecked":
            return "block", (f"bash-guard: command could not be checked ({words}). "
                             "Simplify it (fewer nested shells, balanced quotes) and retry.")
        prog, args = real_command(words)
        if prog == "flock-unparsable":
            return "block", "bash-guard: unrecognized flock option; use -o, -w N, -n, -x, -s or -c."
        if not prog:
            continue
        if prog in ("cd", "pushd"):
            plain_cd = [a for a in args if not a.startswith("-")]
            if not plain_cd:
                cur_cwd = HOME
            elif plain_cd[0] != "-":
                cur_cwd = resolve_path(plain_cd[0], cur_cwd)
            continue
        if ask != REGISTRY_ASK:
            reason = ask_reason(words, prog, args, cur_cwd)
            if reason and (reason == REGISTRY_ASK or ask is None
                           or (reason in GATE_ASKS and ask not in GATE_ASKS)):
                ask = reason
        if prog == "lack-guard-probe":
            return "block", ("`lack-guard-probe` blocked: the guard is live (this command exists only to prove it).")
        if prog == "git":
            git_dir, g_sub, g_rest = _parse_git(args, cur_cwd)
            if g_sub == "add" and (SHARED_SERVER or in_brain(git_dir)) and _git_add_all(g_rest):
                return "block", ("`git add -A/--all/.` blocked: stage only the files you changed by name "
                                 "(parallel sessions and session-scoped brain commits depend on it).")
            if worker and g_sub in ("commit", "push") and in_brain(git_dir):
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
            if (prog == "vitest" or node_runs_vitest(prog, args)) and not vitest_limited(words, args):
                return "block", ("vitest blocked: run it with `--maxWorkers=1` (or VITEST_MAX_WORKERS=1); several "
                                 "sessions and live services share this server's RAM.")
            if prog == "turbo" and turbo_runs_tests(args) and not vitest_limited(words, args, turbo=True):
                return "block", ("turbo test blocked: prefix it with VITEST_MAX_WORKERS=1 (turbo.json passes it to "
                                 "vitest) or pass `-- --maxWorkers=1`.")
            if pm_runs_test_script(prog, args) and not vitest_limited(words, args):
                return "block", (f"`{prog} test/check` blocked: prefix it with `VITEST_MAX_WORKERS=1` "
                                 "(or pass `--maxWorkers=1`); several sessions and live services share this server's RAM.")
            if prog in ("playwright", "gradlew", "gradle", "jest", "vitest") \
                    or node_runs_vitest(prog, args) \
                    or (prog == "turbo" and turbo_runs_tests(args)) \
                    or pm_runs_test_script(prog, args):
                heavy = prog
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
