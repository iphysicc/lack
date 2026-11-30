#!/usr/bin/env python3
"""Antigravity Stop hook: run the engine's quick sync. When it blocks a file (exit code 2) the turn continues
once with the engine's message; any other output is queued for the next PreInvocation. Never raises."""
import json
import os
import re
import subprocess
import sys
import tempfile

PREFIX = "agy-lack-alerts-"
SYNC_BUDGET = 12      # seconds the engine may spend syncing: this harness stops its hooks after 25 s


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


def main():
    try:
        data = json.load(sys.stdin)
    except Exception:
        data = {}
    if not isinstance(data, dict):
        data = {}

    conv_id = re.sub(r"[^A-Za-z0-9_-]", "", str(data.get("conversationId") or "default")) or "default"
    sid = "agy_%s" % conv_id
    active = bool(data.get("continuationActive"))
    cwd = data.get("cwd") if isinstance(data.get("cwd"), str) else ""

    ok, context, code, stderr, note = run_engine(
        brain_root(), "stop", {"name": "stop", "session": sid, "cwd": cwd, "stop_active": active,
                               "agent": "antigravity",
                               "budget": SYNC_BUDGET})
    if not ok:
        queue_alert(sid, note)
        print("{}")
        return 0
    if code == 2 and stderr.strip() and not active:
        print(json.dumps({"decision": "continue", "reason": stderr.strip()}, ensure_ascii=False))
        return 0
    queue_alert(sid, "\n".join(x for x in (context.strip(), stderr.strip()) if x))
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
