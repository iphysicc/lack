#!/usr/bin/env python3
"""Codex CLI hook adapter: one script for every event (`codex-hook.py <Event>`), payload on stdin.

Codex sends Claude Code-shaped payloads (session_id, cwd, hook_event_name, tool_name, tool_input.command), with
two differences this adapter covers: file edits arrive as `apply_patch` (the patch text in tool_input.command, no
file_path), and there is no Read tool (reads are shell commands). Codex reads hook output like Claude Code:
plain stdout from SessionStart is context, `hookSpecificOutput.additionalContext` from PostToolUse is context,
exit 2 + stderr blocks a PreToolUse call or continues a Stop.

Codex treats a PreToolUse `permissionDecision: "ask"` as allow (seen in codex-cli 0.177, `codex exec`), so the
guard adapter turns every answer except a clean pass into a block. Codex runs a hook only while its definition
in hooks.json is trusted (hash in config.toml `[hooks.state]`); `install.py` records that trust.

Every event except PreToolUse exits 0 on any failure: a broken brain must not block the agent. PreToolUse fails
closed."""
import json
import os
import re
import shlex
import subprocess
import sys

HOME = os.path.expanduser("~")
CLAUDE_MD = os.path.join(HOME, ".claude", "CLAUDE.md")
GUARD_SENTINEL = "# bash-guard: end of file"
IMPORT_RE = re.compile(r"^@([^\s]+)$")
PATCH_FILE_RE = re.compile(r"^\*\*\* (?:Add|Update|Delete) File: (.+?)\s*$|^\*\*\* Move to: (.+?)\s*$", re.M)
READ_CMDS = {"cat", "sed", "head", "tail", "less", "more", "bat", "nl", "grep", "rg", "awk"}
SYNC_BUDGET = 25        # seconds the engine may spend syncing at session start (hook timeout is 60 in hooks.json)
BLOCK_TAIL = " Do not bypass (no wrapper script, no other tool); stop and ask the owner in the chat."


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

def compact_start(parts):
    """Leave headroom for the host's context limit. Never silently lose a section."""
    full = "\n\n---\n\n".join(parts)
    if len(full.encode()) <= 7200:
        return full
    result = ["Compact startup. Before acting, read the full machine rules and @ imports, "
              "MEMORY.md and global decisions. Run lack summary for omitted alerts."]
    for part in parts:
        title, _, body = part.partition("\n\n")
        budget = 3100 if title.startswith("## ~/") else 2300
        if title.startswith("## MEMORY"):
            body = "Full index: ~/lack/MEMORY.md\n" + ", ".join(re.findall(
                r"^- \[([^\]]+)\]\(notes/", body, re.M))
            budget = 950
        if len(body.encode()) > budget:
            head = body.encode()[:budget].decode(errors="ignore")
            body = head.rpartition("\n")[0] + "\n[truncated; read full source]"
        result.append(title + "\n\n" + body)
    return "\n\n".join(result)


def session_start(data):
    root = brain_root()
    parts = []
    rules = read_text(CLAUDE_MD)
    if rules:
        parts.append("## ~/.claude/CLAUDE.md (machine rules; its @ imports are expanded)\n\n%s"
                     % expand_imports(rules, CLAUDE_MD))
    ctx, _, _ = run_engine(root, "session-start", {
        "name": "session-start", "session": session_id(data), "cwd": str(data.get("cwd") or ""),
        "source": str(data.get("source") or ""), "agent": "codex", "budget": SYNC_BUDGET})
    if ctx.strip():
        parts.append("## Lack session start\n\n%s" % ctx.strip())
    index = read_text(os.path.join(root, "MEMORY.md"))
    if index:
        parts.append("## MEMORY.md (Lack index)\n\n%s" % index)
    if parts:
        sys.stdout.write(compact_start(parts) + "\n")
    return 0


def guard_is_complete(path):
    try:
        with open(path, "rb") as f:
            lines = f.read().decode("utf-8", errors="replace").replace("\r", "").split("\n")
    except OSError:
        return False
    if lines and lines[-1] == "":
        lines.pop()
    return bool(lines) and lines[-1] == GUARD_SENTINEL


def block(reason):
    sys.stderr.write(reason.strip() + "\n")
    return 2


def pre_tool(data):
    """Bash only (hooks.json matcher). Allows exactly when the guard ran, exited 0 and printed nothing."""
    ti = data.get("tool_input")
    cmd = ti.get("command") if isinstance(ti, dict) else None
    if not isinstance(cmd, str):
        return block("bash-guard adapter: no tool_input.command in the Codex payload (schema changed?); command blocked." + BLOCK_TAIL)
    if not cmd.strip():
        return block("bash-guard: empty command; blocked." + BLOCK_TAIL)
    cwd = data.get("cwd") if isinstance(data.get("cwd"), str) and data.get("cwd") else HOME
    guard = os.path.join(brain_root(), "engine", "guard", "bash-guard.py")
    if not guard_is_complete(guard):
        return block("bash-guard: %s missing or incomplete; command blocked. Restore the brain (git clone of the brain repo into ~/lack, run by the owner)." % guard + BLOCK_TAIL)
    try:
        res = subprocess.run([sys.executable, "-I", guard], input=json.dumps({"tool_input": {"command": cmd}, "cwd": cwd}),
                             capture_output=True, text=True, timeout=8, check=False)
    except subprocess.TimeoutExpired:
        return block("bash-guard timed out after 8s; command blocked." + BLOCK_TAIL)
    except Exception as e:  # noqa: BLE001
        return block("bash-guard failed to run (%s: %s); command blocked." % (type(e).__name__, e) + BLOCK_TAIL)
    if res.returncode == 2:
        return block((res.stderr or "").strip() or "bash-guard blocked this command.")
    if res.returncode != 0:
        return block("bash-guard errored (exit %s) %s; command blocked." % (res.returncode, (res.stderr or "").strip()[:300]) + BLOCK_TAIL)
    out = (res.stdout or "").strip()
    if not out:
        return 0
    try:
        hso = json.loads(out).get("hookSpecificOutput") or {}
        decision, reason = hso.get("permissionDecision"), str(hso.get("permissionDecisionReason") or "")
    except Exception:  # noqa: BLE001
        decision, reason = None, ""
    if decision == "ask":
        # Codex would run an "ask" unprompted: it becomes a block that sends the question to the owner.
        return block("bash-guard needs the owner's approval for this command: %s Codex cannot show an approval "
                     "prompt, so it was blocked. Ask the owner in the chat; once they say yes, they run it "
                     "themselves or tell you how to proceed." % (reason or "(no reason given)"))
    if decision == "deny":
        return block(reason or "bash-guard blocked this command.")
    return block("bash-guard returned an unrecognised answer; command blocked." + BLOCK_TAIL)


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


def read_paths(cmd, cwd, root):
    """Brain Markdown files a read-only shell command names (cat/sed/head ... ~/lack/notes/x.md): Codex has no
    Read tool, so these stand in for it (usage log, an area's decisions on first read)."""
    found = []
    base = cwd or HOME
    try:
        lexer = shlex.shlex((cmd or "").replace("\n", ";"), posix=True, punctuation_chars=";&|")
        lexer.whitespace_split = True
        lexer.whitespace = " \t\r\n"
        lexer.commenters = ""
        segments = [[]]
        for word in lexer:
            if word in ("&&", "||", ";", "|", "&", "\n"):
                segments.append([])
            else:
                segments[-1].append(word)
    except ValueError:
        return []
    for words in segments:
        if not words:
            continue
        if words[0] == "cd":
            target = os.path.expanduser(words[-1].replace("$HOME", HOME, 1)) if len(words) > 1 else HOME
            path = os.path.join(base, target)
            if os.path.isdir(path):
                base = os.path.realpath(path)
            continue
        if os.path.basename(words[0]) not in READ_CMDS:
            continue
        for w in words[1:]:
            if w.startswith("-") or not w.endswith(".md"):
                continue
            p = os.path.expanduser(w.replace("$HOME", HOME, 1))
            p = os.path.realpath(p if os.path.isabs(p) else os.path.join(base, p))
            if p.startswith(os.path.realpath(root) + os.sep) and p not in found:
                found.append(p)
    return found


def post_tool(data):
    root = brain_root()
    base = {"name": "post-tool", "session": session_id(data), "cwd": str(data.get("cwd") or ""), "agent": "codex"}
    tool = str(data.get("tool_name") or "")
    ti = data.get("tool_input") if isinstance(data.get("tool_input"), dict) else {}
    cmd = str(ti.get("command") or "")
    events = []
    if tool == "apply_patch":
        events = [dict(base, tool="Write", file_path=p) for p in patch_paths(cmd, base["cwd"])]
    elif tool == "Bash":
        events = [dict(base, tool="Bash", command=cmd)]
        events += [dict(base, tool="Read", file_path=p) for p in read_paths(cmd, base["cwd"], root)]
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


HANDLERS = {"SessionStart": session_start, "PreToolUse": pre_tool, "PostToolUse": post_tool, "Stop": stop,
            "PreCompact": simple("pre-compact"), "SessionEnd": simple("session-end")}


def main():
    event = sys.argv[1] if len(sys.argv) > 1 else ""
    try:
        data = json.loads(sys.stdin.buffer.read().decode("utf-8") or "{}")
        if not isinstance(data, dict):
            raise TypeError("payload is not an object")
    except Exception as e:  # noqa: BLE001
        if event == "PreToolUse":
            return block("bash-guard adapter could not read the Codex payload (%s); command blocked." % e + BLOCK_TAIL)
        return 0
    handler = HANDLERS.get(event)
    if handler is None:
        return block("codex-hook: unknown event %r; command blocked." % event + BLOCK_TAIL) if event == "PreToolUse" else 0
    return handler(data)


if __name__ == "__main__":
    try:
        try:
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        except Exception:  # noqa: BLE001
            pass
        code = main()
    except BaseException:  # noqa: BLE001
        is_pre = len(sys.argv) > 1 and sys.argv[1] == "PreToolUse"
        if is_pre:
            try:
                sys.stderr.write("bash-guard adapter crashed; command blocked." + BLOCK_TAIL + "\n")
            except Exception:  # noqa: BLE001
                pass
        code = 2 if is_pre else 0
    sys.exit(code)
