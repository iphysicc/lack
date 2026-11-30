#!/usr/bin/env python3
"""Antigravity SessionStart hook: inject ~/.claude/CLAUDE.md (@imports expanded), the Lack session-start
context, and the brain's MEMORY.md as it is on disk after the engine ran. Never raises."""
import json
import os
import re
import subprocess
import sys

HOME = os.path.expanduser("~")
CLAUDE_MD = os.path.join(HOME, ".claude", "CLAUDE.md")
IMPORT_RE = re.compile(r"^@([^\s]+)$")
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


def read_text(path):
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return f.read().strip()
    except OSError:
        return ""


def _resolve_import(raw_target, base_dir):
    expanded = os.path.expanduser(raw_target)
    if os.path.isabs(expanded):
        return expanded
    return os.path.normpath(os.path.join(base_dir, expanded))


def _looks_like_file_import(raw_target):
    return (
        raw_target.startswith(("~/", "./", "../", "/"))
        or raw_target.endswith((".md", ".txt"))
    )


def expand_imports(text, source_path, seen=None, depth=0, max_depth=5):
    """Expand Claude Code-style standalone @path imports outside fenced code blocks."""
    if seen is None:
        seen = {os.path.realpath(source_path)}
    if depth >= max_depth:
        return text

    base_dir = os.path.dirname(os.path.abspath(source_path))
    out = []
    in_fence = False
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("```"):
            in_fence = not in_fence
            out.append(line)
            continue
        if not in_fence:
            m = IMPORT_RE.match(stripped)
            if m:
                raw_target = m.group(1)
                target_path = _resolve_import(raw_target, base_dir)
                if os.path.isfile(target_path):
                    real = os.path.realpath(target_path)
                    if real in seen:
                        continue
                    seen.add(real)
                    imported = read_text(target_path)
                    if imported:
                        imported = expand_imports(
                            imported, target_path, seen, depth + 1, max_depth
                        )
                        out.append("<!-- @%s -->\n%s" % (raw_target, imported))
                    continue
                if _looks_like_file_import(raw_target):
                    out.append("%s\n(Warning: imported file not found: %s)" % (line, raw_target))
                    continue
        out.append(line)
    return "\n".join(out)


def main():
    try:
        data = json.load(sys.stdin)
        if not isinstance(data, dict):
            data = {}
    except Exception:
        data = {}

    root = brain_root()
    # UNVERIFIED: the old bridge never read this payload; conversationId and cwd are assumed to be present
    # as in the other hooks. Without an id the session is agy_default (shared by parallel sessions).
    conv_id = re.sub(r"[^A-Za-z0-9_-]", "", str(data.get("conversationId") or "default")) or "default"
    cwd = data.get("cwd") if isinstance(data.get("cwd"), str) else ""

    parts = []
    claude_md = read_text(CLAUDE_MD)
    if claude_md:
        parts.append("## ~/.claude/CLAUDE.md\n\n%s" % expand_imports(claude_md, CLAUDE_MD))

    ok, context, _code, _err, note = run_engine(
        root, "session-start", {"name": "session-start", "session": "agy_%s" % conv_id, "cwd": cwd,
                                "agent": "antigravity",
                                "budget": SYNC_BUDGET})
    text = context if ok else (note or context)
    if text.strip():
        parts.append("## Lack session start\n\n%s" % text.strip())

    memory_md = read_text(os.path.join(root, "MEMORY.md"))
    if memory_md:
        parts.append("## MEMORY.md (Lack index)\n\n%s" % memory_md)

    if not parts:
        print("{}")
        return 0
    print(json.dumps({"injectSteps": [{"systemMessage": {"systemMessage": "\n\n---\n\n".join(parts)}}]},
                     ensure_ascii=False))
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
