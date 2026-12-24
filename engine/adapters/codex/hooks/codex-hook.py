#!/usr/bin/env python3
"""Codex CLI hook adapter: one script for every event (`codex-hook.py <Event>`), payload on stdin.

Codex sends Claude Code-shaped payloads (session_id, cwd, hook_event_name, tool_name, tool_input.command), with
two differences this adapter covers: file edits arrive as `apply_patch` (the patch text in tool_input.command, no
file_path), and there is no Read tool (reads are shell commands). Codex reads hook output like Claude Code:
plain stdout from SessionStart is context, `hookSpecificOutput.additionalContext` from PostToolUse and
UserPromptSubmit is context,
exit 2 + stderr continues a Stop.

Codex runs a hook only while its definition in hooks.json is trusted (hash in config.toml `[hooks.state]`);
`install.py` records that trust.

Every event exits 0 on any failure: a broken brain must not block the agent."""
import json
import os
import re
import subprocess
import sys

HOME = os.path.expanduser("~")
CLAUDE_MD = os.path.join(HOME, ".claude", "CLAUDE.md")
IMPORT_RE = re.compile(r"^@([^\s]+)$")
PATCH_FILE_RE = re.compile(r"^\*\*\* (?:Add|Update|Delete) File: (.+?)\s*$|^\*\*\* Move to: (.+?)\s*$", re.M)
SYNC_BUDGET = 25        # seconds the engine may spend syncing at session start (hook timeout is 60 in hooks.json)


def brain_root():
    """LACK_HOME, else four directories above hooks/x.py (hooks, codex, adapters, engine -> root) through
    symlinks, else ~/lack."""
    env = os.environ.get("LACK_HOME")
    if env:
        return os.path.realpath(os.path.expanduser(env))
    root = os.path.dirname(os.path.realpath(__file__))
    for _ in range(4):
        root = os.path.dirname(root)
    if os.path.isfile(os.path.join(root, "engine", "lack")):
        return root
    return os.path.join(HOME, "lack")


def read_text(path):
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return f.read().strip()
    except OSError:
        return ""


def session_id(data):
    sid = re.sub(r"[^A-Za-z0-9_-]", "", str(data.get("session_id") or "")) or "default"
    return "codex_" + sid


def run_engine(root, event, payload, timeout=40):
    """`sh <root>/engine/lack hook <event> --normalized`. Returns (context, exit_code, stderr). Never raises."""
    env = dict(os.environ)
    env["LACK_HOME"] = root
    try:
        res = subprocess.run(["sh", os.path.join(root, "engine", "lack"), "hook", event, "--normalized"],
                             input=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout, env=env, check=False)
    except subprocess.TimeoutExpired:
        return "lack hook %s timed out after %ds." % (event, timeout), 0, ""
    except Exception as e:  # noqa: BLE001
        return "lack hook %s could not run (%s: %s)." % (event, type(e).__name__, e), 0, ""
    out = res.stdout.decode("utf-8", errors="replace").strip()
    try:
        parsed = json.loads(out)
        if not isinstance(parsed, dict):
            raise ValueError
    except ValueError:
        return out or "lack hook %s produced no output (exit %s)." % (event, res.returncode), 0, ""
    try:
        code = int(parsed.get("exit_code") or 0)
    except (TypeError, ValueError):
        code = 0
    return str(parsed.get("context") or ""), code, str(parsed.get("stderr") or "")


def expand_imports(text, source_path, seen=None, depth=0):
    """Claude Code-style standalone `@path` lines outside code fences, expanded in place (5 levels)."""
    if seen is None:
        seen = {os.path.realpath(source_path)}
    if depth >= 5:
        return text
    base = os.path.dirname(os.path.abspath(source_path))
    out, fence = [], False
    for line in text.splitlines():
        s = line.strip()
        if s.startswith("```"):
            fence = not fence
        m = None if fence else IMPORT_RE.match(s)
        if m:
            target = os.path.expanduser(m.group(1))
            target = target if os.path.isabs(target) else os.path.normpath(os.path.join(base, target))
            if os.path.isfile(target):
                real = os.path.realpath(target)
                if real not in seen:
                    seen.add(real)
                    body = read_text(target)
                    if body:
                        out.append("<!-- @%s -->\n%s" % (m.group(1), expand_imports(body, target, seen, depth + 1)))
                continue
            if m.group(1).startswith(("~/", "./", "../", "/")) or m.group(1).endswith(".md"):
                out.append("%s\n(Warning: imported file not found: %s)" % (line, m.group(1)))
                continue
        out.append(line)
    return "\n".join(out)


# ---------------------------------------------------------------- events

def session_start(data):
    root = brain_root()
    ctx, _, _ = run_engine(root, "session-start", {
        "name": "session-start", "session": session_id(data), "cwd": str(data.get("cwd") or ""),
        "source": str(data.get("source") or ""), "agent": "codex", "budget": SYNC_BUDGET})
    parts = []
    rules = read_text(CLAUDE_MD)
    if rules:
        parts.append("## ~/.claude/CLAUDE.md (machine rules; its @ imports are expanded)\n\n%s"
                     % expand_imports(rules, CLAUDE_MD))
    if ctx.strip():
        parts.append("## Lack session start\n\n%s" % ctx.strip())
    index = read_text(os.path.join(root, "MEMORY.md"))
    if index:
        parts.append("## MEMORY.md (Lack index)\n\n%s" % index)
    if parts:
        sys.stdout.write("\n\n---\n\n".join(parts) + "\n")
    return 0


def patch_paths(patch, cwd):
    out = []
    for m in PATCH_FILE_RE.finditer(patch or ""):
        p = os.path.expanduser((m.group(1) or m.group(2) or "").strip())
        if not p:
            continue
        p = p if os.path.isabs(p) else os.path.normpath(os.path.join(cwd or HOME, p))
        if p not in out:
            out.append(p)
    return out




def post_tool(data):
    root = brain_root()
    base = {"name": "post-tool", "session": session_id(data), "cwd": str(data.get("cwd") or ""), "agent": "codex",
            "agent_id": str(data.get("agent_id") or "")}
    tool = str(data.get("tool_name") or "")
    ti = data.get("tool_input") if isinstance(data.get("tool_input"), dict) else {}
    cmd = str(ti.get("command") or "")
    events = []
    if tool == "apply_patch":
        events = [dict(base, tool="Write", file_path=p) for p in patch_paths(cmd, base["cwd"])]
    elif tool == "Bash":
        events = [dict(base, tool="Bash", command=cmd)]
    texts = []
    for ev in events:
        ctx, _, _ = run_engine(root, "post-tool", ev, timeout=14)
        if ctx.strip() and ctx.strip() not in texts:
            texts.append(ctx.strip())
    if texts:
        sys.stdout.write(json.dumps({"hookSpecificOutput": {"hookEventName": "PostToolUse",
                                                            "additionalContext": "\n".join(texts)}}, ensure_ascii=False))
    return 0


def stop(data):
    ctx, code, err = run_engine(brain_root(), "stop", {
        "name": "stop", "session": session_id(data), "cwd": str(data.get("cwd") or ""), "agent": "codex",
        "stop_active": bool(data.get("stop_hook_active"))})
    if code == 2 and not data.get("stop_hook_active"):
        sys.stderr.write((err or ctx or "lack: a brain file this session wrote was not committed.").strip() + "\n")
        return 2
    return 0


def simple(event):
    def run(data):
        ctx, _, _ = run_engine(brain_root(), event, {"name": event, "session": session_id(data),
                                                     "cwd": str(data.get("cwd") or ""), "agent": "codex"}, timeout=8)
        if event == "pre-compact" and ctx.strip():
            sys.stdout.write(ctx.strip() + "\n")
        return 0
    return run


def prompt(data):
    """UserPromptSubmit: the engine's recall pointers for what the user typed. A subagent's prompt (agent_id set) was
    written by an agent and is skipped; anything but a recall hint (a timeout note, an error) is dropped."""
    text = str(data.get("prompt") or "")
    if not text.strip() or data.get("agent_id") or data.get("agent_type"):
        return 0
    ctx, _, _ = run_engine(brain_root(), "prompt", {
        "name": "prompt", "session": session_id(data), "cwd": str(data.get("cwd") or ""), "agent": "codex",
        "prompt": text}, timeout=8)
    if ctx.strip().startswith("Related memory"):
        sys.stdout.write(json.dumps({"hookSpecificOutput": {"hookEventName": "UserPromptSubmit",
                                                            "additionalContext": ctx.strip()}}, ensure_ascii=False))
    return 0


HANDLERS = {"SessionStart": session_start, "PostToolUse": post_tool, "Stop": stop,
            "PreCompact": simple("pre-compact"), "UserPromptSubmit": prompt}


def main():
    event = sys.argv[1] if len(sys.argv) > 1 else ""
    try:
        data = json.loads(sys.stdin.buffer.read().decode("utf-8") or "{}")
        if not isinstance(data, dict):
            raise TypeError("payload is not an object")
    except Exception:  # noqa: BLE001
        return 0
    handler = HANDLERS.get(event)
    return handler(data) if handler else 0


if __name__ == "__main__":
    try:
        try:
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        except Exception:  # noqa: BLE001
            pass
        code = main()
    except BaseException:  # noqa: BLE001
        code = 0
    sys.exit(code)
