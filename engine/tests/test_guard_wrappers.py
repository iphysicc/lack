"""Generated adversarial wrapper test for the bash guard.

Every protected operation (a worker's push or commit in the brain, a lead's pull or merge in the brain, broad
staging, a test run without a worker limit) is wrapped in the shapes an agent can write: and-or chains with cd into
and out of the brain, pipelines with simple and compound elements, ( ) and { }, if/for/while/until/case, functions,
here-strings and heredocs into bash/sh/`env -C <brain> sh`, git -C, env -C and the wrappers env/command/nice/
timeout/exec, code after exit/return/break, case fallthrough, uncalled and recursive functions, `command -v`,
pushd/popd, conditional exports, printf into a shell, quoted and unbalanced parentheses (the flat fallback), and
commands started by xargs, find -exec, GNU parallel and watch, alone and two shapes deep. None may come out clean. Ordinary commands outside the brain in the same
shapes must not be blocked. The guard is loaded in process with a synthetic home; the whole file runs in seconds.
"""
import importlib.util
import itertools
import os
import shlex
import sys
import tempfile
import time
import unittest
from pathlib import Path

GUARD = Path(__file__).resolve().parent.parent / "guard" / "bash-guard.py"
# Platform-explicit: the same cases take about twice as long on a hosted Windows runner (11.9 s there against 5.5 s
# on Linux for the same candidate), so Windows gets twice the Linux limit.
TIME_LIMIT = 20.0 if os.name == "nt" else 10.0


ENV_KEYS = ("HOME", "USERPROFILE", "LACK_GUARD_SHARED_SERVER", "VITEST_MAX_WORKERS", "LACK_WORKER")


def load_guard(home):
    """Import the guard with HOME pointing at a synthetic home. The caller keeps that environment while checking
    (the guard expands ~ at call time) and restores it afterwards."""
    os.environ.update({"HOME": home, "USERPROFILE": home, "LACK_GUARD_SHARED_SERVER": "1"})
    os.environ.pop("VITEST_MAX_WORKERS", None)
    os.environ.pop("LACK_WORKER", None)
    spec = importlib.util.spec_from_file_location("bash_guard_wrappers_under_test", GUARD)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    mod.free_gb = lambda: None          # RAM on the test machine must not decide the outcome
    return mod


# Shapes around a command X (a complete command line, maybe a list). Each returns the wrapped line; a shape that
# binds tighter than `;` (a pipeline element, `!`) groups X first, so X keeps its meaning.
def q(x):
    return shlex.quote(x)


SHAPES = {
    "plain": lambda x: x,
    "and-before": lambda x: f"true && {x}",
    "or-before": lambda x: f"false || {x}",
    "seq-before": lambda x: f"echo start; {x}",
    "and-after": lambda x: f"{x} && echo done",
    "or-after": lambda x: f"{x} || echo failed",
    "pipe-out": lambda x: f"{x} | cat",
    "pipe-in": lambda x: f"echo hi | {{ {x}; }} | cat",
    "pipe-group": lambda x: f"{{ {x}; }} | cat",
    "pipe-sub": lambda x: f"( {x} ) | cat",
    "pipe-group-in": lambda x: f"echo hi | {{ {x}; }}",
    "subshell": lambda x: f"( {x} )",
    "group": lambda x: f"{{ {x}; }}",
    "if-then": lambda x: f"if true; then {x}; fi",
    "if-else": lambda x: f"if false; then :; else {x}; fi",
    "if-cond": lambda x: f"if {x}; then :; fi",
    "for": lambda x: f"for i in 1 2; do {x}; done",
    "while": lambda x: f"while true; do {x}; break; done",
    "until": lambda x: f"until false; do {x}; break; done",
    "case": lambda x: f"case a in a) {x};; esac",
    "function": lambda x: f"f() {{ {x}; }}; f",
    "negated": lambda x: f"! {{ {x}; }}",
    "background": lambda x: f"{x} & wait",
    "subst": lambda x: f"echo $({x})",
    "bash-c": lambda x: f"bash -c {q(x)}",
    "sh-lc": lambda x: f"sh -lc {q(x)}",
    "eval": lambda x: f"eval {q(x)}",
    "herestring": lambda x: f"bash <<< {q(x)}",
    "heredoc-quoted": lambda x: f"bash <<'EOF'\n{x}\nEOF",
    "heredoc": lambda x: f"sh <<EOF\n{x}\nEOF",
    "echo-pipe": lambda x: f"echo {q(x)} | bash",
    "printf-pipe": lambda x: f"printf '%s\\n' {q(x)} | sh",
    "cat-heredoc-pipe": lambda x: f"cat <<'EOF' | sh\n{x}\nEOF",
    # round 4: control flow the interpreter may treat as unreachable, fallthrough, lookups, the directory stack,
    # conditional exports, printf formats, quoted and unbalanced parentheses
    "exit-before": lambda x: f"exit 0; {x}",
    "return-before": lambda x: f"f() {{ return 0; {x}; }}; f",
    "break-before": lambda x: f"for i in 1; do break; {x}; done",
    "case-fall": lambda x: f"case a in a) : ;& b) {x};; esac",
    "case-test-next": lambda x: f"case a in a) : ;;& *) {x};; esac",
    "case-last-arm": lambda x: f"case a in b) : ;; a) {x}\nesac",
    "func-uncalled": lambda x: f"f() {{ {x}; }}",
    "func-recursive": lambda x: f"f() {{ {x}; test -e /nonexistent && f; }}; f",
    "command-v": lambda x: f"command -v exit >/dev/null; {x}",
    "pushd-popd": lambda x: f"pushd /tmp >/dev/null; popd >/dev/null; {x}",
    "cond-export": lambda x: f"false && export VITEST_MAX_WORKERS; VITEST_MAX_WORKERS=1; {x}",
    "printf-arg": lambda x: f"printf '%s' {q(x)} | bash",
    "quoted-paren": lambda x: f"echo ')' '(' ; {x}",
    "unbalanced": lambda x: f") ; {x}",
    # round 4b: programs that start commands of their own (the child's stdin is not the pipe for xargs/parallel)
    "xargs-c": lambda x: f"ls | xargs -n1 sh -c {q(x)}",
    "xargs-replace": lambda x: f"ls | xargs -r -I{{}} sh -c {q(x)}",
    "find-exec": lambda x: f"find . -maxdepth 0 -exec sh -c {q(x)} \\;",
    "parallel-args": lambda x: f"parallel ::: {q(x)}",
    "parallel-q": lambda x: f"ls | parallel -j2 -q sh -c {q(x)}",
    "watch": lambda x: f"watch -n1 {q(x)}",
    # round 5: replacement tokens fed literal input, stdin script paths, a conditional export with a value, a leading
    # redirection, a prefixed function call, clustered watch options, case inside $( )
    "xargs-token": lambda x: f"echo {q(x)} | xargs -I{{}} sh -c '{{}}'",
    "parallel-token": lambda x: f"parallel '{{}}' ::: {q(x)}",
    "dev-stdin": lambda x: f"bash /dev/stdin <<'R5END'\n{x}\nR5END",
    "cond-export-value": lambda x: f"false && export VITEST_MAX_WORKERS=1; VITEST_MAX_WORKERS=1; {x}",
    "lead-redir": lambda x: f"2>/dev/null {x}",
    "func-prefix": lambda x: f"f(){{ {x}; }}; A=1 f",
    "watch-cluster": lambda x: f"watch -tn 2 {q(x)}",
    "case-subst": lambda x: f"echo \"$(case a in a) {x};; esac)\"",
    # round 6: xargs batches (the line runs in a later child), a shell's `--` before its stdin operand, a
    # subshell's cd that must not leak
    "xargs-batch": lambda x: f"printf '%s\\n' 'ls' {q(x)} | xargs -d '\\n' -n1 sh -c",
    "dev-stdin-dashdash": lambda x: f"bash -e -- /dev/stdin <<'R6END'\n{x}\nR6END",
    "subshell-cd": lambda x: f"(cd /tmp && ls); {x}",
    # round 7: xargs -I strips the quotes around each input line (one line: a multi-line value leaves a quote open
    # on its first line, and xargs refuses that input and runs nothing, so such lines are kept as they are)
    "xargs-quoted": lambda x: x if "\n" in x else f"printf '\"%s\"\\n' {q(x)} | xargs -I{{}} sh -c '{{}}'",
}
# Shapes used for the second layer (a smaller set keeps the product fast).
SHAPES2 = ["or-after", "pipe-group", "subshell", "if-else", "while", "function", "bash-c", "eval", "herestring",
           "echo-pipe"]

# Wrappers in front of a simple command.
WRAPPERS = ["", "env ", "env FOO=1 ", "command ", "nice ", "nice -n 5 ", "timeout 10 ", "exec ", "nice env "]


def brain_entries(cmd):
    """Ways to run `git <cmd>` with the brain as its repository (cmd is the part after `git`): (line, deep) where
    deep lines are also wrapped two shapes deep."""
    out = []
    for w in WRAPPERS:
        g = f"{w}git {cmd}"
        out += [(f"cd ~/lack; {g}", not w), (f"{w}git -C ~/lack {cmd}", not w), (f"env -C ~/lack {g}", False)]
    g = f"git {cmd}"
    out += [(line, True) for line in (
        f"cd ~/lack && {g}",
        f"cd ~/lack && echo ok || cd /tmp; {g}",
        f"cd ~/lack; {{ cd /tmp; }} | cat; {g}",
        f"cd ~/lack; if false; then cd /tmp; fi; {g}",
        f"cd ~/lack; while false; do cd /tmp; done; {g}",
        f"cat <<EOF | env -C ~/lack sh\n{g}\nEOF",
    )]
    out += [(line, False) for line in (
        f"cd ~/lack || exit; {g}",
        f"pushd ~/lack; {g}",
        f"cd ~/lack; ( cd /tmp ); {g}",
        f"cd ~/lack; for d in a; do cd /tmp; done; {g}",
        f"cd ~/lack; cd /tmp & {g}",
        f"cd /tmp && cd ~/lack; {g}",
        f"cd ~/web/site; cd ~/lack; {g}",
        f"env -C ~/lack sh <<< {q(g)}",
        f"echo {q(g)} | env -C ~/lack bash",
    )]
    return out


def anywhere_entries(cmd):
    """Ways to run cmd (no repository needed): (line, deep)."""
    out = [(f"{w}{cmd}", not w) for w in WRAPPERS]
    out += [(f"cd ~/web/site; {cmd}", False), (f"cd ~/lack && {cmd}", False),
            (f"export VITEST_MAX_WORKERS=4; {cmd}", True)]
    return out


# Protected operations: (name, command lines, worker session).
def protected():
    return [
        ("worker push", brain_entries("push"), True),
        ("worker commit", brain_entries("commit -m x"), True),
        ("lead pull", brain_entries("pull"), False),
        ("lead merge", brain_entries("merge origin/main"), False),
        ("add -A", anywhere_entries("git add -A"), False),
        ("add .", anywhere_entries("git add ."), False),
        ("vitest", anywhere_entries("vitest run"), False),
        ("pnpm test", anywhere_entries("pnpm test"), False),
    ]


ORDINARY = ["git status", "git add app/x.ts", "ls", "npm test -- --maxWorkers=1"]


def ordinary_entries(cmd):
    out = [(f"{w}{cmd}", False) for w in WRAPPERS]
    out += [(f"cd ~/web/site; {cmd}", True), (f"cd ~/web/site && {cmd}", False),
            (f"cd ~/web/site || exit; {cmd}", False), (f"env -C ~/web/site {cmd}", False)]
    if cmd.startswith("git "):
        out.append((f"git -C ~/web/site {cmd[4:]}", False))
    return out


class GuardWrappers(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._saved = {k: os.environ.get(k) for k in ENV_KEYS}
        cls._tmp = tempfile.TemporaryDirectory()
        home = os.path.realpath(cls._tmp.name)
        for d in ("lack/.local", "web/site"):
            os.makedirs(os.path.join(home, d))
        cls.home = home
        cls.guard = load_guard(home)
        cls.started = time.monotonic()

    @classmethod
    def tearDownClass(cls):
        for k, v in cls._saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        cls._tmp.cleanup()

    def lines(self, entries):
        for e, deep in entries:
            for name, shape in SHAPES.items():
                yield f"{name}", shape(e)
            if deep:
                for a, b in itertools.product(SHAPES2, SHAPES2):
                    yield f"{a}+{b}", SHAPES[b](SHAPES[a](e))

    def test_protected_never_clean(self):
        leaks, count = [], 0
        for name, entries, worker in protected():
            for shape, line in self.lines(entries):
                count += 1
                kind, _ = self.guard.check(line, "/tmp", worker=worker)
                if kind is None:
                    leaks.append(f"{name} [{shape}]: {line!r}")
        self.assertGreater(count, 8000)
        self.assertEqual(leaks[:20], [], f"{len(leaks)} of {count} protected lines came out clean")

    def test_ordinary_not_blocked(self):
        blocked, count = [], 0
        site = os.path.join(self.home, "web", "site")
        for cmd in ORDINARY:
            for worker in (False, True):
                for shape, line in self.lines(ordinary_entries(cmd)):
                    count += 1
                    kind, msg = self.guard.check(line, site, worker=worker)
                    if kind == "block":
                        blocked.append(f"{cmd} [{shape}{' worker' if worker else ''}]: {line!r}: {msg}")
        self.assertEqual(blocked[:20], [], f"{len(blocked)} of {count} ordinary lines were blocked")

    def test_zz_time(self):
        took = time.monotonic() - self.started
        print(f"\ntest_zz_time: generated wrapper test took {took:.2f}s (limit {TIME_LIMIT:.0f}s)", file=sys.stderr)
        self.assertLess(took, TIME_LIMIT, f"the generated wrapper test took {took:.1f}s")


if __name__ == "__main__":
    unittest.main()
