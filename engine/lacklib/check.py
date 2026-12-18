"""lacklib.check: the brain lint.

One pass over the memory files, no subprocesses (never calls git). Messages tell
an agent what is wrong and the exact fix. When a rule is ambiguous this module
prefers not flagging.
"""
from __future__ import annotations

import datetime
import os
import re
import unicodedata
from dataclasses import dataclass
from typing import Dict, Iterable, Iterator, List, Optional, Set, Tuple

from . import core, index

CLEAN_MESSAGE = "lack check: clean."
STALE_DAYS = 60
OPEN_STALE_DAYS = 30
REPO_MAP_MAX_BYTES = 18432
IMPORT_RE = re.compile(r"^@(\S+)$")
MAX_LINES_SHOWN = 8

FENCE_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})")
INLINE_CODE_RE = re.compile(r"``.+?``|`[^`]*`")
MD_LINK_RE = re.compile(r"\[[^\]\n]*\]\(\s*(<[^>\n]*>|[^)\s]+)(?:\s+[\"'][^)]*)?\s*\)")
SCHEME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*:")
HOME_PATH_RE = re.compile(r"(?<![\w~])~/[^\s`\"'()\[\]|]*")
BULLET_RE = re.compile(r"^[-*+] ")


@dataclass
class Finding:
    rel: str          # file the finding is about ("" for repo-level)
    code: str         # short stable id, e.g. "name-mismatch"
    message: str
    blocking: bool = False   # True: must not be committed


# ---------------------------------------------------------------- text helpers

def prose_lines(text: str) -> Iterator[Tuple[int, str]]:
    """Yield (line number, line) outside fenced code blocks. Fence lines are skipped."""
    fence: Optional[Tuple[str, int]] = None
    for i, raw in enumerate(text.split("\n"), start=1):
        line = raw.rstrip("\r")
        m = FENCE_RE.match(line)
        if fence is None:
            if m:
                ch = m.group(1)[0]
                if ch == "`" and "`" in line[m.end():]:
                    yield i, line          # inline code span, not a fence
                    continue
                fence = (ch, len(m.group(1)))
                continue
            yield i, line
        elif m and m.group(1)[0] == fence[0] and len(m.group(1)) >= fence[1] \
                and set(line.strip()) == {fence[0]}:
            fence = None


def _strip_inline_code(line: str) -> str:
    return INLINE_CODE_RE.sub("", line)


def _parse_date(s: str) -> Optional[datetime.date]:
    if not isinstance(s, str) or not core.DATE_RE.match(s):
        return None
    try:
        return datetime.date(int(s[0:4]), int(s[5:7]), int(s[8:10]))
    except ValueError:
        return None


def _lines_text(nums: List[int]) -> str:
    shown = ", ".join(str(n) for n in nums[:MAX_LINES_SHOWN])
    return shown + (", ..." if len(nums) > MAX_LINES_SHOWN else "")


def _s(x, limit: int = 80) -> str:
    """Sanitize a brain-derived value (name, field value, link target, file name) for a finding."""
    return core.safe_text(x, limit, quote=False)


def _norm(brain: core.Brain, p: str) -> str:
    p = str(p).replace("\\", "/")
    if os.path.isabs(p):
        r = brain.rel(p)
        if r is not None:
            p = r
    while p.startswith("./"):
        p = p[2:]
    return p


# ---------------------------------------------------------------- blocking scan

# Blank-looking characters outside category Cf (Hangul and Khmer fillers, Mongolian vowel separator, Braille
# blank): they render as nothing but are not format characters. Escapes only.
BLANK_LOOKING = frozenset("\u115f\u1160\u17b4\u17b5\u180e\u2800\u3164\uffa0")


def _invisible(c: str) -> bool:
    """True for a character the scanner treats as hidden: the explicit ranges of core.HIDDEN_UNICODE_RE, every
    other Unicode format character (category Cf), and the blank-looking ones. U+FE0F stays allowed."""
    if c < "\x80":
        return False
    return (c in BLANK_LOOKING or unicodedata.category(c) == "Cf"
            or core.HIDDEN_UNICODE_RE.match(c) is not None)


def scan_blocking(rel: str, text: str) -> List[Finding]:
    """Secret-like lines, conflict markers, hidden unicode, NUL. Never echoes the secret."""
    out: List[Finding] = []
    try:
        if text.startswith("\ufeff"):
            text = text[1:]          # a BOM as the very first character is allowed
        if "\x00" in text:
            out.append(Finding(rel, "blocking", (
                "NUL character in the file (binary or UTF-16 content; it would hide text from every scanner). "
                "The brain is UTF-8 text only: re-save it as UTF-8."), True))
        text = text.replace("\r\n", "\n").replace("\r", "\n")     # \r\n, \n and a bare \r all end a line
        secret: List[int] = []
        hidden: List[int] = []
        control: List[int] = []
        markers: List[int] = []
        bare: List[int] = []
        fenced = {n for n in range(1, text.count("\n") + 2)}
        for n, _ in prose_lines(text):
            fenced.discard(n)
        for n, line in enumerate(text.split("\n"), start=1):
            if core.SECRET_RE.search(line):
                secret.append(n)
            if core.HIDDEN_UNICODE_RE.search(line) or (not line.isascii() and any(_invisible(c) for c in line)):
                hidden.append(n)
            if core.CONTROL_RE.search(line.replace("\x00", "")):
                control.append(n)
            if core.CONFLICT_RE.match(line):
                if line[0] == "=":
                    if n not in fenced:
                        bare.append(n)       # documented `=======` inside a code block is not a marker
                else:
                    markers.append(n)        # start/end markers count inside code blocks too
        # A bare `=======` is also a Markdown heading underline: only a conflict
        # when a `<<<<<<<` or `>>>>>>>` marker shows up in the same file.
        if markers:
            markers = sorted(markers + bare)
        if secret:
            out.append(Finding(rel, "blocking", (
                "Secret-like text on line(s) %s (not shown). Remove it and keep the secret in an env "
                "file or password manager; it must not be committed." % _lines_text(secret)), True))
        if markers:
            out.append(Finding(rel, "blocking", (
                "Git conflict marker on line(s) %s. Resolve the conflict, delete the marker lines, "
                "and keep one version of the text; it must not be committed." % _lines_text(markers)), True))
        if hidden:
            out.append(Finding(rel, "blocking", (
                "Hidden Unicode (zero-width, bidi control, any other format character, tag character, variation "
                "selector, blank-looking filler, line separator "
                "or a BOM that is not at the file start) on line(s) %s. Delete those invisible characters; "
                "it must not be committed." % _lines_text(hidden)), True))
        if control:
            out.append(Finding(rel, "blocking", (
                "Control character (escape sequence, U+0085 or another C0/C1 control) on line(s) %s. They hide or "
                "fake text in terminals and diffs. Delete them; it must not be committed." % _lines_text(control)), True))
    except Exception as e:  # never raise out of a hook helper
        out.append(Finding(rel, "blocking", "Blocking scan failed (%s). Re-run `lack check`." % e, True))
    return out


# ---------------------------------------------------------------- per-note checks

class _Ctx:
    def __init__(self, notes: List[core.Note]):
        self.notes = notes
        self.names: Set[str] = set()                # names and stems of every note and skill
        self.by_name: Dict[str, List[core.Note]] = {}   # non-skill notes by frontmatter name
        self.decisions: Dict[str, core.Note] = {}
        self.area_names: Set[str] = set()           # note names under notes/
        self.english_only = True                    # .local/config.json "english_only" (default on)
        self.allowed_words: tuple = ()              # .local/config.json "allowed_words" (names)
        for n in notes:
            self.names.add(n.name)
            self.names.add(n.stem)
            if n.kind != "skills" and isinstance(n.fm.get("name"), str) and n.fm.get("name"):
                self.by_name.setdefault(n.fm["name"], []).append(n)
            if n.kind == "decisions":
                self.decisions[n.name] = n
            if n.kind == "notes":
                self.area_names.add(n.name)
                self.area_names.add(n.stem)


def _check_frontmatter(n: core.Note, ctx: _Ctx) -> List[Finding]:
    f: List[Finding] = []
    rel, fm = n.rel, n.fm
    no_fm = any(e in ("missing frontmatter", "frontmatter is not closed") for e in n.errors)
    for e in n.errors:
        if e == "missing frontmatter":
            f.append(Finding(rel, "frontmatter", (
                "File has no frontmatter. Start it with a `---` block holding `name: %s`, `description:` "
                "and `metadata:` with `  type:` (see README.md)." % _s(n.stem))))
        elif e == "frontmatter is not closed":
            f.append(Finding(rel, "frontmatter",
                             "Frontmatter is not closed. Add a closing `---` line after the last field."))
        else:
            f.append(Finding(rel, "frontmatter", "%s%s. Fix the line so it reads `key: value`." % (e[:1].upper(), _s(e[1:], 120))))
    if no_fm:
        return f

    name = fm.get("name")
    if not isinstance(name, str) or not name:
        f.append(Finding(rel, "frontmatter", "Missing `name`. Add `name: %s` to the frontmatter." % _s(n.stem)))
    else:
        if name != n.stem:
            what = "directory name" if n.kind == "skills" else "file name"
            f.append(Finding(rel, "name-mismatch", (
                "`name: %s` differs from the %s `%s`. Set `name: %s` (or rename the %s)."
                % (_s(name), what, _s(n.stem), _s(n.stem), "directory" if n.kind == "skills" else "file"))))
        rx = core.DECISION_NAME_RE if n.kind == "decisions" else core.NAME_RE
        if not rx.match(name):
            want = ("YYYY-MM-DD-slug in lowercase kebab-case ASCII" if n.kind == "decisions"
                    else "lowercase kebab-case ASCII (a-z, 0-9, single hyphens)")
            f.append(Finding(rel, "name-format", "`name: %s` must be %s. Rename it." % (_s(name), want)))
        if n.kind != "skills":
            others = [o.rel for o in ctx.by_name.get(name, []) if o.rel != rel]
            if others:
                f.append(Finding(rel, "name-duplicate", (
                    "`name: %s` is also used by %s. Names must be unique across the brain: rename one "
                    "file and update its `[[links]]`." % (_s(name), ", ".join(_s(o) for o in others)))))

    if "description" not in fm:
        f.append(Finding(rel, "frontmatter", "Missing `description`. Add one line (<= %d chars) saying when to recall this file."
                         % core.MAX_DESCRIPTION))
    else:
        desc = n.description
        if not desc.strip():
            f.append(Finding(rel, "description", "`description` is empty. Write one line (<= %d chars) saying when to recall this file."
                             % core.MAX_DESCRIPTION))
        elif len(desc) > core.MAX_DESCRIPTION:
            f.append(Finding(rel, "description", "`description` is %d chars (max %d). Shorten it to one line; details belong in the body."
                             % (len(desc), core.MAX_DESCRIPTION)))

    if n.kind != "skills":
        if not n.type:
            f.append(Finding(rel, "frontmatter", "Missing `metadata.type`. Add `metadata:` with an indented `type: <%s>`."
                             % "|".join(sorted(core.CONTENT_DIRS.get(n.kind, {"project"})))))
        elif n.kind in core.CONTENT_DIRS and n.type not in core.CONTENT_DIRS[n.kind]:
            f.append(Finding(rel, "type", "`metadata.type: %s` is not allowed under %s/. Use one of: %s."
                             % (_s(n.type), _s(n.kind), ", ".join(sorted(core.CONTENT_DIRS[n.kind])))))

    if "review_at" in fm and _parse_date(fm.get("review_at")) is None:
        f.append(Finding(rel, "review-at", "`review_at` must be a valid date `YYYY-MM-DD`. Fix it or remove the field."))
    return f


def _check_verified(n: core.Note, brain: core.Brain, fast: bool, today: datetime.date) -> List[Finding]:
    if n.kind not in ("notes", "machines") or any(
            e in ("missing frontmatter", "frontmatter is not closed") for e in n.errors):
        return []
    v = n.fm.get("verified")
    if v is None:
        return [Finding(n.rel, "verified", (
            "Missing `verified: YYYY-MM-DD`. Check the claims against reality, then add today's date to the frontmatter."))]
    d = _parse_date(v)
    if d is None:
        return [Finding(n.rel, "verified", "`verified` must be a valid date `YYYY-MM-DD`. Fix it.")]
    # Claims of another machine's notes can only be re-checked there, so stale is judged for this host only.
    limits = brain.config().get("stale_days", {})
    days = limits.get(n.stem, limits.get(n.kind, STALE_DAYS)) if isinstance(limits, dict) else STALE_DAYS
    try:
        days = int(str(n.fm.get("review_days", days)))
        if not 1 <= days <= 3650:
            raise ValueError
    except ValueError:
        return [Finding(n.rel, "review-days", "Set review_days or stale_days to 1 through 3650.")]
    if not fast and core.visible_on_this_machine(brain, n.rel) and (today - d).days > days:
        return [Finding(n.rel, "stale", (
            "`verified: %s` is %d days old (limit %d). Re-check the claims against reality, fix what changed, "
            "then set `verified: %s`." % (_s(v), (today - d).days, days, today.isoformat())))]
    return []


def _check_decision(n: core.Note, ctx: _Ctx) -> List[Finding]:
    if any(e in ("missing frontmatter", "frontmatter is not closed") for e in n.errors):
        return []
    f: List[Finding] = []
    rel = n.rel
    status = n.get("status")
    if status not in core.DECISION_STATUSES:
        f.append(Finding(rel, "decision-status", "Missing or invalid `status: %s`. Use one of: %s."
                         % (_s(status) or "(none)", ", ".join(sorted(core.DECISION_STATUSES)))))
    area = n.get("area")
    if not area or (area not in core.FIXED_AREAS and area not in ctx.area_names):
        f.append(Finding(rel, "decision-area", (
            "Missing or unknown `area: %s`. Use the name of a note under notes/ or one of: %s."
            % (_s(area) or "(none)", ", ".join(sorted(core.FIXED_AREAS))))))
    if status == "rejected" and not n.description.lstrip().lower().startswith("rejected"):
        # The engine prints these as "REJECTED <name> - <description>": a description that states the kept
        # choice ("The forum is custom-built") would read as if that choice had been rejected.
        f.append(Finding(n.rel, "decision-wording", "A rejected decision's `description` must start with `Rejected` "
                         "and name the idea that must not come back (for example `Rejected: Discourse for the forum`)."))
    if n.get("source") not in core.DECISION_SOURCES:
        f.append(Finding(rel, "decision-source", "Missing or invalid `source: %s`. Use one of: %s."
                         % (_s(n.get("source")) or "(none)", ", ".join(sorted(core.DECISION_SOURCES)))))
    for sup in filter(None, map(str.strip, n.get("supersedes").split(","))):
        other = ctx.decisions.get(sup)
        if other is None:
            f.append(Finding(rel, "decision-chain", "`supersedes: %s` names no decision. Fix the name or remove the field." % _s(sup)))
        elif other.get("status") != "superseded" or other.get("superseded_by") != n.name:
            f.append(Finding(rel, "decision-chain", (
                "`supersedes: %s` but %s does not say so. In it set `status: superseded` and `superseded_by: %s`."
                % (_s(sup), _s(other.rel), _s(n.name)))))
    if status != "superseded" and n.get("superseded_by"):
        f.append(Finding(rel, "decision-chain", "Only superseded decisions may have a successor."))
    if status == "superseded":
        by = n.get("superseded_by")
        if not by:
            f.append(Finding(rel, "decision-chain", "`status: superseded` needs `superseded_by: <decision name>`. Add it."))
        elif by not in ctx.decisions:
            f.append(Finding(rel, "decision-chain", "`superseded_by: %s` names no decision. Fix the name." % _s(by)))
        else:
            seen = {n.name}
            while by in ctx.decisions:
                if by in seen:
                    f.append(Finding(rel, "decision-chain", "Cycle in superseded_by links."))
                    break
                seen.add(by)
                by = ctx.decisions[by].get("superseded_by")
    return f


def _check_language_links(n: core.Note, brain: core.Brain, ctx: _Ctx) -> List[Finding]:
    f: List[Finding] = []
    first_tr = None
    english_only = ctx.english_only
    wiki: Dict[str, int] = {}
    md: Dict[str, int] = {}
    base = brain.abs(n.rel).parent
    for ln, line in prose_lines(n.text):
        if first_tr is None and english_only and core.non_english_outside_quotes(line, ctx.allowed_words):
            first_tr = ln
        bare = _strip_inline_code(line)
        for m in core.WIKILINK_RE.finditer(bare):
            target = m.group(1).strip()
            key = target.rsplit("/", 1)[-1]
            if key.endswith(".md"):
                key = key[:-3]
            if key and key not in ctx.names:
                wiki.setdefault(target, ln)
        for m in MD_LINK_RE.finditer(bare):
            raw = m.group(1).strip()
            if raw.startswith("<") and raw.endswith(">"):
                raw = raw[1:-1].strip()
            if (not raw or "://" in raw or "\\" in raw or raw.startswith("//") or raw[0] in "#/~"
                    or raw.lower().startswith("mailto:") or SCHEME_RE.match(raw)):
                continue
            path = raw.split("#", 1)[0]
            if not path:
                continue
            try:
                ok = _link_exists(brain, base, path) or _link_exists(brain, base, _unquote(path))
            except (OSError, ValueError):
                ok = True
            if not ok:
                md.setdefault(raw, ln)
    if first_tr is not None:
        f.append(Finding(n.rel, "language", (
            "Non-English letters outside quotes on line %d (first occurrence). The brain is English-only: "
            "translate it, or put a verbatim quote in double quotes or an identifier in backticks "
            "(or set \"english_only\": false in .local/config.json)." % first_tr)))
    for target, ln in sorted(wiki.items()):
        f.append(Finding(n.rel, "link", (
            "`[[%s]]` on line %d matches no note or skill name. Use an existing `name` or remove the link." % (_s(target), ln))))
    for raw, ln in sorted(md.items()):
        f.append(Finding(n.rel, "link", (
            "Link `%s` on line %d points to a file that does not exist. Fix the relative path or remove the link."
            % (_s(raw, 120), ln))))
    return f


def _link_exists(brain: core.Brain, base, path: str) -> bool:
    """Does a relative link target exist? The filesystem is only probed for a path that, once normalized,
    is inside the brain root; a target that climbs out of it counts as broken without being touched."""
    if "\\" in path or path.startswith("//") or "\x00" in path:
        return False
    full = os.path.normpath(os.path.join(str(base), path))
    root = os.path.normpath(str(brain.root))
    nt = os.name == "nt"
    a, b = (full.lower(), root.lower()) if nt else (full, root)
    if not (a == b or a.startswith(b.rstrip(os.sep) + os.sep)):
        return False
    return os.path.exists(full)


def _unquote(p: str) -> str:
    from urllib.parse import unquote
    return unquote(p)


def _check_size(n: core.Note) -> List[Finding]:
    size = len(n.text.encode("utf-8"))
    limit = core.BUDGET_SKILL if n.kind == "skills" else core.BUDGET_NOTE
    if size > limit:
        return [Finding(n.rel, "size", (
            "%d bytes, budget %d. Split it into smaller notes or cut what is no longer true." % (size, limit)))]
    return []


def _check_dead_paths(n: core.Note, ignore: List[str]) -> List[Finding]:
    missing: List[str] = []
    for m in HOME_PATH_RE.finditer(n.text):
        raw = m.group(0)
        if any(c in raw for c in "<*…{}$") or raw.endswith("-"):
            continue
        # A path the note itself says is not on this machine: "(gone)" for something removed, or
        # "(elsewhere)" for a path on users' or another machine. The marker must sit on the same line.
        ls, le = n.text.rfind("\n", 0, m.start()) + 1, n.text.find("\n", m.end())
        line = n.text[ls: le if le != -1 else len(n.text)]
        if "(gone" in line or "(elsewhere" in line:
            continue
        p = raw.split("#", 1)[0].rstrip(".,:;!?>")
        p = re.sub(r":\d+$", "", p)
        if p in ("~/", "~") or p.endswith("-") or "..." in p:
            continue
        pn = p.rstrip("/")
        if any(pn == ig or pn.startswith(ig + "/") for ig in ignore):
            continue
        if not os.path.exists(os.path.expanduser(p)) and p not in missing:
            missing.append(p)
    if not missing:
        return []
    return [Finding(n.rel, "dead-path", (
        "Mentions path(s) that do not exist on this machine: %s. Correct the path, remove the mention, or add it "
        "to `path_ignore` in .local/config.json; or, when the note means it, mark the line `(gone)` or `(elsewhere)`." % ", ".join("`%s`" % _s(p, 120) for p in missing[:MAX_LINES_SHOWN])))]


# ---------------------------------------------------------------- repo-level checks

def _check_layout(brain: core.Brain) -> List[Finding]:
    f: List[Finding] = []
    try:
        entries = sorted(os.listdir(str(brain.root)))
    except OSError:
        return f
    for name in entries:
        if name in core.ROOT_FILES or name in core.ROOT_DIRS:
            continue
        if re.match(r"^\..*\.tmp\.\d+$", name):
            continue                       # atomic_write temp file of a concurrent session
        if name.endswith(".md") and (brain.root / name).is_file():
            f.append(Finding(name, "layout", (
                "Markdown file in the brain root: the harness default location is wrong for it. Move it to "
                "`notes/`, `decisions/` or `me/` (`mv %s notes/%s`) and give it frontmatter." % (_s(name), _s(name)))))
        else:
            f.append(Finding(name, "layout", (
                "Unknown entry `%s` in the brain root. Allowed: %s. Move it under one of those or delete it."
                % (_s(name), ", ".join(sorted(core.ROOT_FILES | core.ROOT_DIRS))))))
    return f


def _check_open(brain: core.Brain, fast: bool, today: datetime.date) -> List[Finding]:
    try:
        text = brain.abs(core.OPEN_FILE).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return []
    f: List[Finding] = []
    for ln, raw in enumerate(text.split("\n"), start=1):
        line = raw.rstrip("\r")
        if not BULLET_RE.match(line):      # only unindented bullets; prose, headings, sub-bullets are left alone
            continue
        if not index.OPEN_ITEM_RE.match(line):
            f.append(Finding(core.OPEN_FILE, "open-item", (
                "Line %d is a bullet without a date. Every item must start with `- YYYY-MM-DD ` (use today's date)." % ln)))
            continue
        _date, host, text_ = index.open_item_parts(line) or ("", None, "")
        d = _parse_date(line[2:12])
        if host is not None and not brain.abs("machines/" + host).is_dir():
            f.append(Finding(core.OPEN_FILE, "open-item", (
                "Line %d has the tag @%s, but there is no machines/%s/ directory. Use a machine's directory name "
                "under machines/, or drop the tag when the item concerns no single machine." % (ln, host, host))))
        head = index.open_headline(text_)
        if len(head) > index.OPEN_HEADLINE_MAX:
            f.append(Finding(core.OPEN_FILE, "open-headline", (
                "Line %d: the first sentence is %d characters (max %d). Start the item with one short sentence "
                "that says what is waiting; put details after it." % (ln, len(head), index.OPEN_HEADLINE_MAX))))
        if d is None:
            f.append(Finding(core.OPEN_FILE, "open-item", "Line %d has an invalid date. Use `- YYYY-MM-DD `." % ln))
        elif host is not None and host != brain.host:
            continue       # another machine's item: that machine chases it
        elif not fast and (today - d).days > OPEN_STALE_DAYS:
            f.append(Finding(core.OPEN_FILE, "open-stale", (
                "Line %d (%s) is %d days old (limit %d). Ask the human, then resolve it or delete the line."
                % (ln, line[2:12], (today - d).days, OPEN_STALE_DAYS))))
    return f


def repo_map_size(repo: str) -> Optional[int]:
    """Bytes of a repo's map: CLAUDE.md, else AGENTS.md, plus every file it imports with a line that is only
    `@<relative path>` (one level deep, relative to the repo root; a missing import counts 0).
    None when the repo has no map or it cannot be read."""
    for name in ("CLAUDE.md", "AGENTS.md"):
        main = os.path.join(repo, name)
        if os.path.isfile(main):
            break
    else:
        return None
    try:
        with open(main, "rb") as fh:
            raw = fh.read()
        total = len(raw)
        seen = {os.path.realpath(main)}
        for line in raw.decode("utf-8", errors="replace").split("\n"):
            m = IMPORT_RE.match(line.rstrip("\r"))
            if not m or os.path.isabs(m.group(1)):
                continue
            rel = os.path.normpath(m.group(1))
            target = os.path.join(repo, rel)
            real = os.path.realpath(target)
            if rel.split(os.sep)[0] == ".." or real in seen or not os.path.isfile(target):
                continue
            seen.add(real)
            total += os.path.getsize(target)
        return total
    except OSError:
        return None


def _check_config_repos(cfg: dict) -> List[Finding]:
    f: List[Finding] = []
    repos = cfg.get("repos")
    if isinstance(repos, list):
        for entry in repos:
            if not isinstance(entry, str) or not entry.strip():
                continue
            written = entry.partition("|")[0].strip()
            if written and not os.path.exists(os.path.expanduser(written)):
                f.append(Finding(".local/config.json", "missing-repo", (
                    "Configured repo path `%s` does not exist on this machine. Remove it from `repos` "
                    "or fix the path." % _s(written, 120))))
    recall_repos = cfg.get("recall_repos")
    if isinstance(recall_repos, dict):
        for key in sorted(recall_repos):
            if not isinstance(key, str) or not key.strip():
                continue
            is_path = (key.startswith(("~/", "~\\", "/", "\\", "./", "../"))
                       or "/" in key or "\\" in key
                       or (len(key) >= 3 and key[1] == ":" and key[2] in "/\\"))
            if is_path and not os.path.exists(os.path.expanduser(key)):
                f.append(Finding(".local/config.json", "missing-repo", (
                    "Configured `recall_repos` path `%s` does not exist on this machine. Remove it "
                    "or fix the path." % _s(key, 120))))
    return f


def _check_repo_maps(cfg: dict) -> List[Finding]:
    repos = cfg.get("repos")
    if not isinstance(repos, list):
        return []
    limit = cfg.get("repo_map_max_bytes")
    if not isinstance(limit, int) or isinstance(limit, bool) or limit <= 0:
        limit = REPO_MAP_MAX_BYTES
    f: List[Finding] = []
    for entry in repos:
        if not isinstance(entry, str) or not entry.strip():
            continue
        written = entry.partition("|")[0].strip()
        size = repo_map_size(os.path.expanduser(written))
        if size is not None and size > limit:
            f.append(Finding(written, "repo-map-size", (
                "The repo map is %d bytes (max %d). Remove stale lines or move detail into the code it describes."
                % (size, limit))))
    return f


# ---------------------------------------------------------------- entry points

def check(brain: core.Brain, fast: bool = False, only: Optional[Iterable[str]] = None) -> List[Finding]:
    """Lint the brain. Never raises. `only` limits per-file checks to those brain-relative paths."""
    try:
        return _check(brain, fast, only)
    except Exception as e:
        return [Finding("", "internal", "lack check crashed (%s: %s). Re-run it; if it persists, fix the engine." % (type(e).__name__, e))]


def _check(brain: core.Brain, fast: bool, only: Optional[Iterable[str]]) -> List[Finding]:
    only_set: Optional[Set[str]] = None if only is None else {_norm(brain, p) for p in only}

    def want(rel: str) -> bool:
        return only_set is None or rel in only_set

    def want_tree(prefix: str) -> bool:
        return only_set is None or any(p == prefix or p.startswith(prefix + "/") for p in only_set)

    today = _parse_date(core.today()) or datetime.date.today()
    out: List[Finding] = []

    notes: List[core.Note] = []
    for rel in core.iter_note_paths(brain):
        n = core.load_note(brain, rel)
        if n is None:
            if want(rel):
                out.append(Finding(rel, "frontmatter", "File is unreadable or not valid UTF-8. Re-save it as UTF-8 text."))
            continue
        notes.append(n)
    ctx = _Ctx(notes)
    _cfg = brain.config()
    ctx.english_only = _cfg.get("english_only", True) is not False
    _aw = _cfg.get("allowed_words", [])
    ctx.allowed_words = tuple(w for w in _aw if isinstance(w, str) and w.strip()) if isinstance(_aw, list) else ()

    out.extend(fd for fd in _check_layout(brain) if only_set is None or want_tree(fd.rel))

    cfg = brain.config() if not fast else {}
    ignore = [str(p).rstrip("/") for p in cfg.get("path_ignore", []) if isinstance(p, str)] \
        if isinstance(cfg.get("path_ignore", []), list) else []
    do_paths = (not fast) and cfg.get("check_paths") is True

    for n in notes:
        if not want(n.rel):
            continue
        try:
            out.extend(_check_frontmatter(n, ctx))
            out.extend(_check_language_links(n, brain, ctx))
            out.extend(_check_size(n))
            out.extend(_check_verified(n, brain, fast, today))
            if n.kind == "decisions":
                out.extend(_check_decision(n, ctx))
            out.extend(scan_blocking(n.rel, n.text))
            if do_paths and (n.kind in ("notes", "skills")
                             or (n.kind == "machines" and core.visible_on_this_machine(brain, n.rel))):
                out.extend(_check_dead_paths(n, ignore))
        except Exception as e:
            out.append(Finding(n.rel, "internal", "Check crashed on this file (%s: %s)." % (type(e).__name__, e)))

    if want_tree("rules"):
        total = sum(len(n.text.encode("utf-8")) for n in notes if n.kind == "rules")
        if total > core.BUDGET_RULES_TOTAL:
            out.append(Finding("", "size", (
                "rules/ totals %d bytes (budget %d) and is loaded every session. Shorten rules or move "
                "detail into notes/ or a skill." % (total, core.BUDGET_RULES_TOTAL))))

    for rel in (core.OPEN_FILE, "README.md"):
        if not want(rel):
            continue
        try:
            text = brain.abs(rel).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        out.extend(scan_blocking(rel, text))
    if want(core.OPEN_FILE):
        out.extend(_check_open(brain, fast, today))
    if not fast and only_set is None:
        out.extend(_check_config_repos(cfg))
        out.extend(_check_repo_maps(cfg))
        from . import recall
        for rel, other in recall.retired_mentions(notes, cfg.get("obsolete_claims")):
            out.append(Finding(rel, "retired-topic", "Current text mentions a topic retired by %s. Review both." % _s(other)))
        for rel, other in sorted(set(recall.conflicts(notes))):
            out.append(Finding(rel, "contradiction", "Opposite statements in this file and %s. Review both." % _s(other)))

    if want(core.INDEX_FILE):
        rendered = index.render_from_notes(brain, notes)
        size, lines = len(rendered.encode("utf-8")), rendered.count("\n")
        if size > core.BUDGET_INDEX or lines > core.BUDGET_INDEX_LINES:
            out.append(Finding(core.INDEX_FILE, "size", (
                "Index would be %d bytes / %d lines (budget %d / %d). Shorten `description` fields or merge notes."
                % (size, lines, core.BUDGET_INDEX, core.BUDGET_INDEX_LINES))))
        try:
            current = brain.abs(core.INDEX_FILE).read_bytes().decode("utf-8").replace("\r\n", "\n")
        except (OSError, UnicodeDecodeError):
            current = None
        if current is not None and current != rendered:
            out.append(Finding(core.INDEX_FILE, "index-drift", (
                "MEMORY.md differs from what the notes' frontmatter generates. Run `lack index` to regenerate it; "
                "never edit it by hand.")))

    out.sort(key=lambda fd: (fd.rel, fd.code, fd.message))
    return out


def format_findings(findings: List[Finding]) -> str:
    if not findings:
        return CLEAN_MESSAGE
    # Last line of defence: whatever a finding quotes from a brain file, no control or invisible character
    # and no line break of its own reaches the agent from here.
    return "\n".join("%s: %s [%s]" % (_s(fd.rel, 200) or "(repo)", core.safe_text(fd.message, 1500, quote=False),
                                     _s(fd.code, 40)) for fd in findings)
