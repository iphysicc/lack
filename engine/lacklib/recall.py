"""Local, deterministic recall. No transcripts or network needed."""
from __future__ import annotations

import datetime
import functools
import json
import math
import os
import re
import unicodedata
from . import core, index


class _Words(dict):
    """A vocabulary that remembers what it resolved: note bodies repeat the same few thousand words."""

    def __init__(self, *args):
        super().__init__(*args)
        self.heads = {word[:3] for word in self}
        self.forms = {}     # word -> comparison key
        self.runs = {}      # run of characters -> its tokens and identifiers


# Canonicalize a small technical vocabulary, never rewrite the source text. A brain adds its own words
# (product terms, how its notes are named) in "recall_words" of .local/config.json: see vocabulary().
_WORDS = _Words({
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
})
_STOP = set("the and for with from home users src web bir icin nasil neydi hangi bana tekrar".split())
_SUFFIX = re.compile(r"(?:lar|ler)?(?:imiz|iniz|miz|niz|im|in|si|m|n)?"
                     r"(?:yi|ya|ye|i|in|ini|ine|ina|inde|inda|inden|indan|den|dan|de|da|ten|tan|"
                     r"e|a|u|unu|un|nu|ni|nin|ne|na|nde|nda|le|la|li|ma|mak|sin)?(?:ki)?")


# Turkish endings after folding, tried in order until none fits. Each row: the letters it can end in (a cheap first
# test), the ending with what must precede it, the shortest stem left. Compound endings fall apart into these
# ("larinda" = lar + i + n + da), so the buffer letters n, s, y are rows too. Every word on both sides goes through
# the same table: an English word cut oddly still meets itself.
_ENDINGS = [(last, re.compile(pattern), stem) for last, pattern, stem in (
    ("z", r"(?<=[aeiou])[mn]iz$", 4),                                   # our, your
    ("i", r"(?<=[dt][ae])ki$", 4),                                      # the one at
    ("r", r"l[ae]r$", 3),                                               # plural
    ("ae", r"(?<=[^fstkchp])d[ae]$|(?<=[fstkchp])t[ae]$", 4),           # at; "from" is this plus n
    ("ae", r"(?<=[^aeiou])l[ae]$", 4),                                  # with
    ("aeiu", r"(?<=[^aeiou])[aeiu]$", 4),                               # accusative, dative, possessive
    ("mnsy", r"(?<=[aeiou])[mnsy]$", 4),                                # my, genitive and the buffer letters
)]
_CLASH = {"a": "e", "e": "a"}           # vowel harmony keeps "table", "handler" and "update" whole
_HARD = {"g": "k", "b": "p", "d": "t"}  # yedeg-i is yedek, kitab-i is kitap; c and its cedilla fold together


def _stem(word):
    """Fold Turkish inflection. A comparison key, never shown: it need not be a word."""
    if not word.isalpha():
        return word
    cut = True
    while cut:
        cut = False
        for last, ending, shortest in _ENDINGS:
            m = ending.search(word) if word[-1] in last else None
            if not m or m.start() < shortest:
                continue
            vowel = next((c for c in m.group() if c in "ae"), "")
            before = next((c for c in reversed(word[:m.start()]) if c in "aeiou"), "")
            if vowel and before == _CLASH[vowel]:
                continue
            word, cut = word[:m.start()], True
            break
    return word[:-1] + _HARD.get(word[-1], word[-1]) if len(word) > 3 else word


def _fold(text):
    if text.isascii():
        return text.lower()
    return "".join(c for c in unicodedata.normalize("NFKD", text.casefold().replace("ı", "i"))
                   if c < "\u0300" or not unicodedata.combining(c))


def _canonical(word, words):
    if word in words:
        return _stem(words[word])
    for cut in range(3, min(len(word), 13)) if word[:3] in words.heads else ():
        if word[:cut] in words and _SUFFIX.fullmatch(word[cut:]):
            return _stem(words[word[:cut]])
    stem = _stem(word)
    return _stem(words.get(stem, stem))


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
    return _Words(words)


def _plain(text):
    text = _fold(text)
    return re.sub(r"\bana\s*sayfa\w*", "homepage", text) if "sayfa" in text else text


def _keys(found, words):
    """Comparison keys of folded words; short and empty words drop out."""
    out = set()
    for t in found:
        if (len(t) >= 3 or t in ("ai", "ag")) and t not in _STOP:
            if t not in words.forms:
                words.forms[t] = _canonical(t, words)
            out.add(words.forms[t])
    return out


def tokens(text, words=None):
    return _keys(re.findall(r"[^\W_]+", _plain(text)), _WORDS if words is None else words)


_IDENTIFIER = re.compile(r"[^\W_]+(?:[-_.=/]+[^\W_]+)+|[^\W_]*[0-9][^\W_]*")
_SEPARATOR = re.compile(r"([-_.=/]+)")


def _code(word):
    """A bare token that identifies something: letters with digits, or a number of four digits and more."""
    return len(word) > (3 if word.isdigit() else 2) and not word.isalpha()


def _identifiers(text, partial=False):
    """Names such as CVE-2026-1234, D-68, merge=union or engine/hooks.py, whole and by path segment. The text side
    adds the leading parts (`partial`), so a shortened id finds the full one; the query side must not, or one CVE
    of a year would match them all."""
    out = set()
    for run in set(_IDENTIFIER.findall(_fold(text))):
        for piece in {run, *run.split("/")}:
            parts = _SEPARATOR.split(piece)
            if len(parts) > 1 or _code(piece):
                out.add(piece)
            if partial and len(parts) > 1:
                out.update("".join(parts[:i]) for i in range(3, min(len(parts), 12), 2))
                out.update(p for p in parts[::2] if _code(p))
    return out


_RUN = re.compile(r"[^\W_]+(?:[-_.=/]+[^\W_]+)*")


def _section_terms(text, words):
    """Tokens and identifiers of a body section. Resolved once per distinct run of characters: this is the hot path."""
    runs = set(_RUN.findall(_plain(text)))
    for run in runs:
        if run not in words.runs:
            words.runs[run] = _keys((run,), words) if run.isalpha() else (
                tokens(run, words) | _identifiers(run, partial=True))
    return set().union(*(words.runs[run] for run in runs))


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
_FILLER |= tokens(" ".join(_FILLER))
_RECAP = tokens("decisions degisiklikler changes yaptik konustuk konusmustuk happened decide discussed")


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


# Words that carry no topic. Rarity cannot catch them: Turkish chatter is rare in English notes.
_NOISE = tokens(
    "what how why when where who which this that these those does did can could should would will has have had been "
    "are was were not but you your our they them then than there here just now also only please thanks thank hello "
    "okay yes good great nice about into some any all more very let lets want need "
    "continue left off again keep going see get make sure "
    "tamam devam selam merhaba tesekkurler tesekkur sagol eline ellerine saglik guzel super harika evet hayir peki "
    "simdi sonra once bugun yarin dun aksam sabah gun saat ne neler nerede nereye nereden neden niye kim kac hangisi "
    "bunu sunu onu bunlar sunlar onlar burada orada boyle soyle oyle daha cok biraz hepsi her sey seyi gibi kadar "
    "ama ile veya cunku eger var yok olan olarak oldu olur olsun olacak yap yapalim yapar yaptin yapti misin musun "
    "lazim gerek istiyorum hadi bak bakalim bakar geldi gelir gitti")
_HEADING = re.compile(r"#{1,6}\s+(.*?)[\s#]*$")
_SECTION_CHARS = 1200       # a longer section is split again at its top-level bullets
_QUERY_TERMS = 12           # a longer query (a pasted log) is reduced to its rarest terms


def _sections(note):
    """(heading, text) pieces of a file; its description is the first, without a heading."""
    yield "", note.description
    heading, lines, size, fenced = "", [], 0, False
    for line in note.body.splitlines():
        if line.lstrip().startswith("```"):
            fenced = not fenced
        m = _HEADING.match(line) if line.startswith("#") and not fenced else None
        if m or (size > _SECTION_CHARS and not fenced and line.startswith(("- ", "* "))):
            yield heading, "\n".join(lines)
            heading = m.group(1) if m else heading
            lines, size = [heading], 0
        if not m:
            lines.append(line)
            size += len(line)
    yield heading, "\n".join(lines)


class _Index:
    """One pass over the notes, in memory only: names, descriptions, decisions and body sections as terms.

    A body hit belongs to a target: a note name, or for any other file its relative path without `.md`. A decision
    counts for its area's note."""

    def __init__(self, notes, config):
        self.notes, self.config, self.words = notes, config, vocabulary(config)
        self.areas = {n.stem: n for n in notes if n.kind == "notes"}
        self.names = {name: tokens(name, self.words) for name in self.areas}
        self.descriptions = {name: tokens(n.description, self.words) for name, n in self.areas.items()}
        self.decisions = {name: [(d, tokens(d.description, self.words)) for d in index.decisions_from(notes, name)]
                          for name in self.areas}

    @functools.cached_property
    def bodies(self):
        """(sections, postings). Built on first use: a call with only a repository or a date never needs it."""
        sections, postings = [], {}
        for n in self.notes:
            if n.kind == "rules" or n.kind == "decisions" and n.get("status") not in ("active", "rejected"):
                continue        # rules are in every session already; a superseded decision is history
            target = n.stem if n.kind == "notes" else n.get("area") if n.kind == "decisions" else ""
            if target not in self.areas:
                target = n.rel if n.kind == "open" else n.rel[:-3]
            title = tokens(target, self.words)
            for heading, text in _sections(n):
                terms = _section_terms(text, self.words)
                if not terms:
                    continue
                for term in terms | title:
                    postings.setdefault(term, []).append(len(sections))
                sections.append((target, heading, n if n.kind == "decisions" else None, len(terms)))
        return sections, postings

    def rarest(self, terms):
        """The terms worth scoring. Unknown words are dropped from a long query only: in a short one they are
        evidence that it is about something else."""
        if len(terms) <= _QUERY_TERMS:
            return terms
        postings = self.bodies[1]
        known = sorted((len(postings[t]), t) for t in terms if t in postings)
        return {t for _, t in known[:_QUERY_TERMS]}

    def search(self, query):
        """(evidence, hits), both per target. Evidence is the best score of any section sharing a word; a hit is
        {score, section, decision} and needs a section with two uncommon query words that are a fair share of the
        question, or one rare identifier. The parts of one identifier are one word: another CVE is not a match."""
        origin = {t: run for run in _RUN.findall(_plain(query)) for t in tokens(run, self.words)}
        identifiers = _identifiers(query)
        terms = self.rarest((origin.keys() | identifiers) - _NOISE - _FILLER)
        if not terms:
            return {}, {}
        sections, postings = self.bodies
        total = len(sections)
        average = sum(s[3] for s in sections) / max(1, total)
        found = {t: postings.get(t, ()) for t in terms}
        weight = {t: math.log(1 + total / (len(ids) + 0.5)) for t, ids in found.items()}
        common, rare = max(3, total * 0.08), max(3, total * 0.01)
        # "read-only" or a year is ordinary text unless rare; a file name or an assignment is always meant.
        exact = {t for t in terms & identifiers if len(found[t]) <= (common if re.search("[_.=/]", t) else rare)}
        matched = {}
        for term, ids in found.items():
            for i in ids:
                matched.setdefault(i, []).append(term)
        floor = _SHARE * sum(weight.values())
        evidence, best = {}, {}
        for i, hits in matched.items():
            target, heading, decision, size = sections[i]
            value = sum(weight[t] for t in hits)
            score = value / (0.7 + 0.3 * size / average)
            evidence[target] = max(evidence.get(target, 0), score)
            words = {origin[t] for t in hits if t in origin and len(found[t]) <= common}
            if (len(words) < 2 or value < floor) and exact.isdisjoint(hits):
                continue
            hit = best.setdefault(target, {"score": 0, "section": (0, ""), "decision": (0, None)})
            hit["score"] = max(hit["score"], score)
            kind, item = ("decision", decision) if decision else ("section", heading)
            if score > hit[kind][0]:
                hit[kind] = (score, item)
        return evidence, best


_SHARE = 0.3                # share of the query's total weight a section must cover
_STRONG = 55                # a full note name or an alias: body evidence never outranks it
_CLEARLY = 1.5              # how much better a body match must be to beat or join a weaker note


def _merge(ranked, areas, evidence, body):
    """Names from the name-level ranking plus what the bodies say: at most three, best first."""
    names = [name for _, name in sorted(ranked)[:2]]
    hits = sorted((-hit["score"], name) for name, hit in body.items())
    if not names:
        return [name for score, name in hits[:2] if -score * _CLEARLY >= -hits[0][0]]
    if hits:
        score, name = -hits[0][0], hits[0][1]
        others = [other for other in names if other != name]
        if score >= _CLEARLY * max((evidence.get(other, 0) for other in others), default=0):
            # Only a note may take the first place from a name-level hit.
            if name in areas and -min(ranked)[0] < _STRONG:
                names = [name] + others
            elif name not in names:
                names.append(name)
    if len(names) < 3 and names[0] in areas:
        for link in core.WIKILINK_RE.findall(areas[names[0]].body):
            if link in areas and link not in names:
                names.append(link)
                break
    return names


def _search(ix, query, cwd):
    """Return areas, the requested window, current decisions supported by that window and the body hits."""
    topic, window = _when(query)
    config, words = ix.config, ix.words
    repo, mapped = _repo(config, cwd)
    aliases = _mapping(config, "recall_aliases")
    explicit = bool(query.strip())
    terms = tokens(topic if explicit else repo, words)
    recap = bool(window and (not terms or (terms & _RECAP and not terms - _FILLER)))
    if window:
        terms -= _FILLER
    # A paste may still name a note, but only its rarest words count against descriptions and decisions.
    rare = ix.rarest(terms - _NOISE)
    entries = ix.decisions
    matched_labels = {}
    ranked = []
    for name, key in ix.names.items():
        title = terms & key
        desc = rare & ix.descriptions[name]
        labels = aliases.get(name, [])
        matches = [(tokens(s, words), s) for s in labels if isinstance(s, str)] if isinstance(labels, list) else []
        label, raw = max(((t, s) for t, s in matches if t and t <= terms),
                         key=lambda item: len(item[0]), default=(set(), ""))
        alias = len(label)
        if window and alias >= 2:
            matched_labels[name] = (label, re.sub(r"[\s-]", "", _fold(raw)) == name.replace("-", ""))
        overlap = max((len(rare & words) for _, words in entries[name]), default=0)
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
        names, window, dated = _dated(entries, terms, ranked, window, recap, matched_labels, words)
        if dated or recap or ranked and -min(ranked)[0] >= _STRONG:
            return names, window, dated, {}
        # "today" is often just part of the sentence: when no decision or name answers it, the bodies may.
        evidence, body = ix.search(topic)
        return _merge(ranked, ix.areas, evidence, body) if body else names, window, dated, body
    evidence, body = ix.search(query) if explicit else ({}, {})
    return _merge(ranked, ix.areas, evidence, body), None, {}, body


def rank(notes, config, query, cwd=""):
    """Match the explicit question first. A repository alone is never a query hit."""
    return _search(_Index(notes, config), query, cwd)[0]


def _load(brain):
    """Every note this machine may see (another machine's facts would mislead here), and its open items as one."""
    notes = [n for n in core.iter_notes(brain) if core.visible_on_this_machine(brain, n.rel)]
    items = "\n".join("- " + text for _, host, text in index.open_items(brain) if host in (None, brain.host))
    return notes + [core.Note(core.OPEN_FILE, "open", "open", "open", "", "", {}, items, items)] if items else notes


def _path(name):
    if name == core.OPEN_FILE:
        return name
    return (name if "/" in name else "notes/" + name) + ".md"


REPO_MAP = re.compile(r"[Rr]epo map[^`\n]{0,40}`(~/[^`\s]+?)/(?:CLAUDE|AGENTS)\.md`")


def repo_of(note) -> str:
    """The checkout a note's "Repo map: `~/x/CLAUDE.md`" line points at, when it exists on this machine.
    Saves the reader a search for where the code lives."""
    m = REPO_MAP.search(note.body) if note is not None else None
    if not m or not os.path.isdir(os.path.expanduser(m.group(1))):
        return ""
    return m.group(1)


def suggest(brain, query, cwd="", limit=None, skip=(), shown=None):
    """Pointers only: paths, headings and decision lines, never note text. `skip` names are left out (already shown
    this session); `shown`, a list, receives the names printed. A file outside notes/ is named by its relative path
    without `.md` in both."""
    ix = _Index(_load(brain), brain.config())
    names, window, dated, body = _search(ix, query, cwd)
    names = [name for name in names if name not in skip]
    if not names:
        return ""
    notes, words = ix.notes, ix.words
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
    for name in names:
        repo = repo_of(ix.areas.get(name))
        hit = body.get(name, {"section": (0, ""), "decision": (0, None)})
        heading, decided = hit["section"][1], hit["decision"][1]
        lines.append("- %s%s%s" % (core.safe_text(_path(name), 120),
                                   "  § %s" % core.safe_text(heading.replace("`", ""), 80) if heading else "",
                                   "  (repo %s)" % core.safe_text(repo, 120) if repo else ""))
        decisions = dated.get(name, []) if window is not None else index.decisions_from(notes, name)
        if decided is not None and decided not in decisions:
            decisions = [decided]       # a decision without an area note, shown under its own path
        extra = terms - tokens(name, words)

        def priority(d):
            overlap = len(tokens(d.description, words) & extra)
            return d is not decided, -overlap, d.get("status") != "active"

        ordered = sorted(decisions, key=priority)
        # Keep a relevant rejection visible even when all other scores tie.
        selected = ordered[:3]
        if (len(ordered) > 3 and all(d.get("status") == "active" for d in selected)
                and priority(selected[-1])[1] == 0):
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
                    shown.extend(name for name in names if any(_path(name) in x for x in lines[:i]))
                return text
        return ""
    if shown is not None:
        shown.extend(names)
    return "\n".join(lines)


def _holdout(ix, path):
    """Report on cases nobody tuned the ranking with. Information only: it never fails the benchmark."""
    if not path.exists():
        return []
    try:
        cases = json.loads(path.read_text(encoding="utf-8"))
        cases = [(c["query"], c.get("repo", ""), c["expect"]) for c in cases]
        if not cases or not all(isinstance(q, str) and isinstance(r, str) and (e is None or isinstance(e, str))
                                for q, r, e in cases):
            raise ValueError
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return ["Holdout: unreadable or invalid .local/recall-holdout.json."]
    first = third = 0
    misses = []
    for i, (query, repo, expected) in enumerate(cases, 1):
        result = _search(ix, query, repo)[0][:3]
        first += (result[0] if result else None) == expected
        third += expected in result if expected is not None else not result
        if (result[0] if result else None) != expected:
            misses.append("Holdout miss %d: expected %s, got %s" % (
                i, core.safe_text(expected), core.safe_text(", ".join(result) or None, 200)))
    return misses + ["Holdout hit@1: %d/%d" % (first, len(cases)), "Holdout hit@3: %d/%d" % (third, len(cases))]


def benchmark(brain):
    """Local cases never leave the machine. Null targets assert no result."""
    ix = _Index(_load(brain), brain.config())
    names = set(ix.areas)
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
        result = _search(ix, query, path)[0]
        if (result[0] if result else None) != expected:
            failures.append("Case %d: expected %s, got %s" % (
                i, core.safe_text(expected), core.safe_text(result[0] if result else None)))
    return int(bool(failures)), "\n".join(failures + _holdout(ix, brain.local / "recall-holdout.json") + [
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
