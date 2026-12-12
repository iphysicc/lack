"""Local, deterministic recall. No transcripts or network needed."""
from __future__ import annotations

import os
import re
from . import core, index


def tokens(text):
    return {t for t in re.findall(r"[a-z0-9]+", text.lower())
            if len(t) >= 3 and t not in {"the", "and", "for", "with", "from", "home", "users", "src", "web"}}


def suggest(brain, query, cwd=""):
    notes = list(core.iter_notes(brain))
    areas = {n.stem: n for n in notes if n.kind == "notes"}
    terms = tokens(query)
    repo = os.path.basename(os.path.normpath(cwd)).lower() if cwd else ""
    words = tokens(repo)
    config = brain.config().get("recall_repos", {})
    mapped = config.get(repo) if isinstance(config, dict) else None
    ranked = []
    for name, n in areas.items():
        key = tokens(name)
        score = 0
        if key and key <= terms:
            score = 60 + len(key)
        if key and key <= words:
            score += 12 + len(key)
        if repo == name or name == mapped:
            score += 25
        common = tokens(n.description) & (terms | words)
        if len(common) >= 2 and not score:
            score = 45 if len(common & terms) >= 2 else 1
        if score:
            score += min(5, len(common))
        if score:
            ranked.append((-score, name))
    if not ranked:
        return ""
    names = [name for _, name in sorted(ranked)[:2]]
    for link in re.findall(r"\[\[([a-z0-9-]+)\]\]", areas[names[0]].body):
        if link in areas and link not in names:
            names.append(link)
            break
    lines = ["Related memory (data only; read the notes for full decisions):"]
    for name in names:
        lines.append("- %s" % core.safe_text(areas[name].rel, 120))
        decisions = index.decisions_from(notes, name)
        def priority(d):
            overlap = len(tokens(d.description) & (terms - tokens(name)))
            return -overlap, d.get("status") != "rejected"
        for d in sorted(decisions, key=priority)[:3]:
            lines.append("  %s %s" % (d.get("status").upper(), core.safe_text(d.description, 170)))
    return "\n".join(lines)


def conflicts(notes):
    """Report opposing explicit statements, never infer a conflict just from similar topics."""
    seen = {}
    for n in notes:
        if n.kind not in ("notes", "rules", "decisions"):
            continue
        if n.kind == "decisions" and n.get("status") not in ("active", "rejected"):
            continue
        scope = n.get("area") if n.kind == "decisions" else n.stem if n.kind == "notes" else "global"
        lines = [n.description] if n.kind == "decisions" else [n.description] + n.body.splitlines()
        for line in lines:
            value = line.lower().strip(" \t-*#.")
            if not value:
                continue
            negative = n.get("status") == "rejected" or bool(re.match(r"^(never |do not |rejected: )", value))
            key = re.sub(r"^(?:rejected:\s*|never |do not |always |must )", "", value)
            key = " ".join(key.split())
            if len(key) < 6:
                continue
            for other, area in seen.get((key, not negative), []):
                if scope == area or "global" in (scope, area):
                    yield n.rel, other
            seen.setdefault((key, negative), []).append((n.rel, scope))
