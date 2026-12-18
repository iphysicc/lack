#!/usr/bin/env python3
"""Subprocess test matrix for bash-guard.py."""
import json
import os
import subprocess
import sys

GUARD = os.path.join(os.path.dirname(os.path.abspath(__file__)), "bash-guard.py")

# (command, expected_outcome)
# Outcomes: "block", "ask", "ask-registry", "clean"
# Suffix "@brain" runs with the brain as cwd. The cases run under a temporary HOME whose
# lack/.local/guard-protected lists ~/web, ~/medya and ~/vpn, with shared-server mode on (see main()).
CASES = [
    # --- Publish / unpublish / deprecate variations ---
    ("npm publish", "ask-registry"),
    ("npm --prefix x publish", "ask-registry"),
    ("npm --prefix=x --workspace=pkg publish", "ask-registry"),
    ("npm -w pkg --registry https://registry.npmjs.org publish", "ask-registry"),
    ("npm unpublish my-pkg@1.0.0", "ask-registry"),
    ("npm --userconfig /tmp/.npmrc deprecate my-pkg@1.0.0 'old'", "ask-registry"),
    ("pnpm -C pkg -F app publish", "ask-registry"),
    ("pnpm --filter app publish", "ask-registry"),
    ("pnpm -r publish", "ask-registry"),
    ("pnpm -r --filter app publish", "ask-registry"),
    ("pnpm -w publish", "ask-registry"),
    ("pnpm recursive --filter app publish", "ask-registry"),
    ("pnpm run publish", "ask-registry"),
    ("pnpm -C pkg -F app run publish", "ask-registry"),
    ("yarn publish", "ask-registry"),
    ("yarn --cwd pkg publish", "ask-registry"),
    ("yarn npm publish", "ask-registry"),
    ("yarn workspace app npm publish", "ask-registry"),
    ("yarn workspace app publish", "ask-registry"),
    ("yarn --cwd repo workspace @scope/app npm publish --tag beta", "ask-registry"),
    ("yarn workspaces foreach -A -pt npm publish", "ask-registry"),
    ("yarn workspaces foreach --include pkg-a --exclude pkg-b npm publish", "ask-registry"),
    ("bun --cwd x publish", "ask-registry"),
    ("bun --cwd x --config bunfig.toml publish", "ask-registry"),
    ("env NPM_TOKEN=abc npm --prefix pkg publish", "ask-registry"),
    ("pnpm exec npm --prefix pkg publish", "ask-registry"),
    ("npx npm publish", "ask-registry"),

    # --- False-positive checks ---
    ("npm run build -- publish", "clean"),
    ("pnpm --filter app run build -- publish", "clean"),
    ("yarn run build -- deprecate", "clean"),
    ("bun run build -- unpublish", "clean"),
    ("npm run deprecate-check", "clean"),
    ("npm pack", "clean"),
    ("pnpm publish-docs", "clean"),
    ("npm run build publish", "clean"),
    ("npm install publish", "ask-registry"),  # positional fallback check (old behaviour), errs on the safe side
    ("pnpm -C publish build", "ask-registry"),  # positional fallback check (old behaviour), errs on the safe side
    ("npm -w publish build", "ask-registry"),  # positional fallback check (old behaviour), errs on the safe side
    ("yarn workspace publish build", "clean"),
    ("bun --cwd publish run build", "ask-registry"),  # positional fallback check (old behaviour), errs on the safe side
    ("echo yarn publish", "clean"),
    ("./publish yarn", "clean"),

    # --- Chain priority (registry beats other ask reasons; block beats all) ---
    ("git reset --hard && npm publish", "ask-registry"),
    ("git push --force; pnpm -C pkg -F app publish", "ask-registry"),
    ("rm -rf ~/web/foo && yarn workspace app npm publish", "ask-registry"),
    ("npm publish && git reset --hard", "ask-registry"),
    ("git reset --hard && git push --force", "ask"),
    ("git reset --hard && npm publish && pkill node", "block"),

    # --- Existing rules regression checks ---
    ("pkill -f vite", "block"),
    ("flock /tmp/x.lock pkill node", "block"),
    ("flock -o -w 1800 /tmp/x.lock pkill node", "block"),
    ("flock -o /tmp/x.lock -c 'pkill node'", "block"),
    ("flock --command='pkill node' /tmp/x.lock", "block"),
    ("flock -n /tmp/x.lock -- pkill node", "block"),
    ("timeout 60 flock /tmp/x.lock npm publish", "ask-registry"),
    ("flock /tmp/x.lock echo ok", "clean"),
    ("flock 9", "clean"),
    ("flock -nw 5 /tmp/x.lock pkill node", "block"),
    ("flock -xw 5 /tmp/x.lock npm publish", "ask-registry"),
    ("flock -nE 3 /tmp/x.lock pkill node", "block"),
    ("flock -w5 /tmp/x.lock pkill node", "block"),
    ("flock --wai 5 /tmp/x.lock pkill node", "block"),
    ("flock --time 5 /tmp/x.lock pkill node", "block"),
    ("flock --conflict 3 /tmp/x.lock pkill node", "block"),
    ("flock --wait=5 /tmp/x.lock pkill node", "block"),
    ("flock -nc 'pkill node' /tmp/x.lock", "block"),
    ("flock -q /tmp/x.lock echo ok", "block"),
    ("flock 9 pkill node", "block"),
    ("flock f -c \"flock f -c \\\"flock f -c 'flock f -c pkill'\\\"\"", "block"),
    ("bash -c 'bash -c \"bash -c \\\"bash -c pkill\\\"\"'", "block"),
    ("env 'X=\n#' pkill node", "block"),
    ("env -S 'pkill node'", "block"),
    ("env -i -S 'pkill node'", "block"),
    ("env --split-string='pkill node'", "block"),
    ("setsid pkill node", "block"),
    ("stdbuf -oL pkill node", "block"),
    ("ionice -c 3 pkill node", "block"),
    ("env VITEST_MAX_WORKERS=8 vitest run", "block"),
    ("VITEST_MAX_WORKERS=4 vitest run", "block"),
    ("VITEST_MAX_WORKERS=1 vitest run", "clean"),
    ("env -S 'echo ok'", "clean"),
    ("ls -la  # let's see", "clean"),
    ("DB=\"$(grep '^X=' f | tr -d '\"')\"; echo \"$DB\"", "clean"),
    ("npm run build # won't take long", "clean"),
    ("awk '{print $1}' f # it's", "clean"),
    ("echo \"a\" # it's", "clean"),
    ("git commit -m \"fix\n#123 closes\"", "clean"),
    ("echo ${x#pre} $# a#b", "clean"),
    ("ls # it's\npkill node", "block"),
    ("x 'q\n#' ; pkill node", "block"),
    ("echo \"a\n# \" ; pkill node", "block"),
    ("echo $'it\\'s' # c\npkill node", "block"),
    ("taskset 0x1 pkill node", "block"),
    ("echo `echo #`; pkill node", "block"),
    ("x=`echo #` ; pkill node", "block"),
    ("echo \"`echo #`\"; pkill node", "block"),
    ("echo a\\\n#x; pkill node", "block"),
    ("echo `date` # it's", "clean"),
    ("cat <<'EOF' | sh\npkill node\nEOF", "block"),
    ("bash <<EOF\npkill node\nEOF", "block"),
    ('bash -c \'bash -c \'"\'"\'bash -c \'"\'"\'"\'"\'"\'"\'"\'"\'cat <<EOF | sh\npkill node\nEOF\'"\'"\'"\'"\'"\'"\'"\'"\'\'"\'"\'\'', "block"),
    ("cat > /tmp/x.sh <<'EOF'\npkill node\nEOF", "clean"),
    ("chrt -T 100 -D 200 -d 0 pkill node", "block"),
    ("taskset -c 0 pkill node", "block"),
    ("taskset -p 0x1 1234", "clean"),
    ("chrt -f 10 pkill node", "block"),
    ("chrt 10 pkill node", "block"),
    ("chrt -p 1234", "clean"),
    ("env -iS 'pkill node'", "block"),
    ("env -vS'pkill node'", "block"),
    ("env -u VITEST_MAX_WORKERS vitest run", "block"),
    ("env --unset=VITEST_MAX_WORKERS vitest run", "block"),
    ("flock -e /tmp/x.lock pkill node", "block"),
    ("flock -e /tmp/x.lock echo ok", "clean"),
    ("jest", "block"),
    ("jest --maxWorkers=1", "clean"),
    ("pnpm test", "block"),
    ("VITEST_MAX_WORKERS=1 pnpm test", "clean"),
    ("git push --force", "ask"),
    ("rm -rf ~/web/app", "ask"),
    ("rm -rf ~/web/app/node_modules", "clean"),
    ("rm -r /tmp/x", "clean"),
    ("ls -la", "clean"),

    # --- 2026-11-28 hardening regressions ---
    ("rm -rf ~", "ask"),
    ("rm -rf $HOME", "ask"),
    ("rm -rf /", "ask"),
    ("if true; then pkill node; fi", "block"),
    ("for i in 1; do rm -rf ~/web/site; done", "ask"),
    ("if true; then npm publish; fi", "ask-registry"),
    ("/usr/bin/env pkill node", "block"),
    ("/usr/bin/sudo pkill node", "block"),
    ("/usr/bin/timeout 5 npm publish", "ask-registry"),
    ("cat <<EOF && pkill node\nhello\nEOF", "block"),
    ("cat <<EOF && npm publish\nhello\nEOF", "ask-registry"),
    ("npx env pkill node", "block"),
    ("pnpm exec timeout 5 npm publish", "ask-registry"),
    ("yarn dlx npm publish", "ask-registry"),
    ("yarn test", "block"),
    ("VITEST_MAX_WORKERS=1 yarn test", "clean"),
    ("VITEST_MAX_WORKERS=8 vitest run", "block"),
    ("VITEST_MAX_WORKERS= vitest run", "block"),
    ("git push origin +main", "ask"),
    ("echo $(pkill node)", "block"),
    ("echo `pkill node`", "block"),
    ("echo 'pkill node'", "clean"),
    ("pg_restore -Fc -d mydb dump.pg", "clean"),
    ("pg_restore -F c -d mydb dump.pg", "clean"),
    ("pg_restore -c -d mydb dump.pg", "ask"),
    ("pg_restore --clean -d mydb dump.pg", "ask"),
    ("cat <<EOF > /tmp/x.sql\nDROP TABLE foo;\nEOF\npsql -c 'SELECT 1'", "clean"),
    ("psql -c 'DROP TABLE foo;'", "ask"),
    ("rm -rf ~/medya/test", "ask"),
    ("rm -rf ~/vpn/test", "ask"),
    # --- Inline shell scripts: bash -c / sh -lc / eval ---
    ("bash -c 'pkill -f vite'", "block"),
    ("sh -lc \"killall node\"", "block"),
    ("sudo bash -c 'pkill node'", "block"),
    ("timeout 5 bash -c 'echo a; pkill x'", "block"),
    ("bash -o pipefail -c 'jest'", "block"),
    ("bash -c 'npm publish'", "ask-registry"),
    ("bash -c \"rm -rf ~/web/app\"", "ask"),
    ("eval 'pkill node'", "block"),
    ("eval psql -c \"'DROP TABLE foo;'\"", "ask"),
    ("bash -c 'bash -c \"pkill x\"'", "block"),
    ("bash -c 'echo ok && ls'", "clean"),
    ("bash script.sh -c pkill", "clean"),
    ("bash -n hooks/x.sh", "clean"),
    ("echo \"bash -c 'pkill x'\"", "clean"),
    # --- lack approve asks the human (it merges remote rules/skills/engine code) ---
    ("lack approve remote abc12345", "ask"),
    ("lack.py approve remote abc12345", "ask"),
    ("sh ~/lack/engine/lack approve remote abc12345", "ask"),
    ("bash engine/lack approve remote abc12345", "ask"),
    ("python3 ~/lack/engine/lack.py approve remote abc12345", "ask"),
    ("env LACK_HOST=x sh ~/lack/engine/lack approve remote abc12345", "ask"),
    ("sudo -u alice timeout 20 sh ~/lack/engine/lack approve remote abc12345", "ask"),
    ("sh ~/lack/engine/lack update --apply abc12345", "ask"),
    ("sh ~/lack/engine/lack update --apply=abc12345", "ask"),
    ("sh ~/lack/engine/lack update", "clean"),
    ("sh ~/lack/engine/lack update --skip abc12345", "clean"),
    ("cd ~/lack && ./engine/lack approve remote abc12345", "ask"),
    ("bash -c 'sh ~/lack/engine/lack approve remote abc12345'", "ask"),
    ("lack sync && lack approve remote abc12345", "ask"),
    ("lack sync", "clean"),
    ("lack check", "clean"),
    ("lack review", "clean"),
    ("lack review --ack", "clean"),
    ("sh ~/lack/engine/lack sync --quick", "clean"),
    ("grep approve file", "clean"),
    ("echo lack approve remote abc12345", "clean"),

    # --- a hand merge inside the brain asks the human (lack sync does merges) ---
    ("git -C ~/lack merge origin/main", "ask"),
    ("git -C ~/lack pull", "ask"),
    ("git -C ~/lack pull --ff-only", "ask"),
    ("git -C ~/lack rebase origin/main", "ask"),
    ("git -C ~/lack cherry-pick abc1234", "ask"),
    ("git -C $HOME/lack/engine merge origin/main", "ask"),
    ("cd ~/lack && git merge origin/main", "ask"),
    ("cd ~/lack/rules && git pull", "ask"),
    ("git merge origin/main", "ask@brain"),
    ("git pull", "ask@brain"),
    ("git -C . rebase origin/main", "ask@brain"),
    ("git -C ~/lack -c merge.ff=false merge origin/main", "ask"),
    ("sudo git -C ~/lack merge origin/main", "ask"),
    ("bash -c 'git -C ~/lack pull'", "ask"),
    ("git merge origin/main", "clean"),
    ("git pull", "clean"),
    ("git -C ~/web/site merge origin/main", "clean"),
    ("git -C ~/lack status", "clean"),
    ("git -C ~/lack log", "clean"),
    ("git -C ~/lack merge --abort", "clean"),
    ("git -C ~/lack rebase --abort", "clean"),
    ("git -C ~/lack diff", "clean"),
    ("git -C ~/lack fetch", "clean"),
    ("(cd ~/lack && git status); git merge origin/main", "clean"),

    # --- ending or resuming a merge in the brain is not a new merge ---
    ("git -C ~/lack merge --continue", "clean"),
    ("git -C ~/lack rebase --continue", "clean"),
    ("git -C ~/lack rebase --skip", "clean"),
    ("git -C ~/lack cherry-pick --continue", "clean"),
    ("git -C ~/lack cherry-pick --skip", "clean"),
    ("git -C ~/lack merge --quit", "clean"),
    ("git -C ~/lack cherry-pick --quit", "clean"),
    ("git -C ~/lack merge origin/main", "ask"),

    # --- remote content must not reach the brain around the approval gate ---
    ("git -C ~/lack checkout origin/main -- rules/", "ask"),
    ("git -C ~/lack checkout FETCH_HEAD -- skills", "ask"),
    ("git -C ~/lack restore --source origin/main rules", "ask"),
    ("git -C ~/lack restore --source=origin/main engine", "ask"),
    ("git -C ~/lack switch -C main origin/main", "ask"),
    ("git -C ~/lack reset --soft origin/main", "ask"),
    ("git -C ~/lack reset --keep FETCH_HEAD", "ask"),
    ("git -C ~/lack branch -f main origin/main", "ask"),
    ("git -C ~/lack branch --force main FETCH_HEAD", "ask"),
    ("git -C ~/lack update-ref refs/heads/main origin/main", "ask"),
    ("cd ~/lack && git checkout origin/main -- notes", "ask"),
    ("git checkout origin/main -- rules", "ask@brain"),
    ("sudo git -C ~/lack restore --source origin/main .", "ask"),
    ("bash -c 'git -C ~/lack checkout origin/main -- rules'", "ask"),
    ("git -C ~/lack checkout main", "clean"),
    ("git -C ~/lack checkout -- notes/x.md", "clean"),
    ("git -C ~/lack restore notes/x.md", "clean"),
    ("git -C ~/lack switch main", "clean"),
    ("git -C ~/lack branch feature", "clean"),
    ("git -C ~/lack branch -f feature HEAD", "clean"),
    ("git -C ~/lack branch -r", "clean"),
    ("git -C ~/lack update-ref refs/heads/x HEAD", "clean"),
    ("git -C ~/lack diff origin/main", "clean"),
    ("git -C ~/lack log origin/main..HEAD", "clean"),
    ("git -C ~/lack show origin/main:rules/x.md", "clean"),
    ("git -C ~/lack fetch origin", "clean"),
    ("git -C ~/web/site checkout origin/main", "clean"),
    ("git -C ~/web/site reset --soft origin/main", "clean"),
    ("git checkout origin/main", "clean"),

    # --- `approve_remote` as plain text is not lack approve; only inline code that names it is ---
    ("python3 -m unittest discover -k approve_remote", "clean"),
    ("python3 -m unittest -k approve_remote", "clean"),
    ("python -m pytest -k approve_remote", "clean"),
    ("python3 tests/run.py approve_remote", "clean"),
    ("grep -rn approve_remote engine", "clean"),
    ("python3 -c 'print(1)'", "clean"),
    ("python3 -c 'from lacklib import sync; sync.approve_remote(b, \"abc\")'", "ask"),
    ("python3 -I -c 'import lacklib.sync as s; s.approve_remote(1, 2)'", "ask"),
    ("python3 -Ic 'import lacklib.sync as s; s.approve_remote(1, 2)'", "ask"),

    # --- Non-ASCII input (a Windows console code page must not break the guard) ---
    ("git commit -m \"fix \u201cquoted\u201d title\"", "clean"),
    ("echo \"\u2190 back\"", "clean"),
]


def run_guard(cmd, env, cwd="/tmp", mode=None):
    # Raw UTF-8 bytes on stdin, as the harness sends them; non-ASCII cases run under a legacy console code page.
    data = {"tool_input": {"command": cmd}, "cwd": cwd}
    if mode:
        data["permission_mode"] = mode
    payload = json.dumps(data, ensure_ascii=False).encode("utf-8")
    if not cmd.isascii():
        env = dict(env, PYTHONIOENCODING="cp1254")
    proc = subprocess.run(
        [sys.executable, GUARD],
        input=payload,
        capture_output=True,
        env=env,
        timeout=10,
    )
    proc.stdout = proc.stdout.decode("utf-8", errors="replace")
    proc.stderr = proc.stderr.decode("utf-8", errors="replace")
    if proc.returncode == 2 and proc.stderr.strip():
        return "block", proc.stderr.strip()
    if proc.returncode == 0 and not proc.stdout.strip():
        return "clean", ""
    if proc.returncode == 0:
        data = json.loads(proc.stdout)
        out = data.get("hookSpecificOutput", {})
        if out.get("permissionDecision") == "ask":
            reason = out.get("permissionDecisionReason", "")
            if "npm registry:" in reason:
                return "ask-registry", reason
            return "ask", reason
    return f"unexpected(rc={proc.returncode})", f"stdout={proc.stdout!r} stderr={proc.stderr!r}"


# --- brain-merge rule with Windows-style and MSYS-style cwd strings, on every platform ---
# The guard's path helpers branch on os.name (MSYS drive paths only exist on Windows). These cases load the guard
# in-process and give it a stand-in `os` whose name is "nt" and whose path module is ntpath (a pure-string module
# that runs anywhere), with a Windows HOME and BRAIN. Only the string logic is covered: real file-system lookups
# (8.3 short-name expansion through realpath) cannot run off Windows.
WIN_HOME = "C:\\Users\\name"
BRAIN_CWD_CASES = [
    # (command, cwd, expected "ask" or None)
    ("git merge origin/main", "C:\\Users\\name\\lack", "ask"),
    ("git pull", "C:/Users/name/lack", "ask"),
    ("git pull", "/c/Users/name/lack", "ask"),
    ("git rebase origin/main", "/c/Users/name/lack/rules", "ask"),
    ("git cherry-pick abc123", "c:\\users\\NAME\\Lack\\engine", "ask"),
    ("git merge origin/main", "C:\\Users\\name\\lack\\", "ask"),
    ("git -C /c/Users/name/lack merge origin/main", "C:\\Users\\name\\web", "ask"),
    ("cd /c/Users/name/lack && git pull", "C:\\Users\\name\\web", "ask"),
    ("git merge --abort", "C:\\Users\\name\\lack", None),
    ("git merge --continue", "C:\\Users\\name\\lack", None),
    ("git rebase --skip", "/c/Users/name/lack", None),
    ("git checkout origin/main -- rules", "C:\\Users\\name\\lack", "ask"),
    ("git restore --source origin/main rules", "/c/Users/name/lack/notes", "ask"),
    ("git -C /c/Users/name/lack reset --soft FETCH_HEAD", "C:\\Users\\name\\web", "ask"),
    ("git checkout origin/main", "C:\\Users\\name\\web", None),
    ("git checkout main", "C:\\Users\\name\\lack", None),
    ("git status", "/c/Users/name/lack", None),
    ("git pull", "C:\\Users\\name\\web\\app", None),
    ("git pull", "/c/Users/name/web", None),
    ("git pull", "C:\\Users\\name\\lackey", None),          # sibling with the brain name as a prefix
    ("git pull", "/c/Users/name/lack-old", None),
    ("git pull", "D:\\Users\\name\\lack", None),             # another drive
]


def run_brain_cwd_cases():
    import importlib.util
    import ntpath
    import types
    spec = importlib.util.spec_from_file_location("bash_guard_under_test", GUARD)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    fake_os = types.SimpleNamespace(**{k: getattr(os, k) for k in dir(os) if not k.startswith("__")})
    fake_os.name, fake_os.path, fake_os.sep = "nt", ntpath, "\\"
    mod.os = fake_os
    mod.HOME = WIN_HOME
    mod.BRAIN = ntpath.normpath(ntpath.join(WIN_HOME, "lack"))
    failures = []
    for cmd, cwd, expected in BRAIN_CWD_CASES:
        kind, detail = mod.check(cmd, cwd)
        if kind != expected:
            failures.append((f"{cmd!r} [cwd={cwd}]", str(expected), str(kind), detail or ""))
    return len(BRAIN_CWD_CASES), failures


ALWAYS = [("lack-guard-probe", "block"), ("echo lack-guard-probe", "clean")]
SHARED_ONLY = [("pkill node", "block"), ("killall node", "block"), ("npx jest", "block"), ("vitest run", "block")]


def main():
    import shutil
    import tempfile
    # realpath: on Windows the temp dir can carry an 8.3 short name (RUNNER~1) that a real home never has
    home = os.path.realpath(tempfile.mkdtemp(prefix="guard-home-"))
    try:
        os.makedirs(os.path.join(home, "lack", ".local"))
        with open(os.path.join(home, "lack", ".local", "guard-protected"), "w", encoding="utf-8") as f:
            f.write("# test roots\n~/web\n~/medya\n~/vpn\n")
        return _run(home)
    finally:
        shutil.rmtree(home, ignore_errors=True)


def _run(home):
    env = os.environ.copy()
    env.pop("VITEST_MAX_WORKERS", None)
    env.pop("LACK_GUARD_SHARED_SERVER", None)
    env["HOME"] = env["USERPROFILE"] = home
    failures = []

    # Without shared-server mode the process and resource rules are off.
    for cmd, _ in SHARED_ONLY:
        actual, detail = run_guard(cmd, env)
        if actual != "clean":
            failures.append((cmd + " [shared-server off]", "clean", actual, detail))
    for cmd, expected in ALWAYS:
        actual, detail = run_guard(cmd, env)
        if actual != expected:
            failures.append((cmd + " [shared-server off]", expected, actual, detail))
    env["LACK_GUARD_SHARED_SERVER"] = "1"

    # On Windows "/" is not an ancestor of the C:\ home, so `rm -rf /` only asks on posix hosts.
    run_cases = [c for c in CASES if not (os.name == "nt" and c[0] == "rm -rf /")]
    for cmd, expected in run_cases:
        cwd = "/tmp"
        if expected == "ask@brain":      # the hook's cwd is the brain
            expected, cwd = "ask", os.path.join(home, "lack")
        actual, detail = run_guard(cmd, env, cwd=cwd)
        if actual != expected:
            failures.append((cmd, expected, actual, detail))

    # Subshell cd must not leak cwd outside (...)
    sub_actual, sub_detail = run_guard("(cd /tmp && echo hi); rm -rf .", env, cwd=os.path.join(home, "web", "site"))
    if sub_actual != "ask":
        failures.append(("(cd /tmp && echo hi); rm -rf . [cwd=~/web/site]", "ask", sub_actual, sub_detail))

    # Auto mode: only the brain gates and npm publish still ask; blocks stay; other modes unchanged.
    auto_cases = [
        ("rm -rf ~/web/site", "/tmp", "clean"),
        ("git push --force origin main", "/tmp", "clean"),
        ("psql -c 'DROP TABLE x'", "/tmp", "clean"),
        ("lack approve remote abc123", "/tmp", "ask"),
        ("rm -rf ~/web/site && lack approve remote abc123", "/tmp", "ask"),
        ("lack update --apply", "/tmp", "ask"),
        ("git pull", os.path.join(home, "lack"), "ask"),
        ("git checkout origin/main -- rules", os.path.join(home, "lack"), "ask"),
        ("npm publish", "/tmp", "ask-registry"),
        ("pkill node", "/tmp", "block"),
        ("npx vitest run", "/tmp", "block"),
    ]
    for cmd, cwd, expected in auto_cases:
        actual, detail = run_guard(cmd, env, cwd=cwd, mode="auto")
        if actual != expected:
            failures.append((cmd + " [auto]", expected, actual, detail))
    for mode in ("default", "bypassPermissions", "acceptEdits"):
        actual, detail = run_guard("rm -rf ~/web/site", env, mode=mode)
        if actual != "ask":
            failures.append((f"rm -rf ~/web/site [{mode}]", "ask", actual, detail))

    cwd_total, cwd_failures = run_brain_cwd_cases()
    failures.extend(cwd_failures)

    # git add -A/--all/. blocked in shared-server mode (or inside brain); explicit paths allowed.
    add_cases = [
        ("git add -A", "/tmp", "block"),
        ("git add --all", "/tmp", "block"),
        ("git add .", "/tmp", "block"),
        ("git add ./", "/tmp", "block"),
        ("git add -Av", "/tmp", "block"),
        ("git add -- .", "/tmp", "block"),
        ("git add src/foo.py", "/tmp", "clean"),
        ("git add -u", "/tmp", "clean"),
        ("git add -A", os.path.join(home, "lack"), "block"),
    ]
    for cmd, cwd, expected in add_cases:
        actual, detail = run_guard(cmd, env, cwd=cwd)
        if actual != expected:
            failures.append((cmd + " [add]", expected, actual, detail))
    # Outside shared-server mode, git add -A is allowed outside the brain, still blocked inside it.
    non_shared_env = dict(env, LACK_GUARD_SHARED_SERVER="0")
    for cmd, cwd, expected in (("git add -A", "/tmp", "clean"), ("git add -A", os.path.join(home, "lack"), "block")):
        actual, detail = run_guard(cmd, non_shared_env, cwd=cwd)
        if actual != expected:
            failures.append((cmd + " [non-shared]", expected, actual, detail))

    # Worker sessions (LACK_WORKER=1) cannot commit/push in the brain or run sync/approve/update.
    worker_env = dict(env, LACK_WORKER="1")
    worker_cases = [
        ("git commit -m test", os.path.join(home, "lack"), "block"),
        ("git push origin main", os.path.join(home, "lack"), "block"),
        ("git -C ~/lack commit -m test", "/tmp", "block"),
        ("lack sync", "/tmp", "block"),
        ("sh ~/lack/engine/lack sync", "/tmp", "block"),
        ("lack approve remote abc", "/tmp", "block"),
        ("lack update", "/tmp", "block"),
        ("lack check", "/tmp", "clean"),
        ("lack recall polar", "/tmp", "clean"),
        ("git commit -m test", "/tmp", "clean"),
    ]
    for cmd, cwd, expected in worker_cases:
        actual, detail = run_guard(cmd, worker_env, cwd=cwd)
        if actual != expected:
            failures.append((cmd + " [worker]", expected, actual, detail))

    # Marker-file worker (no LACK_WORKER env) is also blocked.
    marker = os.path.join(home, "lack", ".local", "workers", "wk-123")
    os.makedirs(os.path.dirname(marker), exist_ok=True)
    open(marker, "w").close()
    try:
        p = subprocess.run(
            [sys.executable, GUARD],
            input=json.dumps({"tool_input": {"command": "lack sync"}, "cwd": "/tmp", "session_id": "wk-123"}),
            text=True, capture_output=True, env=env, timeout=10,
        )
        if p.returncode != 2:
            failures.append(("lack sync [worker-marker]", "block", f"rc={p.returncode}", p.stderr))
    finally:
        os.remove(marker)

    total = len(ALWAYS) + len(SHARED_ONLY) + len(run_cases) + 1 + len(auto_cases) + 3 + cwd_total + len(add_cases) + 2 + len(worker_cases) + 1
    passed = total - len(failures)
    print(f"Result: {passed}/{total} passed")
    for cmd, expected, actual, detail in failures:
        print(f"FAIL: {cmd!r}\n  expected={expected} actual={actual}\n  detail={detail}")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
