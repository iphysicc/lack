#!/usr/bin/env python3
"""Antigravity PreToolUse hook (run_command): fail-closed adapter for <brain>/engine/guard/bash-guard.py.

Only one path allows a command: the guard file is complete, it ran, it exited 0 and printed nothing.
Every other path (bad input, missing or cut-off guard, timeout, crash, odd output) denies."""
import json
import os
import re
import subprocess
import sys

HOME = os.path.expanduser("~")
GUARD_SENTINEL = "# bash-guard: end of file"
# While the guard cannot run, only a plain clone of the brain's own repo into ~/lack is allowed (restores a
# lost brain). The repo is the one line in `recovery-url` in the plugin directory (written at install, since the
# brain may be gone when this is needed); without that file nothing is let through.
ORIGIN_RE = re.compile(r"https://github\.com/[A-Za-z0-9-]{1,39}/[A-Za-z0-9._-]{1,100}")
RECOVERY_TARGET = r"(~/lack|\$HOME/lack|(/[A-Za-z0-9._~-]+)*/lack)"


def recovery_clone_re():
    plugin_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    try:
        with open(os.path.join(plugin_dir, "recovery-url"), encoding="utf-8") as f:
            url = f.read().strip()
    except (OSError, ValueError):
        return None
    if url.endswith(".git"):
        url = url[:-4]
    if not ORIGIN_RE.fullmatch(url) or url.endswith("."):
        return None
    return re.compile("git clone " + re.escape(url) + r"(\.git)? " + RECOVERY_TARGET)


def brain_root():
    """LACK_HOME, else four directories above hooks/x.py (hooks, antigravity, adapters, engine -> root),
    resolved through symlinks, else ~/lack when this directory is a copy outside a brain."""
    env = os.environ.get("LACK_HOME")
    if env:
        return os.path.realpath(os.path.expanduser(env))
    here = os.path.dirname(os.path.realpath(__file__))
    root = here
    for _ in range(4):
        root = os.path.dirname(root)
    if os.path.isfile(os.path.join(root, "engine", "guard", "bash-guard.py")):
        return root
    return os.path.join(HOME, "lack")


def reply(decision, reason=None):
    out = {"decision": decision}
    if reason:
        out["reason"] = reason
    print(json.dumps(out, ensure_ascii=False))
    return 0


def guard_is_complete(path):
    """True when the file exists and its last line is the sentinel (a cut-off file never passes)."""
    try:
        with open(path, "rb") as f:
            lines = f.read().decode("utf-8", errors="replace").replace("\r", "").split("\n")
    except OSError:
        return False
    if lines and lines[-1] == "":
        lines.pop()                      # the file's own final newline; further blank lines fail, as in setup.guard_command
    return bool(lines) and lines[-1] == GUARD_SENTINEL


def main():
    try:
        data = json.loads(sys.stdin.buffer.read().decode("utf-8"))
        if not isinstance(data, dict):
            raise TypeError("input is not an object: %s" % type(data).__name__)
        tool_call = data.get("toolCall") or {}
        args = tool_call.get("args") if isinstance(tool_call, dict) else {}
        if not isinstance(args, dict) or "CommandLine" not in args:
            # Fail closed: if Antigravity renames the field, every command would otherwise pass unchecked.
            return reply(
                "deny",
                "bash-guard adapter could not find toolCall.args.CommandLine (input schema changed?); command blocked. Do not bypass; ask the owner.",
            )
        cmd = args.get("CommandLine")
        if not isinstance(cmd, str):
            raise TypeError("CommandLine is not str: %s" % type(cmd).__name__)
        cwd = args.get("Cwd") or data.get("cwd") or HOME
        if not isinstance(cwd, str):
            raise TypeError("Cwd is not str: %s" % type(cwd).__name__)
    except Exception as e:  # noqa: BLE001
        return reply(
            "deny",
            "bash-guard adapter failed to read input (%s: %s); command blocked. Do not bypass; ask the owner." % (type(e).__name__, e),
        )
    if not cmd.strip():
        # A command that is missing or blank is never let through unchecked.
        return reply("deny", "bash-guard: empty command; blocked. Do not bypass; ask the owner.")

    guard = os.path.join(brain_root(), "engine", "guard", "bash-guard.py")
    if not guard_is_complete(guard):
        rx = recovery_clone_re()
        if rx is not None and rx.fullmatch(cmd.strip()):
            return reply("allow")
        return reply(
            "deny",
            "bash-guard: engine/guard/bash-guard.py missing or incomplete; command blocked (only a plain `git clone` of the lack repo is allowed). Restore the brain; ask the owner.",
        )

    # session_id is the canonical id the other hooks use as the engine session (agy_<conversationId>), which is
    # also the worker marker's name, so a worker marked only in <brain>/.local/workers/ is recognised as one.
    conv_id = re.sub(r"[^A-Za-z0-9_-]", "", str(data.get("conversationId") or "default")) or "default"
    guard_in = json.dumps({"tool_input": {"command": cmd}, "cwd": cwd, "session_id": "agy_%s" % conv_id})
    try:
        res = subprocess.run(
            [sys.executable, "-I", guard],
            input=guard_in,
            capture_output=True,
            text=True,
            timeout=8,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return reply("deny", "bash-guard timed out after 8s; command blocked. Do not bypass; ask the owner.")
    except Exception as e:  # noqa: BLE001
        return reply(
            "deny",
            "bash-guard failed to run (%s: %s); command blocked. Do not bypass; ask the owner." % (type(e).__name__, e),
        )

    if res.returncode == 2:
        msg = (res.stderr or "").strip() or "bash-guard blocked this command."
        return reply("deny", msg)

    if res.returncode != 0:
        err = (res.stderr or "").strip()
        detail = " (%s)" % err if err else ""
        return reply(
            "deny",
            "bash-guard errored (exit %s)%s; command blocked. Do not bypass; ask the owner." % (res.returncode, detail),
        )

    out = (res.stdout or "").strip()
    if not out:
        return reply("allow")

    try:
        parsed = json.loads(out)
        hook_out = parsed.get("hookSpecificOutput") or {}
        decision = hook_out.get("permissionDecision")
        if decision == "deny":
            reason = hook_out.get("permissionDecisionReason") or "bash-guard blocked this command."
            return reply("deny", reason)
        if decision == "ask":
            reason = hook_out.get("permissionDecisionReason") or "bash-guard: requires the owner's approval."
            # Every guard ask is an irreversible step the owner approves case by case (approval gates, brain
            # merges, force push, SQL DROP, recursive rm under protected roots). Antigravity's force_ask does not
            # stop the command under `agy -p` with the Turbo preset (seen with agy 1.5.30, 2026-12-12), so an ask
            # would run unapproved. Deny instead: the owner runs the command himself.
            return reply("deny", reason + " Antigravity cannot hold this for approval, so it is blocked here: "
                         "stop and ask the owner to run it himself.")
    except Exception as e:  # noqa: BLE001
        return reply(
            "deny",
            "bash-guard output parse failed (%s: %s); command blocked. Do not bypass; ask the owner." % (type(e).__name__, e),
        )

    # Output the guard never prints (an unknown decision): not a clean pass.
    return reply("deny", "bash-guard returned an unrecognised answer; command blocked. Do not bypass; ask the owner.")


if __name__ == "__main__":
    try:
        try:
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
        code = main()
    except BaseException:  # noqa: BLE001  fail closed on anything
        try:
            print(json.dumps({"decision": "deny", "reason": "bash-guard adapter crashed; command blocked. Do not bypass; ask the owner."}))
        except Exception:
            pass
        code = 0
    sys.exit(code)
