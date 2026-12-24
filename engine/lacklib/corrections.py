"""lacklib.corrections: list the moments the human corrected the agent, from past session transcripts.

A periodic review reads this list and proposes rule changes to the human. This module only reads
transcripts (private chat history) and never writes rules; the one thing it writes is the
"reviewed up to now" mark under the brain's .local/. It also measures the detector: corrections that
were already turned into a rule (a write under rules/ right after a human message) and which of them it
misses.

A message is scored, not matched on one word: "no" or "it broke" is usually about the product, while a
correction speaks to the agent about what it does or how it should work. See SIGNALS and _score.
"""
from __future__ import annotations

import json
import os
import re
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import List, Optional, Tuple

from . import core

MAX_HUMAN_CHARS = 1500       # longer messages are pastes, not corrections
MAX_LINE_CHARS = 200_000     # a transcript line this long cannot be a short human message
TEXT_LIMIT = 300
MARK_FILE = "corrections-seen"
RULE_WRITE_TOOLS = frozenset(("Write", "Edit", "MultiEdit"))
MAX_UNMATCHED = 10
SKIP_PROJECT = "lack-skilltest"      # sessions `lack skilltest` ran: prompts written by a script, not by the human

THRESHOLD = 3
SHORT = 80                   # "wrong ..." this short is a verdict on the agent's last reply


def _rx(pattern: str):
    return re.compile(r"(?<!\w)(?:" + pattern + r")(?!\w)")


_SENTENCE = r"(?:^|(?<=\n)|(?<=[.!?] ))"
# Turkish "you are ...ing" asks for an opinion with these verbs (suggest, think, say, want, know, see ...);
# the last two alternatives are loanwords that only look like the verb form (versiyon, fonksiyon).
_NOT_A_HABIT = (r"(?!(?:oner|dusun|di|de|ist|bil|gor|anl|hatirl|sev|nap|yoruml|\w+[ae]bil)[iu]?[iu]yo"
                r"|versiyon|\w*[knp]siyon)")

# (name shown to the reader, weight, pattern). English and Turkish; a signal counts once per message.
# Patterns are written for _plain() text: lowercase, Turkish letters as ASCII.
SIGNALS = (
    ("stop doing", 3, _rx(r"\w+m[ae]y[iu] (?:birak|kes)\w*|stop \w+ing")),
    ("you keep", 3, _rx(r"you(?:'re| are)? (?:keep|always|constantly|never)")),
    ("you do this", 2, _rx(_NOT_A_HABIT + r"\w{2,}[iu]yo(?:r?sun(?:uz)?|n)|why (?:do|did|are|were) you")),
    ("you did not", 2, _rx(r"\w{2,}(?:madin|medin|mamissin|memissin)|unut(?:tun|mussun)"
                           r"|you (?:forgot|skipped|ignored|didn't|did not)|why (?:didn't|don't) you")),
    ("habit", 2, _rx(r"huy(?:un|unu|undan|unuz|unuzu)|her (?:seferinde|defasinda|\w+[dt][iu]g[iu]m(?:iz)?da)"
                     r"|kac (?:kere|kez|defa)|every (?:single )?time|habit|how many times")),
    ("told you", 2, _rx(r"dedim ya|i (?:already )?(?:told|asked) you|i said")),
    ("standing order", 2, _rx(_SENTENCE + r"(?:bundan (?:sonra|boyle)|bir daha|from now on|going forward|always|never)")),
    ("from now on", 2, _rx(r"bundan (?:sonra|boyle)|bir daha|bidaha|from now on|going forward|don't ever")),
    ("addressed", 1, _rx(r"sen|sana|seni|senin|senden|sende|you|your|you're")),
    ("often", 1, _rx(r"surekli|hep|genelde|yine|again|all the time")),
    ("now on", 1, _rx(r"artik|her zaman|asla|always|never|anymore")),
    ("don't", 1, _rx(r"(?:yap|et|koy|sor|soyle|de|yaz|kullan|dokun|dillendir|birak)m[ae](?:yin)?|birak|kes"
                     r"|gerek yok|don't|do not|stop|no need to")),
    ("things like this", 1, _rx(r"(?:bu gibi|bunun gibi|boyle|bu tur|bu tarz) (?:\w+ ){0,2}sey\w*"
                                r"|(?:things|stuff) like (?:this|that)|this kind of")),
    ("why", 1, _rx(r"niye|neden|why")),
    ("said before", 1, _rx(r"(?:de|soyle)mistim")),
    ("way of working", 1, _rx(r"kural\w*|belle[gk]\w*|hafiza\w*|beyin\w*|beyn\w*|skill\w*|session\w*|oturum\w*"
                              r"|(?:sub)?agent\w*|ajan\w*|commit\w*|deploy\w*|test\w*|ozet\w*|rapor\w*|aciklama\w*"
                              r"|rules?|memory|summar(?:y|ies)|explanations?|opus\w*|sonnet\w*|haiku\w*")),
)
_VERDICT = _rx(r"^(?:hayir,? |no,? )?(?:(?:bu|this is|that's|that is) )?(?:oyle degil|yanlis|wrong|not what i)")
# Pasted documents, prompts and agent output: list markers, code, bold, an opening quote, "1) ... 2)".
_PASTE = re.compile(r"^\s*(?:[-*#>] |\d+[.)] )|`|^\s*[\"“]|\*\*|\d\) .*\d\) ", re.M)
_TO_AGENT = frozenset(("stop doing", "you keep", "you do this", "you did not", "habit", "told you",
                       "standing order", "addressed", "don't"))
_ABOUT_CONDUCT = frozenset(("stop doing", "you keep", "you do this", "you did not", "habit", "told you",
                            "standing order", "from now on", "don't", "things like this"))
_APPROVAL = _rx(r"onayl[iu]yor(?:um|uz)|onayladi(?:m|k)|onay verdim|approved?|lgtm")


@dataclass
class Candidate:
    when: str        # YYYY-MM-DD HH:MM local time
    session: str     # first 8 chars of the session id
    project: str     # project directory name
    phrase: str      # why it matched: signal names, or the configured phrase
    text: str        # the message, through core.safe_text, cut to 300 chars


@dataclass
class Recorded:
    when: str        # YYYY-MM-DD HH:MM local time of the human message
    session: str     # first 8 chars of the session id
    project: str     # project directory name
    matched: bool    # whether the detector matches the message
    text: str        # the message, through core.safe_text, cut to 300 chars
    approval: bool = False      # not matched, and the human approved a change the agent had proposed


def _fold(s: str) -> str:
    """Case-fold for matching: Python's lower() turns I into a dotted i and keeps a dotless one apart,
    so both i variants (and the capital dotted one) are mapped to a plain i on both sides."""
    s = s.replace("’", "'").replace("ʼ", "'")
    return s.replace("İ", "i").lower().replace("ı", "i")


_ASCII = str.maketrans("şğüöç", "sguoc")


def _plain(s: str) -> str:
    """_fold, plus the other Turkish letters as ASCII: people type "surekli" as often as "sürekli"."""
    return _fold(s).translate(_ASCII)


def _phrase_res(brain) -> list:
    """.local/config.json "correction_phrases" (a list of strings in any language); each matches on its own."""
    extra = brain.config().get("correction_phrases", [])
    if not isinstance(extra, list):
        return []
    phrases = [p.strip() for p in extra if isinstance(p, str) and p.strip() and len(p) <= 80]
    return [(p, _rx(re.escape(_fold(p)))) for p in phrases]


def _score(text: str) -> Tuple[int, List[str]]:
    """(score, names of the signals found). Zero unless the message both speaks to the agent and is about
    conduct: a bug report has neither, a plain request has only the first."""
    plain = _plain(text).strip()
    hits = {name: weight for name, weight, rx in SIGNALS if rx.search(plain)}
    if hits.keys() & {"you do this", "you did not", "you keep"}:
        hits.pop("addressed", None)      # the verb already says "you"
    if "standing order" in hits:
        hits.pop("from now on", None)
    if hits.keys() & {"standing order", "from now on", "you keep"}:
        hits.pop("now on", None)
    new_routine = {"now on", "way of working"} <= hits.keys()      # "from today you split the work like this"
    counts = bool(hits.keys() & _TO_AGENT) and (new_routine or bool(hits.keys() & _ABOUT_CONDUCT))
    score = sum(hits.values()) if counts else 0
    if _VERDICT.search(plain):
        hits["not this"] = THRESHOLD if len(plain) <= SHORT else 1
        score = sum(hits.values()) if counts or len(plain) <= SHORT or "addressed" in hits else 0
    if _PASTE.search(plain):
        score -= 2
    return score, sorted(hits, key=lambda n: -hits[n])


def _match(text: str, res=()) -> Optional[str]:
    """Why this message looks like a correction (at most three signals), or None."""
    folded = _fold(text)
    for phrase, rx in res:
        if rx.search(folded):
            return phrase
    score, names = _score(text)
    return ", ".join(names[:3]) if score >= THRESHOLD else None


def _parse_ts(value) -> Optional[float]:
    """ISO 8601 timestamp to epoch seconds; naive times count as local."""
    if not isinstance(value, str) or not value:
        return None
    s = value.strip()
    if s.endswith(("Z", "z")):
        s = s[:-1] + "+00:00"
    s = re.sub(r"(\.\d+)", lambda m: (m.group(1) + "000000")[:7], s, count=1)   # fromisoformat wants 3 or 6 digits
    try:
        return datetime.fromisoformat(s).timestamp()
    except (ValueError, OverflowError, OSError):
        return None


def _human_text(obj) -> Optional[str]:
    """The text of a human turn, or None when this line is not one."""
    if not isinstance(obj, dict) or obj.get("type") != "user":
        return None
    if obj.get("isSidechain") or obj.get("isMeta"):
        return None
    if "userType" in obj and obj.get("userType") != "external":
        return None
    # Only what the human typed: the harness also writes user-role lines for hook output, task notifications,
    # slash-command expansions and prompts another session sent. Those carry an origin or turnOrigin other
    # than "human" (checked only when the keys exist: older transcripts have neither).
    origin = obj.get("origin")
    if isinstance(origin, dict) and "kind" in origin and origin.get("kind") != "human":
        return None
    if "turnOrigin" in obj and obj.get("turnOrigin") != "human":
        return None
    msg = obj.get("message")
    content = msg.get("content") if isinstance(msg, dict) else None
    if isinstance(content, str):
        text = content
    elif isinstance(content, list):
        parts = []
        for b in content:
            if not isinstance(b, dict):
                continue
            if b.get("type") == "tool_result":
                return None
            if b.get("type") == "text" and isinstance(b.get("text"), str):
                parts.append(b["text"])
        text = "\n".join(parts)
    else:
        return None
    text = text.strip()
    if not text or text.startswith("<") or len(text) > MAX_HUMAN_CHARS:
        return None
    return text


def _mark_value(brain) -> float:
    try:
        return float((brain.local / MARK_FILE).read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return 0.0


def _projects_dir(projects_dir: Optional[Path]) -> Path:
    return Path(projects_dir) if projects_dir is not None else Path.home() / ".claude" / "projects"


def _session_files(root: Path) -> List[Path]:
    return sorted(p for p in root.glob("*/*.jsonl") if SKIP_PROJECT not in p.parent.name) if root.is_dir() else []


def _writes_rule(brain, obj) -> bool:
    """True for an assistant tool call that writes a .md file under the brain's rules/ directory."""
    if not isinstance(obj, dict) or obj.get("type") != "assistant" or obj.get("isSidechain"):
        return False
    msg = obj.get("message")
    content = msg.get("content") if isinstance(msg, dict) else None
    if not isinstance(content, list):
        return False
    for b in content:
        if not isinstance(b, dict) or b.get("type") != "tool_use" or b.get("name") not in RULE_WRITE_TOOLS:
            continue
        inp = b.get("input")
        fp = inp.get("file_path") if isinstance(inp, dict) else None
        if not isinstance(fp, str) or not (os.path.isabs(fp) or fp.startswith("~")):
            continue     # a relative path would resolve against the wrong directory
        rel = brain.rel(fp)
        if rel is not None and rel.startswith("rules/") and rel.endswith(".md"):
            return True
    return False


def _scan_rule_writes(brain, cutoff: float, now: float, files: List[Path]) -> list:
    """(message ts, session id, project, text) per human message that a later rules/ write answered."""
    out = []
    for path in files:
        try:
            if path.is_symlink() or not path.is_file() or path.stat().st_mtime < cutoff:
                continue
            last: Optional[Tuple[float, str]] = None
            with open(path, encoding="utf-8", errors="replace") as f:
                for line in f:
                    try:
                        if len(line) > MAX_LINE_CHARS:
                            continue
                        obj = json.loads(line)
                        text = _human_text(obj)
                        if text is not None:
                            ts = _parse_ts(obj.get("timestamp"))
                            last = (ts, text) if ts is not None and cutoff <= ts <= now + 86400 else None
                        elif last is not None and _writes_rule(brain, obj):
                            out.append((last[0], path.stem, path.parent.name, last[1]))
                            last = None      # several rule writes after one message count once
                    except Exception:
                        continue
        except Exception:
            continue
    return out


def _rule_writes(brain, name):
    """(epoch, session) rows the post-write hook logged for rules/ writes by Codex and Antigravity."""
    try:
        with open(brain.local / name, encoding="utf-8") as f:
            for line in f:
                p = line.rstrip("\n").split("\t")
                if len(p) == 2 and p[0].isdigit():
                    yield int(p[0]), p[1]
    except OSError:
        return


def _adapter_turns(brain, cutoff, now):
    """Associate rule-write receipts with the preceding turn of the same session only."""
    from . import transcripts, check, hooks
    writes = {}
    for when, session in _rule_writes(brain, hooks.RULE_WRITES_FILE):
        if cutoff <= when <= now:
            writes.setdefault(session, []).append(when)
    turns = {}
    for agent, session, stamp, raw in transcripts.turns(cutoff):
        ts = stamp if isinstance(stamp, int) else _parse_ts(stamp)
        if ts is None or ts < cutoff or ts > now + 86400:
            continue
        text = _human_text({"type": "user", "message": {"content": raw}})
        if text and check.scan_blocking("notes/candidate.md", text):
            text = None
        turns.setdefault((agent, session), {})[int(ts), text] = ts
    for (agent, session), events in turns.items():
        key = ("codex_" if agent == "codex" else "agy_") + session
        end = float("inf")
        for (start, text), ts in sorted(events.items(), key=lambda e: e[1], reverse=True):
            if text:
                done = any(start <= t < end for t in writes.get(key, ()))
                yield ts, session[-8:], agent, text, done
            end = start


def recorded(brain, days: int = 30, projects_dir: Optional[Path] = None) -> List[Recorded]:
    """Human messages that a rules/ write followed (corrections already turned into rules), newest first,
    each with whether the detector matches it. Covers the whole window. Read-only; never raises."""
    try:
        now = time.time()
        cutoff = now - max(0, days) * 86400
        res = _phrase_res(brain)
        files = _session_files(_projects_dir(projects_dir))
        rows = _scan_rule_writes(brain, cutoff, now, files)
        if projects_dir is None:
            rows.extend((ts, session, agent, text) for ts, session, agent, text, done
                        in _adapter_turns(brain, cutoff, now) if done)
        rows.sort(key=lambda r: r[0], reverse=True)
        out = []
        for ts, stem, proj, text in rows:
            matched = _match(text, res) is not None
            out.append(Recorded(when=datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M"), session=stem[:8],
                                project=proj, matched=matched, text=core.safe_text(text, limit=TEXT_LIMIT, quote=False),
                                approval=not matched and _APPROVAL.search(_plain(text)) is not None))
        return out
    except Exception:
        return []


def find(brain, days: int = 30, projects_dir: Optional[Path] = None, limit: int = 40,
         since_mark: bool = True) -> List[Candidate]:
    """Human turns that look like corrections, newest first. Read-only; never raises."""
    found: List[Tuple[float, Candidate]] = []
    try:
        now = time.time()
        cutoff = now - max(0, days) * 86400
        floor = max(cutoff, _mark_value(brain)) if since_mark else cutoff
        res = _phrase_res(brain)
        root = _projects_dir(projects_dir)
        files = _session_files(root)
        handled = {(stem, ts) for ts, stem, _, _ in _scan_rule_writes(brain, cutoff, now, files)}
    except Exception:
        return []
    for path in files:
        try:
            if path.is_symlink() or not path.is_file() or path.stat().st_mtime < cutoff:
                continue
            with open(path, encoding="utf-8", errors="replace") as f:
                for line in f:
                    try:
                        if len(line) > MAX_LINE_CHARS:
                            continue
                        obj = json.loads(line)
                        text = _human_text(obj)
                        if text is None:
                            continue
                        ts = _parse_ts(obj.get("timestamp"))
                        if ts is None or ts < cutoff or ts > now + 86400 or (since_mark and ts <= floor):
                            continue
                        phrase = _match(text, res)
                        if phrase is None or (path.stem, ts) in handled:
                            continue    # already turned into a rule
                        when = datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M")
                        found.append((ts, Candidate(
                            when=when, session=path.stem[:8], project=path.parent.name, phrase=phrase,
                            text=core.safe_text(text, limit=TEXT_LIMIT, quote=False))))
                    except Exception:
                        continue
        except Exception:
            continue
    if projects_dir is None:
        for ts, session, agent, text, done in _adapter_turns(brain, cutoff, now):
            if done or (since_mark and ts <= floor):
                continue
            phrase = _match(text, res)
            if not phrase:
                continue
            found.append((ts, Candidate(datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M"),
                                        session, agent, phrase, core.safe_text(text, TEXT_LIMIT, quote=False))))
    found.sort(key=lambda x: x[0], reverse=True)
    return [c for _, c in found[:max(0, limit)]]


def _recorded_section(brain, days: int, projects_dir: Optional[Path]) -> List[str]:
    recs = recorded(brain, days=days, projects_dir=projects_dir)
    if not recs:
        return []
    # An approval is not a correction: the agent proposed that rule, and no signal should learn from it.
    approvals = sum(r.approval for r in recs)
    missed = [r for r in recs if not r.matched and not r.approval]
    lines = ["Recorded as rules in the last %d days: %d; the detector matches %d of them%s."
             % (days, len(recs), sum(r.matched for r in recs),
                ", %d are approvals of a proposed rule" % approvals if approvals else "")]
    if missed:
        lines.append('Not matched (if a short phrase in one would catch the next such correction, add it to '
                     '"correction_phrases" in .local/config.json):')
        for r in missed[:MAX_UNMATCHED]:
            lines.append('%s %s [%s]: %s' % (r.when, r.session, core.safe_text(r.project, 60, quote=False),
                                            json.dumps(r.text, ensure_ascii=False)))
    return lines


def report(brain, days: int = 30, projects_dir: Optional[Path] = None) -> str:
    try:
        cands = find(brain, days=days, projects_dir=projects_dir)
    except Exception:
        cands = []
    lines = ["No correction candidates in the last %d days." % days]
    if cands:
        lines = ["Correction candidates from the last %d days (%d). For each real correction that rules/ does not "
                 "already cover, propose a rule diff to the owner; never write a rule from this list without them. "
                 "When done: lack corrections --mark" % (days, len(cands))]
        for c in cands:
            lines.append('%s %s [%s]: %s (matched: %s)' % (c.when, c.session, core.safe_text(c.project, 60, quote=False),
                                                           json.dumps(c.text, ensure_ascii=False), c.phrase))
    lines.extend(_recorded_section(brain, days, projects_dir))
    return "\n".join(lines)


def mark(brain) -> str:
    """Remember "reviewed up to now"; later find() calls skip older turns."""
    try:
        brain.ensure_local()
        now = time.time()
        core.atomic_write(brain.local / MARK_FILE, "%d\n" % int(now))
        return "Marked corrections as reviewed up to %s." % datetime.fromtimestamp(now).strftime("%Y-%m-%d %H:%M")
    except Exception as e:
        return "Could not write the corrections mark (%s); nothing changed." % type(e).__name__
