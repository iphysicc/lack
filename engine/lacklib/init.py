"""lack init: turn a fresh copy of the template into one person's brain.

Writes the starter rules (rules/core.md, rules/working.md), me/profile.md and open.md from engine/templates/
with the owner's name, the assistant's name and the reply language, and records the English-only choice in
.local/config.json. Existing files are kept unless --force. Refuses while `origin` is the public template or
any public repository: the engine commits and pushes the brain on its own, and a brain is private.
"""
from __future__ import annotations

import json
import re
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import List, Optional, Tuple

from . import core

TEMPLATES = Path(__file__).resolve().parent.parent / "templates"
FILES = (("core.md", "rules/core.md"), ("working.md", "rules/working.md"),
         ("profile.md", "me/profile.md"), ("open.md", "open.md"))
NAME_RE = re.compile(r"^[^\x00-\x1f{}\\`\"<>]{1,40}$")
ORIGIN_RE = re.compile(r"^(?:https://github\.com/|git@github\.com:|ssh://git@github\.com/)"
                       r"([A-Za-z0-9-]{1,39})/([A-Za-z0-9._-]{1,100}?)(?:\.git)?/?$")


def origin_repo(brain: core.Brain) -> Optional[Tuple[str, str]]:
    rc, out, _ = brain.git("remote", "get-url", "origin", timeout=10)
    m = ORIGIN_RE.match(out.strip()) if rc == 0 else None
    return (m.group(1), m.group(2)) if m else None


def is_upstream(repo: Optional[Tuple[str, str]]) -> bool:
    return repo is not None and "%s/%s" % (repo[0].lower(), repo[1].lower()) == core.UPSTREAM_REPO


def is_public(owner: str, repo: str, timeout: float = 8.0) -> Optional[bool]:
    """True when GitHub serves the repo without credentials, False on 404, None when it cannot tell."""
    req = urllib.request.Request("https://api.github.com/repos/%s/%s" % (owner, repo),
                                 headers={"User-Agent": "lack-init", "Accept": "application/vnd.github+json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status == 200
    except urllib.error.HTTPError as e:
        return False if e.code == 404 else None
    except Exception:  # noqa: BLE001  (offline, DNS, proxy)
        return None


def language_rule(owner: str, language: str, english_brain: bool) -> str:
    if not language.isascii():
        language = '"%s"' % language          # a verbatim name; the English-only lint skips quoted text
    if language.strip().lower() in ("english", "en"):
        return "Everything is English: replies to %s, brain files, skills, notes and briefs." % owner
    if english_brain:
        return ("Text for %s (replies, questions, approval prompts) is in %s. Everything an AI reads is English: "
                "brain files, skills, repo maps, briefs, scratch notes." % (owner, language))
    return "Text for %s (replies, questions, approval prompts) and the brain's notes are in %s." % (owner, language)


def _ask(prompt: str, default: str = "") -> str:
    try:
        got = input("%s%s: " % (prompt, " [%s]" % default if default else "")).strip()
    except EOFError:
        got = ""
    return got or default


def run(brain: core.Brain, owner: Optional[str], assistant: Optional[str], language: Optional[str],
        english_brain: Optional[bool], allow_public: bool = False, force: bool = False,
        check_public=is_public) -> Tuple[int, List[str]]:
    msgs: List[str] = []
    repo = origin_repo(brain)
    if is_upstream(repo):
        return 1, ["origin is the public Lack template (github.com/%s). Create your own PRIVATE repository from it "
                   "(\"Use this template\" -> Private), clone that to ~/lack, and run lack init there." % core.UPSTREAM_REPO]
    if repo is not None and not allow_public:
        pub = check_public(*repo)
        if pub:
            return 1, ["origin github.com/%s/%s is public. The engine commits and pushes your notes there on its own: "
                       "make the repository private, then run lack init again (or pass --allow-public if you "
                       "really want a public brain)." % repo]
        if pub is None:
            msgs.append("Could not check whether github.com/%s/%s is private (offline?). Make sure it is." % repo)
    if repo is None:
        msgs.append("No GitHub origin: the brain stays on this machine until you add a private repository as "
                    "`origin` (sync then pushes to it).")

    interactive = sys.stdin is not None and sys.stdin.isatty()
    if owner is None and interactive:
        owner = _ask("Your name (how the assistant refers to you)")
    if assistant is None:
        assistant = _ask("Assistant name", "Lack") if interactive else "Lack"
    if language is None:
        language = _ask("Language for replies to you", "English") if interactive else "English"
    if english_brain is None:
        english_brain = True
        if interactive and language.strip().lower() not in ("english", "en"):
            english_brain = _ask("Keep brain files in English? (recommended: models read English best) y/n", "y") \
                .lower().startswith("y")
    for label, value in (("owner name", owner), ("assistant name", assistant), ("language", language)):
        if not value or not NAME_RE.match(value.strip()):
            return 2, msgs + ["%s missing or invalid (1-40 characters, no quotes, braces or control characters). "
                              "Pass --owner NAME (and optionally --assistant, --language)." % label]
    owner, assistant, language = owner.strip(), assistant.strip(), language.strip()

    values = {"owner": owner, "assistant": assistant,
              "language_rule": language_rule(owner, language, english_brain)}
    written: List[str] = []
    for src, rel in FILES:
        dst = brain.abs(rel)
        if dst.exists() and not force:
            msgs.append("kept %s (exists; --force overwrites it)" % rel)
            continue
        text = (TEMPLATES / src).read_text(encoding="utf-8")
        for k, v in values.items():
            text = text.replace("{%s}" % k, v)
        dst.parent.mkdir(parents=True, exist_ok=True)
        core.atomic_write(dst, text)
        written.append(rel)
        msgs.append("wrote %s" % rel)

    cfg_path = brain.ensure_local() / "config.json"
    cfg = brain.config()
    cfg["english_only"] = bool(english_brain)
    names = [n for n in (owner, assistant) if not n.isascii()]
    if names:
        old = cfg.get("allowed_words") if isinstance(cfg.get("allowed_words"), list) else []
        cfg["allowed_words"] = old + [n for n in names if n not in old]
    core.atomic_write(cfg_path, json.dumps(cfg, indent=2) + "\n")
    msgs.append("set english_only=%s in .local/config.json" % ("true" if english_brain else "false"))
    if written:
        # Commit what init wrote (sync leaves files written outside a session alone for two minutes), and
        # count the starter rules as reviewed: the owner just chose them.
        rc, _, err = brain.git("add", "--", *written)
        if rc == 0:
            rc, _, err = brain.git("commit", "-q", "-m", "lack init: starter rules and profile for %s" % owner,
                                   "--", *written)
        if rc == 0:
            from . import sync
            sync.rules_review_ack(brain)
            msgs.append("committed %s; lack sync pushes it" % ", ".join(written))
        else:
            msgs.append("could not commit (%s); set git user.name and user.email in %s, then commit %s yourself"
                        % (core.safe_text(err.strip(), 120, quote=False), brain.root, " ".join(written)))
    from .setup import _tilde
    msgs.append("Next: sh %s/engine/lack setup --apply && sh %s/engine/lack skills && sh %s/engine/lack setup --check, "
                "then start a new Claude Code session." % ((_tilde(brain.root),) * 3))
    return 0, msgs
