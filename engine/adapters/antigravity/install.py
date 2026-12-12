#!/usr/bin/env python3
"""Wire the Antigravity CLI (`agy`) and Antigravity to this brain, or check the wiring (`--check`). Idempotent.

  python3 <brain>/engine/adapters/antigravity/install.py [--check] [--gemini-home DIR]

1. `<home>/config/plugins/lack/`: links to plugin.json, hooks.json and hooks/ of this directory, and
   `rules/AGENTS.md` linked to bridge-rules.md (the brain never carries a file named AGENTS.md).
2. `recovery-url` in that plugin directory: the brain's git remote, so the guard can still allow the clone
   that restores a missing brain. Skipped (and reported) when the brain has no remote.
3. `<home>/config/config.json`: `plugins.lack.enabled = true`. Other keys stay.
4. Skills: adds `<home>/config/skills` to `skills_links` in <brain>/.local/config.json and runs `lack skills`.

`--check` changes nothing and exits 1 when anything is missing."""
import argparse
import json
import os
import subprocess
import sys

HERE = os.path.dirname(os.path.realpath(__file__))
# The brain: LACK_HOME, else three levels above this directory (antigravity -> adapters -> engine -> root).
ROOT = os.path.realpath(os.path.expanduser(os.environ.get("LACK_HOME") or os.path.dirname(os.path.dirname(os.path.dirname(HERE)))))
RULES = os.path.join(HERE, "bridge-rules.md")
LINKED = ("plugin.json", "hooks.json", "hooks")
# Skills that only make sense in Claude Code, or that start Antigravity itself.
SKILL_EXCLUDE = ["subagent-routing", "codex-agent", "antigravity-agent"]


def load_json(path):
    try:
        with open(path, encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def write_json(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = "%s.tmp.%d" % (path, os.getpid())
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
        f.write("\n")
    os.replace(tmp, path)


def link(src, dst, check, problems):
    """Make dst a symlink to src. A real file or a link elsewhere is left alone and reported."""
    if os.path.islink(dst) and os.path.realpath(dst) == os.path.realpath(src):
        return
    if os.path.lexists(dst) and not os.path.islink(dst):
        problems.append("%s exists and is not a link to %s; left alone (merge it by hand)" % (dst, src))
    elif check:
        problems.append("%s missing or points elsewhere" % dst)
    else:
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        if os.path.islink(dst):
            os.unlink(dst)
        os.symlink(src, dst)


def brain_remote():
    res = subprocess.run(["git", "-C", ROOT, "remote", "get-url", "origin"], capture_output=True, text=True)
    return res.stdout.strip() if res.returncode == 0 else ""


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--gemini-home", default=os.environ.get("GEMINI_HOME") or os.path.expanduser("~/.gemini"))
    a = ap.parse_args()
    home = os.path.expanduser(a.gemini_home)
    config = os.path.join(home, "config")
    plugin = os.path.join(config, "plugins", "lack")
    skills_dir = os.path.join(config, "skills")
    if not os.path.isdir(home):
        print("gemini home %s does not exist (is agy installed and logged in?)" % home)
        return 1
    problems = []

    for name in LINKED:
        link(os.path.join(HERE, name), os.path.join(plugin, name), a.check, problems)
    link(RULES, os.path.join(plugin, "rules", "AGENTS.md"), a.check, problems)

    recovery = os.path.join(plugin, "recovery-url")
    url = brain_remote()
    if not url:
        print("antigravity bridge: note: the brain has no git remote, so there is no %s (the guard then denies every command if the brain goes missing)" % recovery)
    else:
        try:
            with open(recovery, encoding="utf-8") as f:
                same = f.read().strip() == url
        except OSError:
            same = False
        if not same:
            if a.check:
                problems.append("%s missing or stale" % recovery)
            else:
                os.makedirs(plugin, exist_ok=True)
                with open(recovery, "w", encoding="utf-8") as f:
                    f.write(url + "\n")

    cfg_file = os.path.join(config, "config.json")
    cfg = load_json(cfg_file)
    plugins = cfg.get("plugins") if isinstance(cfg.get("plugins"), dict) else {}
    entry = plugins.get("lack") if isinstance(plugins.get("lack"), dict) else {}
    if entry.get("enabled") is not True:
        if a.check:
            problems.append('%s: plugins.lack.enabled is not true' % cfg_file)
        else:
            plugins["lack"] = dict(entry, enabled=True)
            write_json(cfg_file, dict(cfg, plugins=plugins))

    local_path = os.path.join(ROOT, ".local", "config.json")
    local = load_json(local_path)
    links = local.get("skills_links") if isinstance(local.get("skills_links"), list) else []
    if not any(isinstance(l, dict) and os.path.realpath(os.path.expanduser(str(l.get("dir", "")))) == os.path.realpath(skills_dir) for l in links):
        if a.check:
            problems.append("skills_links in %s has no entry for %s" % (local_path, skills_dir))
        else:
            links.append({"dir": skills_dir.replace(os.path.expanduser("~"), "~", 1), "exclude": SKILL_EXCLUDE})
            write_json(local_path, dict(local, skills_links=links))
    if not a.check:
        res = subprocess.run(["sh", os.path.join(ROOT, "engine", "lack"), "skills"], capture_output=True, text=True)
        if res.returncode != 0:
            problems.append("lack skills failed: %s" % (res.stdout + res.stderr).strip()[:300])
    if not os.path.isdir(os.path.join(skills_dir, "lack")):
        problems.append("the lack skill is not linked into %s (run lack skills)" % skills_dir)

    if problems:
        print("\n".join("antigravity bridge: " + p for p in problems))
        return 1
    print("antigravity bridge: plugin linked and enabled, skills linked (%s)." % home)
    return 0


if __name__ == "__main__":
    sys.exit(main())
