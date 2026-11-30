#!/usr/bin/env python3
"""Antigravity PostToolUse hook: map the tool call to a Lack `post-tool` event and queue the engine's
context for the next PreInvocation. Never raises."""
import json
import os
import re
import subprocess
import sys
import tempfile

PREFIX = "agy-lack-alerts-"
# Antigravity tool names. write_file, edit_file and run_command are taken from the old bridge.
WRITE_TOOL = "write_file"
EDIT_TOOL = "edit_file"
SHELL_TOOL = "run_command"
# The read tool is `read_file` (seen in a headless run's denied_actions, 2026-11-30); `view_file` is kept as an
# alias. Its path-argument key is still a guess: the first of these that is present is used.
READ_TOOLS = ("read_file", "view_file")
READ_PATH_KEYS = ("Path", "AbsolutePath", "TargetFile", "FilePath", "path", "file_path")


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
    if os.path.isfile(os.path.join(root, "engine", "lack")):
        return root
    return os.path.join(os.path.expanduser("~"), "lack")


def run_engine(root, event, payload, timeout=25):
    """Run `sh <root>/engine/lack hook <event> --normalized`. Returns (ok, context, exit_code, stderr, note).
    Never raises. When the engine prints plain text instead of JSON (its own failure line), that text is the context."""
    launcher = os.path.join(root, "engine", "lack")
    env = dict(os.environ)
    env["LACK_HOME"] = root
    try:
        res = subprocess.run(
            ["sh", launcher, "hook", event, "--normalized"],
            input=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout, env=env, check=False,
        )
    except subprocess.TimeoutExpired:
        return False, "", 0, "", "lack hook %s timed out after %ds." % (event, timeout)
    except Exception as e:  # noqa: BLE001
        return False, "", 0, "", "lack hook %s could not run (%s: %s)." % (event, type(e).__name__, e)
    out = res.stdout.decode("utf-8", errors="replace").strip()
    try:
        parsed = json.loads(out)
        if not isinstance(parsed, dict):
            raise ValueError("not an object")
    except ValueError:
        if not out:
            out = "lack hook %s produced no output (exit %s); is %s present?" % (event, res.returncode, launcher)
        return False, out, 0, "", out
    try:
        code = int(parsed.get("exit_code") or 0)
    except (TypeError, ValueError):
        code = 0
    return True, str(parsed.get("context") or ""), code, str(parsed.get("stderr") or ""), ""


def queue_alert(sid, text):
    text = (text or "").strip()
    if not text:
        return
    try:
        with open(os.path.join(tempfile.gettempdir(), "%s%s.txt" % (PREFIX, sid)), "a", encoding="utf-8") as f:
            f.write(text + "\n\n")
    except OSError:
        pass


def first_str(args, keys):
    for k in keys:
        v = args.get(k)
        if isinstance(v, str) and v:
            return v
    return ""


def main():
    try:
        data = json.load(sys.stdin)
        if not isinstance(data, dict):
            raise TypeError("not an object")
    except Exception:
        print("{}")
        return 0

    conv_id = re.sub(r"[^A-Za-z0-9_-]", "", str(data.get("conversationId") or "default")) or "default"
    sid = "agy_%s" % conv_id
    tool_call = data.get("toolCall") if isinstance(data.get("toolCall"), dict) else {}
    tool_name = tool_call.get("name") or ""
    args = tool_call.get("args") if isinstance(tool_call.get("args"), dict) else {}
    cwd = args.get("Cwd") or data.get("cwd") or os.path.expanduser("~")
    if not isinstance(cwd, str):
        cwd = os.path.expanduser("~")

    payload = {"name": "post-tool", "session": sid, "cwd": cwd, "agent": "antigravity"}
    if tool_name in (WRITE_TOOL, EDIT_TOOL):
        path = args.get("Path") or ""
        if not isinstance(path, str) or not path:
            print("{}")
            return 0
        payload.update({"tool": "Write" if tool_name == WRITE_TOOL else "Edit", "file_path": path})
    elif tool_name == SHELL_TOOL:
        cmd = args.get("CommandLine") or ""
        if not isinstance(cmd, str) or not cmd:
            print("{}")
            return 0
        payload.update({"tool": "Bash", "command": cmd})
    elif tool_name in READ_TOOLS:
        path = first_str(args, READ_PATH_KEYS)
        if not path:
            print("{}")
            return 0
        payload.update({"tool": "Read", "file_path": path})
    else:
        print("{}")
        return 0

    ok, context, _code, _err, _note = run_engine(brain_root(), "post-tool", payload)
    if ok:
        queue_alert(sid, context)
    print("{}")
    return 0


if __name__ == "__main__":
    try:
        try:
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
        code = main()
    except BaseException:  # noqa: BLE001  never break the agent's turn
        try:
            print("{}")
        except Exception:
            pass
        code = 0
    sys.exit(code)
