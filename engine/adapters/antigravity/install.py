#!/usr/bin/env python3
"""Wire the Antigravity CLI (`agy`) and Antigravity to this brain, or check the wiring (`--check`). Idempotent.

  python3 <brain>/engine/adapters/antigravity/install.py [--check] [--gemini-home DIR]

1. `<home>/config/plugins/lack/`: links to plugin.json, hooks.json and hooks/ of this directory, and
   `rules/AGENTS.md` linked to bridge-rules.md (the brain never carries a file named AGENTS.md).
2. `recovery-url` in that plugin directory: the brain's git remote, so the guard can still allow the clone
   that restores a missing brain. Written only when the remote is a credential-free `https://github.com/owner/repo`
   (the one form the guard's recovery clone accepts); anything else is reported and nothing is written.
3. Skills: adds `<home>/config/skills` to `skills_links` in <brain>/.local/config.json and runs `lack skills`.
4. `<home>/config/config.json`: `plugins.lack.enabled = true`, last, and only when everything above is in place.

Nothing is changed when a config file is unreadable or not the expected JSON shape, or when a link or file already
exists and is not ours: the problem is reported with its path and the plugin is not enabled.
`--check` changes nothing and exits 1 unless the installation works as installed by this script."""
import argparse
import json
import os
import re
import subprocess
import sys

HERE = os.path.dirname(os.path.realpath(__file__))
# The brain: LACK_HOME, else three levels above this directory (antigravity -> adapters -> engine -> root).
ROOT = os.path.realpath(os.path.expanduser(os.environ.get("LACK_HOME") or os.path.dirname(os.path.dirname(os.path.dirname(HERE)))))
RULES = os.path.join(HERE, "bridge-rules.md")
LINKED = ("plugin.json", "hooks.json", "hooks")
# Skills that only make sense in Claude Code, or that start Antigravity itself.
SKILL_EXCLUDE = ["subagent-routing", "codex-agent", "antigravity-agent"]
# The form hooks/pre-tool-use.py accepts for the recovery clone (ORIGIN_RE there).
ORIGIN_RE = re.compile(r"https://github\.com/[A-Za-z0-9-]{1,39}/[A-Za-z0-9._-]{1,100}")


class Bad(Exception):
    """A config file or field that must not be touched; the message names the path."""


def read_json(path):
    """{} for a missing file; raises Bad for unreadable content, invalid JSON or a non-object."""
    try:
        with open(path, encoding="utf-8") as f:
            text = f.read()
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as e:
        raise Bad("%s: cannot be read (%s); left unchanged" % (path, e))
    try:
        data = json.loads(text)
    except ValueError as e:
        raise Bad("%s: not valid JSON (%s); left unchanged" % (path, e))
    if not isinstance(data, dict):
        raise Bad("%s: top level is not a JSON object; left unchanged" % path)
    return data


def write_json(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = "%s.tmp.%d" % (path, os.getpid())
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
        f.write("\n")
    os.replace(tmp, path)


def link_state(src, dst):
    """'ok' (dst links to an existing src), 'missing', 'nosrc' (src does not exist) or 'conflict' (anything else
    at dst: a real file or directory, or a link elsewhere, dangling or not)."""
    if not os.path.exists(src):
        return "nosrc"
    if os.path.islink(dst):
        return "ok" if os.path.realpath(dst) == os.path.realpath(src) else "conflict"
    return "conflict" if os.path.lexists(dst) else "missing"


def recovery_url():
    """(url, note): a credential-free https github URL of the brain's origin, or ('', why it is not usable)."""
    res = subprocess.run(["git", "-C", ROOT, "remote", "get-url", "origin"], capture_output=True, text=True)
    if res.returncode != 0 or not res.stdout.strip():
        return "", "the brain has no git remote"
    url = res.stdout.strip()
    if url.endswith(".git"):
        url = url[:-4]
    if not ORIGIN_RE.fullmatch(url) or url.endswith("."):
        return "", "the brain's git remote is not a plain https://github.com/owner/repo URL"
    return url, ""


def skill_link_problem(skills_dir):
    """None when <skills_dir>/lack is a link to this brain's lack skill, else what is wrong."""
    link = os.path.join(skills_dir, "lack")
    want = os.path.join(ROOT, "skills", "lack")
    if not os.path.isfile(os.path.join(want, "SKILL.md")):
        return "this brain has no skills/lack/SKILL.md"
    if not os.path.islink(link):
        return "%s is %s, not a link to %s" % (link, "missing" if not os.path.lexists(link) else "not a link", want)
    if os.path.realpath(link) != os.path.realpath(want):
        return "%s links to %s, not to %s" % (link, os.path.realpath(link), want)
    if not os.path.isfile(os.path.join(link, "SKILL.md")):
        return "%s has no SKILL.md" % link
    return None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--gemini-home", default=os.environ.get("GEMINI_HOME") or os.path.expanduser("~/.gemini"))
    a = ap.parse_args()
    home = os.path.expanduser(a.gemini_home)
    config = os.path.join(home, "config")
    plugin = os.path.join(config, "plugins", "lack")
    skills_dir = os.path.join(config, "skills")
    cfg_file = os.path.join(config, "config.json")
    local_path = os.path.join(ROOT, ".local", "config.json")
    recovery = os.path.join(plugin, "recovery-url")
    if not os.path.isdir(home):
        print("gemini home %s does not exist (is agy installed and logged in?)" % home)
        return 1
    problems = []
    notes = []

    # 1. Read and validate everything before changing anything.
    try:
        cfg = read_json(cfg_file)
        plugins = cfg.get("plugins", {})
        if not isinstance(plugins, dict):
            raise Bad("%s: \"plugins\" is not an object; left unchanged" % cfg_file)
        entry = plugins.get("lack", {})
        if not isinstance(entry, dict):
            raise Bad("%s: \"plugins.lack\" is not an object; left unchanged" % cfg_file)
        local = read_json(local_path)
        links = local.get("skills_links", [])
        if not isinstance(links, list):
            raise Bad("%s: \"skills_links\" is not a list; left unchanged" % local_path)
    except Bad as e:
        print("antigravity bridge: %s" % e)
        return 1

    wanted = [(os.path.join(HERE, n), os.path.join(plugin, n)) for n in LINKED] + [(RULES, os.path.join(plugin, "rules", "AGENTS.md"))]
    states = [(src, dst, link_state(src, dst)) for src, dst in wanted]
    for src, dst, st in states:
        if st == "nosrc":
            problems.append("%s does not exist in this brain" % src)
        elif st == "conflict":
            problems.append("%s exists and is not a link to %s; left alone (resolve it by hand)" % (dst, src))
        elif st == "missing" and a.check:
            problems.append("%s missing" % dst)

    url, why = recovery_url()
    try:
        with open(recovery, encoding="utf-8") as f:
            have = f.read().strip()
    except OSError:
        have = None
    if url:
        if have is not None and have != url:
            if a.check:
                problems.append("%s is stale (does not match the brain's remote)" % recovery)
        elif have is None and a.check:
            problems.append("%s missing" % recovery)
    else:
        if have is not None and not ORIGIN_RE.fullmatch(have):
            problems.append("%s is not a credential-free https://github.com/owner/repo URL; remove it" % recovery)
        notes.append("%s, so recovery-url is not written (the guard then denies every command if the brain goes missing)" % why)

    skills_dir_real = os.path.realpath(skills_dir)
    has_entry = any(isinstance(l, dict) and os.path.realpath(os.path.expanduser(str(l.get("dir", "")))) == skills_dir_real for l in links)
    if not has_entry and a.check:
        problems.append("skills_links in %s has no entry for %s" % (local_path, skills_dir))

    # 2. Apply, only when nothing conflicts.
    if not a.check and not problems:
        for src, dst, st in states:
            if st == "missing":
                os.makedirs(os.path.dirname(dst), exist_ok=True)
                os.symlink(src, dst)
        if url and have != url:
            os.makedirs(plugin, exist_ok=True)
            with open(recovery, "w", encoding="utf-8") as f:
                f.write(url + "\n")
        if not has_entry:
            links.append({"dir": skills_dir.replace(os.path.expanduser("~"), "~", 1), "exclude": SKILL_EXCLUDE})
            write_json(local_path, dict(local, skills_links=links))
        res = subprocess.run(["sh", os.path.join(ROOT, "engine", "lack"), "skills"], capture_output=True, text=True)
        if res.returncode != 0:
            problems.append("lack skills failed: %s" % (res.stdout + res.stderr).strip()[:300])

    # 3. The skill link must really be there, then (and only then) the plugin is enabled.
    if not problems:
        bad = skill_link_problem(skills_dir)
        if bad:
            problems.append("the lack skill is not linked into %s: %s" % (skills_dir, bad))
    if not problems:
        if entry.get("enabled") is not True:
            if a.check:
                problems.append("%s: plugins.lack.enabled is not true" % cfg_file)
            else:
                plugins["lack"] = dict(entry, enabled=True)
                write_json(cfg_file, dict(cfg, plugins=plugins))

    for n in notes:
        print("antigravity bridge: note: " + n)
    if problems:
        print("\n".join("antigravity bridge: " + p for p in problems))
        return 1
    print("antigravity bridge: plugin linked and enabled, skills linked (%s)." % home)
    return 0


if __name__ == "__main__":
    sys.exit(main())
