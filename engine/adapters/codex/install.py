#!/usr/bin/env python3
"""Wire Codex CLI to this brain, or check the wiring (`--check`). Idempotent.

  python3 <brain>/engine/adapters/codex/install.py [--check] [--codex-home DIR]

1. `$CODEX_HOME/hooks.json`: one entry per event, each running hooks/codex-hook.py. Other hooks in the file stay.
2. `$CODEX_HOME/AGENTS.md`: a symlink to bridge-rules.md (an existing file that is not that link is left alone).
3. Trust: Codex runs a hook only when config.toml `[hooks.state."<key>"]` holds the hash of its definition.
   The hashes come from Codex itself (`codex app-server`, method hooks/list) and are written for this adapter's
   hooks only. A later change to a hook's definition in hooks.json makes Codex skip it until this runs again;
   a change to the script does not.
4. Skills: adds `$CODEX_HOME/skills` to `skills_links` in <brain>/.local/config.json and runs `lack skills`.

`--check` changes nothing and exits 1 when anything is missing or untrusted."""
import argparse
import json
import os
import re
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.realpath(__file__))
# The brain: LACK_HOME, else three levels above this directory (codex -> adapters -> engine -> root).
ROOT = os.path.realpath(os.path.expanduser(os.environ.get("LACK_HOME") or os.path.dirname(os.path.dirname(os.path.dirname(HERE)))))
HOOK = os.path.join(HERE, "hooks", "codex-hook.py")
RULES = os.path.join(HERE, "bridge-rules.md")
MARK = "adapters/codex/hooks/codex-hook.py"
# Skills that only make sense in Claude Code, or that start Codex itself.
SKILL_EXCLUDE = ["subagent-routing", "codex-agent", "antigravity-agent"]
EVENTS = [  # (event, matcher, timeout)
    ("SessionStart", None, 60), ("PreToolUse", "Bash", 30), ("PostToolUse", "Bash|apply_patch", 30),
    ("Stop", None, 45), ("PreCompact", None, 15), ("SessionEnd", None, 15),
]


def command(event):
    # PreToolUse fails closed: any non-zero status from the script (a crash, a missing file) becomes a block.
    tail = " || exit 2" if event == "PreToolUse" else ""
    path = HOOK.replace("\\", "/") if os.name == "nt" else HOOK
    return "python3 %s %s%s" % (json.dumps(path), event, tail)


def wanted_hooks():
    out = {}
    for event, matcher, timeout in EVENTS:
        group = {"hooks": [{"type": "command", "command": command(event), "timeout": timeout}]}
        if matcher:
            group = dict({"matcher": matcher}, **group)
        out[event] = group
    return out


def merged_hooks(existing):
    def ours(group):
        text = json.dumps(group)
        # Older Windows installs used JSON-escaped backslashes in the command.
        return MARK in (re.sub(r"\\+", "/", text) if os.name == "nt" else text)

    hooks = existing.get("hooks") if isinstance(existing.get("hooks"), dict) else {}
    result = {}
    for event, groups in hooks.items():
        keep = [g for g in groups if not ours(g)] if isinstance(groups, list) else []
        if keep:
            result[event] = keep
    for event, group in wanted_hooks().items():
        result[event] = [group] + result.get(event, [])
    return dict(existing, hooks=result)


def load_json(path):
    try:
        with open(path, encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def write_json(path, data):
    tmp = "%s.tmp.%d" % (path, os.getpid())
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
        f.write("\n")
    os.replace(tmp, path)


def list_hooks(codex_home, cwd):
    """[(key, currentHash, trustStatus, command)] for this adapter's hooks, from `codex app-server`."""
    msgs = [{"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"clientInfo": {"name": "lack-install", "version": "0"}}},
            {"jsonrpc": "2.0", "method": "initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "hooks/list", "params": {"cwds": [cwd]}}]
    env = dict(os.environ, CODEX_HOME=codex_home)
    old = os.umask(0o022)
    try:
        p = subprocess.Popen(["codex", "app-server"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                             stderr=subprocess.DEVNULL, env=env)
    finally:
        os.umask(old)
    try:
        p.stdin.write(("\n".join(json.dumps(m) for m in msgs) + "\n").encode())
        p.stdin.flush()
        deadline = time.time() + 30
        while time.time() < deadline:
            line = p.stdout.readline()
            if not line:
                break
            try:
                d = json.loads(line)
            except ValueError:
                continue
            if d.get("id") == 2:
                if "error" in d:
                    raise RuntimeError("hooks/list failed: %s" % d["error"])
                return [(h["key"], h["currentHash"], h["trustStatus"], h.get("command") or "")
                        for g in d["result"]["data"] for h in g["hooks"] if MARK in (h.get("command") or "")]
        raise RuntimeError("codex app-server gave no hooks/list answer")
    finally:
        p.kill()
        p.wait()


def write_trust(config_path, entries):
    """Replace or add `[hooks.state."<key>"]` tables for the given (key, hash) pairs."""
    try:
        with open(config_path, encoding="utf-8") as f:
            text = f.read()
    except OSError:
        text = ""
    for key, h in entries:
        header = "[hooks.state.%s]" % json.dumps(key)
        block = "%s\ntrusted_hash = %s\n" % (header, json.dumps(h))
        pat = re.compile(r"^" + re.escape(header) + r"\n(?:(?!\[).*\n?)*", re.M)
        if pat.search(text):
            text = pat.sub(lambda m: block + "\n", text, count=1)
        else:
            text = text.rstrip("\n") + ("\n\n" if text.strip() else "") + block
    tmp = "%s.tmp.%d" % (config_path, os.getpid())
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text.rstrip("\n") + "\n")
    os.replace(tmp, config_path)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--codex-home", default=os.environ.get("CODEX_HOME") or os.path.expanduser("~/.codex"))
    a = ap.parse_args()
    home = os.path.realpath(os.path.expanduser(a.codex_home))
    problems = []
    hooks_path = os.path.join(home, "hooks.json")
    agents = os.path.join(home, "AGENTS.md")
    skills_dir = os.path.join(home, "skills")
    if not os.path.isdir(home):
        print("codex home %s does not exist (is Codex installed and logged in?)" % home)
        return 1

    current = load_json(hooks_path)
    target = merged_hooks(current)
    if current != target:
        if a.check:
            problems.append("hooks.json lacks the Lack hooks or differs from this adapter's definition")
        else:
            write_json(hooks_path, target)

    if os.path.islink(agents) and os.path.realpath(agents) == RULES:
        pass
    elif os.path.lexists(agents):
        problems.append("%s exists and is not a link to %s; left alone (merge it by hand)" % (agents, RULES))
    elif a.check:
        problems.append("%s missing" % agents)
    else:
        os.symlink(RULES, agents)

    try:
        ours = list_hooks(home, os.path.expanduser("~"))
        bad = [(k, h) for k, h, s, _ in ours if s != "trusted"]
        if len(ours) < len(EVENTS):
            problems.append("Codex lists %d of the %d Lack hooks" % (len(ours), len(EVENTS)))
        if bad:
            if a.check:
                problems.append("untrusted or modified hooks: %s" % ", ".join(k.rsplit(":", 3)[-3] for k, _ in bad))
            else:
                write_trust(os.path.join(home, "config.toml"), bad)
                again = [k for k, _, s, _ in list_hooks(home, os.path.expanduser("~")) if s != "trusted"]
                if again:
                    problems.append("still untrusted after writing trust: %s" % ", ".join(again))
    except Exception as e:  # noqa: BLE001
        problems.append("could not read hook trust from Codex (%s: %s)" % (type(e).__name__, e))

    cfg_path = os.path.join(ROOT, ".local", "config.json")
    cfg = load_json(cfg_path)
    links = cfg.get("skills_links") if isinstance(cfg.get("skills_links"), list) else []
    if not any(isinstance(l, dict) and os.path.realpath(os.path.expanduser(str(l.get("dir", "")))) == skills_dir for l in links):
        if a.check:
            problems.append("skills_links in %s has no entry for %s" % (cfg_path, skills_dir))
        else:
            links.append({"dir": skills_dir.replace(os.path.expanduser("~"), "~", 1), "exclude": SKILL_EXCLUDE})
            cfg["skills_links"] = links
            os.makedirs(os.path.dirname(cfg_path), exist_ok=True)
            write_json(cfg_path, cfg)
    if not a.check:
        res = subprocess.run(["sh", os.path.join(ROOT, "engine", "lack"), "skills"], capture_output=True, text=True)
        if res.returncode != 0:
            problems.append("lack skills failed: %s" % (res.stdout + res.stderr).strip()[:300])
    if not os.path.isdir(os.path.join(skills_dir, "lack")):
        problems.append("the lack skill is not linked into %s (run lack skills)" % skills_dir)

    if problems:
        print("\n".join("codex bridge: " + p for p in problems))
        return 1
    print("codex bridge: hooks trusted, AGENTS.md linked, skills linked (%s)." % home)
    return 0


if __name__ == "__main__":
    sys.exit(main())
