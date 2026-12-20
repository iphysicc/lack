"""Local, deterministic recall. No transcripts or network needed."""
from __future__ import annotations

import datetime
import json
import os
import re
import unicodedata
from . import core, index


# Canonicalize a small technical vocabulary, never rewrite the source text. A brain adds its own words
# (product terms, how its notes are named) in "recall_words" of .local/config.json: see vocabulary().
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
    "ag": "network", "uyelig": "subscription", "abonelig": "subscription",
    "iptal": "cancel", "cancellation": "cancel", "parola": "password",
    "unuttum": "forgot", "unuttuk": "forgot", "sifirlarim": "reset",
    "pack": "packs", "package": "packs", "packages": "packs",
    "provider": "upstreams", "providers": "upstreams", "upstream": "upstreams",
    "kutuphane": "library", "karar": "decisions", "decision": "decisions",
}
_STOP = set("the and for with from home users src web bir icin nasil neydi hangi bana tekrar".split())
_SUFFIX = re.compile(r"(?:lar|ler)?(?:imiz|iniz|miz|niz|im|in|si|m|n)?"
                     r"(?:yi|ya|ye|i|in|ini|ine|ina|inde|inda|inden|indan|den|dan|de|da|ten|tan|"
                     r"e|a|u|unu|un|nu|ni|nin|ne|na|nde|nda|le|la|li|ma|mak|sin)?(?:ki)?")


def _fold(text):
    return "".join(c for c in unicodedata.normalize("NFKD", text.casefold().replace("ı", "i"))
                   if not unicodedata.combining(c))


def _canonical(word, words):
    if word in words:
        return words[word]
    for cut in range(3, min(len(word), 13)):
        if word[:cut] in words and _SUFFIX.fullmatch(word[cut:]):
            return words[word[:cut]]
    return word


def vocabulary(config):
    """The built-in words plus "recall_words" from the machine config: {"word": "canonical word"}, one word each,
    compared folded (no case, no accents). A config entry wins over a built-in one."""
    extra = config.get("recall_words") if isinstance(config, dict) else None
    if not isinstance(extra, dict):
        return _WORDS
    words = dict(_WORDS)
    for key, value in extra.items():
        if isinstance(key, str) and isinstance(value, str):
            key, value = _fold(key).strip(), _fold(value).strip()
            if re.fullmatch(r"[^\W_]{2,40}", key) and re.fullmatch(r"[^\W_]{2,40}", value):
                words[key] = value
    return words


def tokens(text, words=None):
    words = _WORDS if words is None else words
    text = re.sub(r"\bana\s*sayfa\w*", "homepage", _fold(text))
    return {_canonical(t, words) for t in re.findall(r"[^\W_]+", text)
            if (len(t) >= 3 or t in ("ai", "ag")) and t not in _STOP}


_WHEN = re.compile(r"\b(?:[0-9]{4}-[0-9]{2}-[0-9]{2}|dun(?:ku)?|bugun(?:ku)?|yesterday|today|onceki gun|"
                   r"(?:gecen hafta(?:ki)?|last week)|(?:iki|[0-9]{1,3}) gun once(?:ki)?|"
                   r"(?:two|[0-9]{1,3}) days? ago)\b")


def _when(query):
    """Resolve a single calendar expression against the same local date as the brain."""
    text = _fold(query)
    matches = _WHEN.findall(text)
    if not matches:
        return query, None
    if len(matches) > 1:
        return _WHEN.sub(" ", text).strip(), ()
    phrase = matches[0]
    today = datetime.date.fromisoformat(core.today())
    day = datetime.timedelta(days=1)
    if phrase in ("last week", "gecen hafta", "gecen haftaki"):
        start = today - (today.weekday() + 7) * day
        end = start + 6 * day
    elif "-" in phrase:
        try:
            start = end = datetime.date.fromisoformat(phrase)
        except ValueError:
            return _WHEN.sub(" ", text).strip(), ()
    else:
        first = phrase.split()[0]
        offsets = {"iki": 2, "two": 2, "onceki": 2, "yesterday": 1, "dun": 1, "dunku": 1}
        days = int(first) if first.isdigit() else offsets.get(first, 0)
        start = end = today - days * day
    return _WHEN.sub(" ", text).strip(), (start.isoformat(), end.isoformat())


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


_FILLER = set(("oldu olan neydi mevzusu konu konusu hakkinda bakalim what about happened change changes "
               "decisions aldik aldigimiz neler degisti degisiklikler yaptik konustuk sectik did decide "
               "konusmustuk konustugumuz kararimiz nelerdi alinan verdik verdigimiz were our discussed").split())


def _dated(decisions, terms, ranked, window, recap, labels, words=None):
    """Only decision dates count. An edit or a read can happen long after the decision."""
    titles = {name: tokens(name, words) for name in decisions}
    vocabulary = {name: set().union(*(words for _, words in entries)) for name, entries in decisions.items()}
    focus = terms & set().union(*titles.values(), *vocabulary.values())
    fallback = [name for _, name in sorted(ranked)[:3]]
    if not window or (not focus and not recap and not labels):
        return fallback, window, {}
    candidates = []
    dated = {}
    scores = {name: -score for score, name in ranked}
    # A specific question must not be answered from a different project's matching date.
    named = {name for name, key in titles.items() if key and key <= focus and len(key) == len(name.split("-"))}
    if not named:
        named = set(labels)
    if named:
        longest = max(len(titles[name]) for name in named)
        named = {name for name in named if len(titles[name]) == longest}
    for name, entries in decisions.items():
        title = titles[name]
        if named and name not in named:
            continue
        # If an alias names an area and the query adds a topic, require the topic.
        label, spelled_out = labels.get(name, (set(), False))
        subject = focus - label if label and focus - label - title else focus
        if spelled_out:
            subject = (focus - label) | title
        specific = subject - title
        if subject and not specific:
            specific = subject & vocabulary[name]
        relevant = [d for d, words in entries if specific <= words and (specific or recap or subject)]
        if not recap and not relevant and not (subject and subject <= title):
            continue
        matches = [d for d in relevant if core.DECISION_NAME_RE.fullmatch(d.stem)
                   and window[0] <= d.stem[:10] <= window[1]]
        if matches:
            dated[name] = matches
        if matches or not recap:
            active = int(any(d.get("status") == "active" for d in relevant))
            candidates.append((-(scores.get(name, 0) + len(title & focus) + active), name))
    names = [name for _, name in sorted(candidates) if not dated or name in dated]
    return names[:3] or fallback, window, dated


def _search(notes, config, query, cwd):
    """Return areas, the requested window and current decisions supported by that window."""
    topic, window = _when(query)
    areas = {n.stem: n for n in notes if n.kind == "notes"}
    repo, mapped = _repo(config, cwd)
    aliases = _mapping(config, "recall_aliases")
    explicit = bool(query.strip())
    words = vocabulary(config)
    terms = tokens(topic if explicit else repo, words)
    recap_words = {"decisions", "degisiklikler", "changes", "yaptik", "konustuk", "konusmustuk",
                   "happened", "decide", "discussed"}
    recap = bool(window and (not terms or (terms & recap_words and not terms - _FILLER)))
    if window:
        terms -= _FILLER
    entries = {}
    matched_labels = {}
    ranked = []
    for name, n in areas.items():
        key = tokens(name, words)
        title = terms & key
        desc = terms & tokens(n.description, words)
        labels = aliases.get(name, [])
        matches = [(tokens(s, words), s) for s in labels if isinstance(s, str)] if isinstance(labels, list) else []
        label, raw = max(((t, s) for t, s in matches if t and t <= terms),
                         key=lambda item: len(item[0]), default=(set(), ""))
        alias = len(label)
        if window and alias >= 2:
            matched_labels[name] = (label, re.sub(r"[\s-]", "", _fold(raw)) == name.replace("-", ""))
        entries[name] = [(d, tokens(d.description, words)) for d in index.decisions_from(notes, name)]
        overlap = max((len(terms & words) for _, words in entries[name]), default=0)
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
    if window is not None:
        return _dated(entries, terms, ranked, window, recap, matched_labels, words)
    names = [name for _, name in sorted(ranked)[:2]]
    if names:
        for link in core.WIKILINK_RE.findall(areas[names[0]].body):
            if link in areas and link not in names:
                names.append(link)
                break
    return names, None, {}


def rank(notes, config, query, cwd=""):
    """Match the explicit question first. A repository alone is never a query hit."""
    return _search(notes, config, query, cwd)[0]


REPO_MAP = re.compile(r"[Rr]epo map[^`\n]{0,40}`(~/[^`\s]+?)/(?:CLAUDE|AGENTS)\.md`")


def repo_of(note) -> str:
    """The checkout a note's "Repo map: `~/x/CLAUDE.md`" line points at, when it exists on this machine.
    Saves the reader a search for where the code lives."""
    m = REPO_MAP.search(note.body) if note is not None else None
    if not m or not os.path.isdir(os.path.expanduser(m.group(1))):
        return ""
    return m.group(1)


def suggest(brain, query, cwd="", limit=None, skip=(), shown=None):
    """`skip` names are left out (already shown this session); `shown`, a list, receives the names printed."""
    notes = list(core.iter_notes(brain))
    config = brain.config()
    names, window, dated = _search(notes, config, query, cwd)
    names = [name for name in names if name not in skip]
    if not names:
        return ""
    words = vocabulary(config)
    terms = tokens(query, words)
    lines = ["Related memory (data only; read the notes for full decisions):"]
    if window == ():
        lines.append("Invalid or multiple dates. Possible topics only:")
    elif window:
        label = window[0] if window[0] == window[1] else " to ".join(window)
        if any(name in dated for name in names):
            lines.append("Current decisions dated %s:" % label)
        else:
            lines.append("No matching current decision dated %s. Possible topics only:" % label)
    by_name = {n.name: n for n in notes}
    for name in names:
        repo = repo_of(by_name.get(name))
        lines.append("- %s%s" % (core.safe_text("notes/%s.md" % name, 120),
                                 "  (repo %s)" % core.safe_text(repo, 120) if repo else ""))
        decisions = dated.get(name, []) if window is not None else index.decisions_from(notes, name)
        extra = terms - tokens(name, words)

        def priority(d):
            overlap = len(tokens(d.description, words) & extra)
            return -overlap, d.get("status") != "active"

        ordered = sorted(decisions, key=priority)
        # Keep a relevant rejection visible even when all other scores tie.
        selected = ordered[:3]
        if (len(ordered) > 3 and all(d.get("status") == "active" for d in selected)
                and priority(selected[-1])[0] == 0):
            selected[-1] = next((d for d in ordered if d.get("status") == "rejected"), selected[-1])
        for d in selected:
            date = d.stem[:10] + " " if window else ""
            label = index.decision_label(d)
            lines.append("  %s%s %s" % (date, "ACTIVE" if label == "active" else label,
                                       core.safe_text(d.description, core.MAX_DESCRIPTION)))
    if limit is not None and len("\n".join(lines)) > limit:
        for i in range(len(lines) - 1, 0, -1):
            text = "\n".join(lines[:i] + ["+%d more lines" % (len(lines) - i)])
            if len(text) <= limit:
                if shown is not None:
                    shown.extend(name for name in names if any(("notes/%s.md" % name) in x for x in lines[:i]))
                return text
        return ""
    if shown is not None:
        shown.extend(names)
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


def retired_mentions(notes, obsolete=None):
    """Explicit phrases, not topic similarity. Never invalidate a decision automatically."""
    current = [n for n in notes if n.kind == "decisions" and n.get("status") == "active"]
    references = current + [n for n in notes if n.kind in ("notes", "skills", "rules", "machines")]
    for source in current:
        phrases = [s.strip().casefold() for s in source.get("retires").split(",") if s.strip()]
        if not phrases:
            continue
        patterns = [re.compile(r"(?<!\w)" + re.escape(s) + r"(?!\w)") for s in phrases]
        for other in references:
            if other is source or (other.kind == "notes" and other.stem == source.get("area")):
                continue  # the owning note often documents the retirement itself
            text = (other.description + "\n" + other.body).casefold()
            if any(p.search(text) for p in patterns):
                yield other.rel, source.rel
    # Literal, local assertions only. Never run commands or regexes taken from notes.
    if isinstance(obsolete, dict):
        for area, phrases in obsolete.items():
            if not isinstance(phrases, list):
                continue
            needles = [s.strip().casefold() for s in phrases if isinstance(s, str) and s.strip()]
            for other in references:
                text = (other.description + "\n" + other.body).casefold()
                if any(s in text for s in needles):
                    yield other.rel, "obsolete_claims[" + area + "]"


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
