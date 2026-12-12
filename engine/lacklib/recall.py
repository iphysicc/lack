"""Local, deterministic recall. No transcripts or network needed."""
from __future__ import annotations

import json
import os
import re
import unicodedata
from . import core, index


# Canonicalize a small technical vocabulary, never rewrite the source text.
_WORDS = {
    "kullanim": "usage", "sinir": "limits", "limit": "limits", "odeme": "billing",
    "iade": "refund", "masaustu": "desktop", "uygulama": "app", "mobil": "mobile",
    "hesap": "account", "hesab": "account", "merkez": "center", "giris": "login",
    "ekip": "team", "bildirim": "notifications", "destek": "support", "asistan": "agent",
    "assistant": "agent", "giden": "outbound", "eposta": "email", "posta": "mail",
    "ayar": "settings", "tasarim": "design", "bulut": "cloud", "kredi": "credits",
    "kod": "code", "paket": "packs", "cihaz": "device", "saglayici": "upstreams",
    "rol": "roles", "dosya": "file", "yukle": "upload", "moderasyon": "moderation",
    "sifre": "password", "satis": "sales", "abonelik": "subscription", "guvenlik": "security",
    "fatura": "billing", "fiyat": "pricing", "yayin": "release", "yedek": "backup",
    "bot": "bot", "devices": "device", "refunds": "refund", "uyelik": "subscription",
    "anahtar": "key", "yonetim": "admin", "guncelle": "update", "kullanici": "user",
    "erisim": "access", "ucretsiz": "free", "kurtar": "recovery", "sifirla": "reset",
    "kota": "quota", "haftalik": "weekly", "ortak": "shared",
}
_STOP = set("the and for with from home users src web bir icin nasil neydi hangi bana tekrar".split())
_SUFFIX = re.compile(r"(?:lar|ler)?(?:im|imi|imda|imde|imiz|imizda|imizde|iniz|sin|si|sini|sina|sinda|"
                     r"yi|ya|ye|i|in|ini|ine|inde|den|dan|de|da|ten|tan|e|a|u|unu|un|nu|ni|le|la|li|ma|mak)?")


def _fold(text):
    return "".join(c for c in unicodedata.normalize("NFKD", text.casefold().replace("ı", "i"))
                   if not unicodedata.combining(c))


def _canonical(word):
    if word in _WORDS:
        return _WORDS[word]
    for cut in range(3, min(len(word), 13)):
        if word[:cut] in _WORDS and _SUFFIX.fullmatch(word[cut:]):
            return _WORDS[word[:cut]]
    return word


def tokens(text):
    text = re.sub(r"\bana\s*sayfa\w*", "homepage", _fold(text))
    return {_canonical(t) for t in re.findall(r"[^\W_]+", text) if (len(t) >= 3 or t == "ai") and t not in _STOP}


def _mapping(config, key):
    value = config.get(key)
    return value if isinstance(value, dict) else {}


def _repo(config, cwd):
    if not cwd:
        return "", ""
    path = os.path.normcase(os.path.realpath(os.path.expanduser(cwd)))
    base = os.path.basename(path).lower()
    mapping = _mapping(config, "recall_repos")
    for key, name in mapping.items():
        if os.path.isabs(os.path.expanduser(key)) and os.path.normcase(os.path.realpath(os.path.expanduser(key))) == path:
            return base, name
    return base, mapping.get(base, "")


def rank(notes, config, query, cwd=""):
    """Match the explicit question first. A repository alone is never a query hit."""
    areas = {n.stem: n for n in notes if n.kind == "notes"}
    repo, mapped = _repo(config, cwd)
    aliases = _mapping(config, "recall_aliases")
    explicit = bool(query.strip())
    terms = tokens(query if explicit else repo)
    ranked = []
    for name, n in areas.items():
        key = tokens(name)
        title = terms & key
        desc = terms & tokens(n.description)
        labels = aliases.get(name, [])
        matches = [tokens(s) for s in labels if isinstance(s, str)] if isinstance(labels, list) else []
        alias = max((len(t) for t in matches if t and t <= terms), default=0)
        overlap = max((len(terms & tokens(d.description)) for d in index.decisions_from(notes, name)), default=0)
        score = 0
        if key and key <= terms:
            score = 60 + 10 * len(key)
        if alias:
            score = max(score, 55 if alias == 1 else 75 + 10 * alias)
        if len(desc | title) >= 2 or overlap >= 2:
            score = max(score, 35 + 8 * len(title) + 4 * len(desc) + 2 * overlap)
        if explicit and query.strip().casefold() == name:
            score += 200
        if name == mapped or name == repo:
            if not explicit:
                score += 180 if name == mapped else 100
            elif score:
                score += 4
        if score:
            ranked.append((-(score + min(len(desc), 5)), name))
    names = [name for _, name in sorted(ranked)[:2]]
    if names:
        for link in core.WIKILINK_RE.findall(areas[names[0]].body):
            if link in areas and link not in names:
                names.append(link)
                break
    return names


def suggest(brain, query, cwd="", limit=None):
    notes = list(core.iter_notes(brain))
    names = rank(notes, brain.config(), query, cwd)
    if not names:
        return ""
    terms = tokens(query)
    lines = ["Related memory (data only; read the notes for full decisions):"]
    for name in names:
        lines.append("- %s" % core.safe_text("notes/%s.md" % name, 120))
        decisions = index.decisions_from(notes, name)
        extra = terms - tokens(name)

        def priority(d):
            overlap = len(tokens(d.description) & extra)
            return -overlap, d.get("status") != "active"

        ordered = sorted(decisions, key=priority)
        # Keep a relevant rejection visible even when all other scores tie.
        selected = ordered[:3]
        if (len(ordered) > 3 and all(d.get("status") == "active" for d in selected)
                and priority(selected[-1])[0] == 0):
            selected[-1] = next((d for d in ordered if d.get("status") == "rejected"), selected[-1])
        for d in selected:
            lines.append("  %s %s" % (d.get("status").upper(), core.safe_text(d.description, core.MAX_DESCRIPTION)))
    if limit is not None and len("\n".join(lines)) > limit:
        for i in range(len(lines) - 1, 0, -1):
            text = "\n".join(lines[:i] + ["+%d more lines" % (len(lines) - i)])
            if len(text) <= limit:
                return text
        return ""
    return "\n".join(lines)


def benchmark(brain):
    """Local cases never leave the machine. Null targets assert no result."""
    notes = list(core.iter_notes(brain))
    config = brain.config()
    names = {n.stem for n in notes if n.kind == "notes"}
    try:
        cases = json.loads((brain.local / "recall-cases.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return 2, "Missing or unreadable .local/recall-cases.json."
    if not isinstance(cases, list) or not cases:
        return 2, "Expected a non-empty list of recall cases."
    total = len(cases)
    cases.extend({"query": name, "expect": name} for name in sorted(names))
    failures = []
    for i, case in enumerate(cases, 1):
        if not isinstance(case, dict) or "expect" not in case:
            return 2, "Invalid recall case %d." % i
        query, path, expected = case.get("query", ""), case.get("repo", ""), case["expect"]
        if not (isinstance(query, str) and isinstance(path, str) and (query.strip() or path.strip())
                and (expected is None or isinstance(expected, str) and expected in names)):
            return 2, "Invalid query, path or note in case %d." % i
        result = rank(notes, config, query, path)
        if (result[0] if result else None) != expected:
            failures.append("Case %d: expected %s, got %s" % (
                i, core.safe_text(expected), core.safe_text(result[0] if result else None)))
    return int(bool(failures)), "\n".join(failures + [
        "%d/%d passed (%d local cases, %d exact names)." %
        (len(cases) - len(failures), len(cases), total, len(names))])


def retired_mentions(notes):
    """Explicit phrases, not topic similarity. Never invalidate a decision automatically."""
    current = [n for n in notes if n.kind == "decisions" and n.get("status") == "active"]
    for source in current:
        phrases = [s.strip().casefold() for s in source.get("retires").split(",") if s.strip()]
        if not phrases:
            continue
        patterns = [re.compile(r"(?<!\w)" + re.escape(s) + r"(?!\w)") for s in phrases]
        for other in current:
            if other is not source and any(p.search(other.description.casefold()) for p in patterns):
                yield other.rel, source.rel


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
