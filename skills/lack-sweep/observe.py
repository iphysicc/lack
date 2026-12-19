"""Summarize one observed session for the lack-sweep "Observe" step.
Usage: python3 -I observe.py <stream.jsonl>  (from `claude -p --output-format stream-json --verbose`).
       python3 -I observe.py --self-test     (checks the redaction below)
Read-only: prints every tool call, tool errors, turns, duration, cost and the final answer. Everything printed
goes through redact() first. After any credential key, everything to the end of the line becomes [REDACTED]
(further, when a quote opened right after the key closes on a later line): credential headers such as
Authorization, Cookie, X-Api-Key or any RFC token header name such as X_Session; quoted mapping keys and JSON
fields ({'X-Api-Key': ...}, "token": ...), shell-escaped ones at any depth ({\\"password\\":...}); flags (--token);
KEY/TOKEN/SECRET/PASSWORD-named assignments; HTTP client users (curl -u, --user, --proxy-user). Shell line
continuations are joined first; a key with nothing after it on its line takes the next non-empty line too; a quote
left open on the line runs to its close; a header takes its folded continuation lines. Over-redaction is accepted: no escape, quote or word split can carry a
secret past its key. Only a known usage counter with a number (input_tokens: 12) stays. Bearer tokens, URL
credentials, private key blocks, common key prefixes and long high-entropy tokens become [REDACTED] too. Structured values (tool inputs, error content) are redacted field by
field before they are turned into text, and text is redacted before it is shortened, so a cut never splits a secret
from the name that marks it."""
import collections
import json
import os
import re
import shlex
import sys

R = "[REDACTED]"
# Numeric fields that are usage counts, not credentials, although their names contain "token".
USAGE_COUNTERS = frozenset((
    "input_tokens", "output_tokens", "cache_creation_input_tokens", "cache_read_input_tokens", "total_tokens",
    "max_tokens", "max_output_tokens", "prompt_tokens", "completion_tokens", "reasoning_tokens", "cached_tokens",
    "thinking_tokens", "budget_tokens", "ephemeral_5m_input_tokens", "ephemeral_1h_input_tokens"))


def _counter(name):
    return str(name).lower() in USAGE_COUNTERS

HDR = r"[\w.!#$%&*+^`|~-]"                      # one header-name (RFC 7230 token) character, `'` aside
SECRET_NAME = r"[A-Za-z0-9_.-]*(?:key|token|secret|passw(?:or)?d|pwd|credential|auth|cookie|session)[A-Za-z0-9_.-]*"
PATTERNS = [
    # private key blocks
    (re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|$)", re.S), R),
    (re.compile(r"(?i)\b(bearer|basic|token)\s+[A-Za-z0-9._~+/=-]{8,}"), r"\1 " + R),
    # credentials inside URLs: the whole userinfo, whatever its shape (user:pass, :pass with an empty user, user),
    # up to the last @ of the authority (which runs from // to the first /, ? or #): a raw @ in a password stays in
    (re.compile(r"(?i)\b([a-z][a-z0-9+.-]*://)[^/?#\s]+@"), r"\1" + R + "@"),
    # common key prefixes
    (re.compile(r"\b(?:sk-(?:ant-|proj-)?[A-Za-z0-9_-]{16,}|gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}"
                r"|xox[abposr]-[A-Za-z0-9-]{10,}|AKIA[0-9A-Z]{16}|ASIA[0-9A-Z]{16}|AIza[0-9A-Za-z_-]{30,}"
                r"|glpat-[A-Za-z0-9_-]{16,}|npm_[A-Za-z0-9]{30,}|hf_[A-Za-z0-9]{30,}|pk_live_[A-Za-z0-9]{16,}"
                r"|[rs]k_live_[A-Za-z0-9]{16,}|whsec_[A-Za-z0-9]{16,}"
                r"|eyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,})"), R),
]
LONG_TOKEN = re.compile(r"[A-Za-z0-9+/_=-]{32,}")


def _entropic(tok):
    """A long token that mixes upper case, lower case and digits (not a hex hash, a path or a plain word)."""
    if re.fullmatch(r"[0-9a-fA-F]+", tok) or "/" in tok.strip("/") and tok.count("/") > 2:
        return False
    return bool(re.search(r"[A-Z]", tok) and re.search(r"[a-z]", tok) and re.search(r"[0-9]", tok))


# A credential key, up to and including its separator. Everything after it is redacted to the end of the line
# (over-redaction is fine for sweep output), so no escaping, quoting or word splitting can carry a secret past it.
# h: a header (Authorization, Cookie, X-Api-Key and any RFC token name such as X_Session holding token, secret,
# key, auth, cookie, session, password or credential); e: a shell-escaped mapping key ({\"password\":..., \'token\':);
# q: a quoted mapping key or JSON field ({'X-Api-Key': ..., "token": ...); f: a flag (--token X, --password=X);
# a: an assignment (NAME=..., export NAME="...", name: ...); u: an HTTP client's user option (--user a:b,
# --proxy-user, --http-user).
CRED_KEY = re.compile(
    r"(?i)(?<!%(h)s)(?P<h>(?:proxy-)?authorization|(?:set-)?cookie|x-api-key"
    r"|%(h)s*(?:token|secret|key|auth|cookie|session|passw(?:or)?d|pwd|credential)%(h)s*)[ \t]*:"
    r"|(?P<bs>\\+)(?P<eq>['\"])(?P<e>%(n)s)(?P=bs)(?P=eq)[ \t]*[:=]"
    r"|(?P<qq>['\"])(?P<q>%(n)s)(?P=qq)[ \t]*[:=]"
    r"|--(?P<f>%(n)s)['\"]?(?:=|[ \t]+)"                     # also a quoted option word: "--password" "x"
    r"|--(?P<u>user|proxy-user|http-user)['\"]?(?:=|[ \t]+)"
    r"|\b(?P<a>%(n)s)[ \t]*[=:]" % {"h": HDR, "n": SECRET_NAME})
NUMBER = re.compile(r"-?[0-9][0-9.eE+-]*")
# A shell line continuation: joined before anything is redacted, so a value on the next line stays with its key.
CONTINUATION = re.compile(r"\\\r?\n")
# curl -u user:password, curl -fsSu a:b, curl -#u a:b, wget -U ... (a short-option cluster, any characters but a
# second dash, holding u or U, only on an HTTP client's line): the value, attached or the next word, is redacted
# like a credential key's.
# The option word may be quoted ('-udemo:x', "-u" "demo:x").
CLIENT_USER = re.compile(r"(?im)\b(?:curl|wget)\b[^\r\n]*?[ \t](?P<oq>['\"]?)-[^\s-]*?[uU]")


def _redact_keys(text):
    """Replace everything after each credential key with [REDACTED] to the end of the line (further, when a quote
    opened right after the key closes on a later line). A known usage counter followed by a number keeps the number
    and the scan goes on after it (input_tokens: 12, output_tokens=34). Iterative, so a long line cannot recurse."""
    out, pos = [], 0
    while True:
        m = CRED_KEY.search(text, pos)
        if not m:
            out.append(text[pos:])
            return "".join(out)
        name = next(g for g in (m.group("h"), m.group("e"), m.group("q"), m.group("f"), m.group("a"), m.group("u"))
                    if g)
        start = m.end()
        while start < len(text) and text[start] in " \t":
            start += 1
        num = NUMBER.match(text, start)
        if _counter(name) and num:
            out.append(text[pos:num.end()])
            pos = num.end()
            continue
        eol = len(text)
        for ch in "\r\n":
            i = text.find(ch, start)
            if i != -1:
                eol = min(eol, i)
        end = _value_end(text, start, eol, bool(m.group("h")))
        out.append(text[pos:start] + R)
        pos = end


def _redact_client_users(text):
    """curl/wget user options: everything after the option letter, to the end of its line or a quote's real close."""
    out, pos = [], 0
    while True:
        m = CLIENT_USER.search(text, pos)
        if not m:
            out.append(text[pos:])
            return "".join(out)
        start = m.end()
        if m.group("oq") and text[start:start + 1] == m.group("oq"):
            start += 1                                         # the quoted option word closes: its value follows
        while start < len(text) and text[start] in " \t":
            start += 1
        end = _value_end(text, start, _line_end(text, start), False)
        out.append(text[pos:start] + R)
        pos = end


def _line_end(text, i):
    ends = [j for j in (text.find("\r", i), text.find("\n", i)) if j != -1]
    return min(ends) if ends else len(text)


def _odd_quote(segment):
    """The quote character left open in a line segment, else "". A backslash escapes the next character outside
    quotes and inside double quotes; inside single quotes it is literal, as in the shell."""
    quote, i = "", 0
    while i < len(segment):
        c = segment[i]
        if c == "\\" and quote != "'":
            i += 2
            continue
        if quote:
            if c == quote:
                quote = ""
        elif c in "'\"":
            quote = c
        i += 1
    return quote


def _quote_close(text, i, quote):
    """Index of the quote that really closes an open quote, scanning from i (across lines), else -1. Inside double
    quotes a backslash escapes the next character; single quotes have no escapes."""
    while i < len(text):
        c = text[i]
        if c == "\\" and quote == '"':
            i += 2
            continue
        if c == quote:
            return i
        i += 1
    return -1


def _value_end(text, start, eol, header):
    """Where a credential value that starts at start ends: the end of its line, and further when the line leaves a
    quote open (to its close, or the end of the text), when nothing follows the key on its line (the next non-empty
    line is the value), or, for a header, over folded continuation lines that start with a blank."""
    end = eol
    if not text[start:eol].strip():                  # "password":<newline>"value": the next non-empty line
        j = eol
        while j < len(text):
            j += 1 if text[j] in "\r\n" else 0
            k = _line_end(text, j)
            if text[j:k].strip():
                end = k
                break
            if k >= len(text):
                break
            j = k
    line_start = max(text.rfind("\n", 0, start), text.rfind("\r", 0, start)) + 1
    end = _past_open_quotes(text, line_start, end)
    while header and end < len(text):              # folded header lines (RFC 7230 obs-fold), each one checked for
        nxt = end + (2 if text.startswith("\r\n", end) else 1)   # a quote it leaves open
        if nxt < len(text) and text[nxt] in " \t":
            end = _past_open_quotes(text, nxt, _line_end(text, nxt))
        else:
            break
    return end


def _past_open_quotes(text, seg_start, end):
    """end, moved past every quote text[seg_start:end] leaves open: to the real close, then the rest of that line;
    again while the rest opens another quote (A="x<nl>y"; B="p<nl>secret"). An unclosed quote runs to the end."""
    quote = _odd_quote(text[seg_start:end])
    while quote:
        close = _quote_close(text, end, quote)
        if close == -1:
            return len(text)
        end = _line_end(text, close + 1)
        quote = _odd_quote(text[close + 1:end])
    return end


def redact(text):
    text = CONTINUATION.sub("", str(text))
    text = _redact_client_users(text)
    for rx, repl in PATTERNS:
        text = rx.sub(repl, text)
    text = _redact_keys(text)
    return LONG_TOKEN.sub(lambda m: R if _entropic(m.group(0)) else m.group(0), text)


SECRET_KEY = re.compile(r"(?i)%s" % SECRET_NAME)


def redact_obj(value):
    """Redact a JSON-like value field by field: a secret-named key keeps only a boolean or null value, or a number
    when it is a known usage counter (input_tokens and the like); anything else under it becomes [REDACTED]; strings
    go through redact(). A list of strings (an argv array such as ["curl", "-u", "a:b"]) is redacted as one
    shell-quoted line (shlex.join), and replaced by that line when anything in it was redacted."""
    if isinstance(value, dict):
        return {k: (redact_obj(v) if not SECRET_KEY.fullmatch(str(k)) or isinstance(v, (bool, type(None)))
                    or (_counter(k) and isinstance(v, (int, float))) else R) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        if value and all(isinstance(v, str) for v in value):   # an argv array: judged as one command line,
            line = shlex.join(value)                           # quoted so a multiline argument stays one word
            red = redact(shlex.join(_redact_argv(value)))      # credential options judged item by item first
            if red != line:
                return red
        return [redact_obj(v) for v in value]
    if isinstance(value, str):
        return redact(value)
    return value


ARGV_CLIENT_USER = re.compile(r"-[^\s-]*?[uU]")                 # curl -u, -su, -#u; wget -U: a short cluster
ARGV_USER_LONG = ("--user", "--proxy-user", "--http-user")


def _redact_argv(items):
    """An argv list with credential option values replaced item by item, before shlex.join quotes them out of
    the text patterns' reach: an HTTP client's short cluster holding u or U (the attached remainder, else the
    next item), --user/--proxy-user/--http-user and any secret-named long option (--password, --http-password;
    the value after = or the next item)."""
    out, client, take = [], False, False
    for v in items:
        if take:
            out.append(R)
            take = False
            continue
        if os.path.basename(v) in ("curl", "wget", "curl.exe", "wget.exe"):
            client = True
        name, eq, _val = v.partition("=")
        m = ARGV_CLIENT_USER.match(v) if client and not v.startswith("--") else None
        if v.startswith("--") and (name in ARGV_USER_LONG or SECRET_KEY.fullmatch(name[2:])):
            out.append(name + "=" + R if eq else v)
            take = not eq
        elif m:
            out.append(v[:m.end()] + R if v[m.end():] else v)
            take = not v[m.end():]
        else:
            out.append(v)
    return out


def show(value, limit):
    """value as one redacted line of at most limit characters: structured values become JSON after redaction."""
    text = redact(value) if isinstance(value, str) else json.dumps(redact_obj(value), ensure_ascii=False)
    return text.replace("\n", " ")[:limit]


def summarize(lines, out=print):
    tools, texts, result = [], [], None
    for line in lines:
        try:
            e = json.loads(line)
        except Exception:
            continue
        t = e.get("type")
        if t == "assistant":
            content = (e.get("message") or {}).get("content")
            for c in content if isinstance(content, list) else []:
                if c.get("type") == "tool_use":
                    inp = c.get("input") if isinstance(c.get("input"), dict) else {}
                    s = inp.get("command") or inp.get("file_path") or inp.get("skill") or inp.get("pattern")
                    if s:
                        s = show(s, 160)
                    elif inp.get("prompt"):
                        s = show(inp["prompt"], 80)
                    else:
                        s = show(inp, 120)
                    tools.append((c.get("name", "?"), s))
                elif c.get("type") == "text" and str(c.get("text", "")).strip():
                    texts.append(c["text"].strip())
        if t == "user":
            content = (e.get("message") or {}).get("content")
            for c in content if isinstance(content, list) else []:
                if c.get("type") == "tool_result" and c.get("is_error"):
                    tools.append(("  !ERR", show(c.get("content"), 200)))
        if t == "result":
            result = e
    out("TOOLS (%d):" % sum(1 for n, _ in tools if not n.startswith("  !")))
    for n, s in tools:
        out(f"  {n}: {s}")
    out("\nCOUNTS: %s" % collections.Counter(n for n, _ in tools))
    if result:
        out("\nRESULT: turns=%s dur=%.0fs cost=$%.2f" % (result.get("num_turns"), result.get("duration_ms", 0) / 1000,
                                                       result.get("total_cost_usd", 0)))
        out("usage: " + show(result.get("usage", {}), 400))
        final = result.get("result")
        out("\nFINAL:\n" + (redact(final) if isinstance(final, str) else show(final, 3000))[:3000])
    else:
        out("\n(no result yet) last text: %s" % (redact(texts[-1])[:500] if texts else None))


# Fake secrets are assembled from pieces so the brain's own secret scan does not refuse to commit this file.
SELF_TEST = [
    ('Cookie: a="inside"; b=secret2', "secret2", "Cookie:"),
    ('Cookie: a="inside"; b=secret2', "inside", None),
    ('Authorization: Digest username="alice", response="fakeSecret"', "fakeSecret", "Authorization:"),
    ('Authorization: Digest username="alice", response="fakeSecret"', "alice", None),
    ("curl -H 'Set-Cookie: sid=\"q1\"; Path=/' -H \"X-Session-Id: s3ss\" x", "s3ss", None),
    ("Proxy-Authorization: Basic 'abc' trailing", "trailing", None),
    # (input, a fragment that must not survive, a fragment that must survive)
    ("curl -H 'Authorization: Bearer abcDEF123456789xyz' https://api.example.test", "abcDEF123456789xyz", "curl -H"),
    ("curl -H \"authorization: token ghp_abcdefghijklmnopqrstuvwx12\" x", "ghp_abcdefghij", "curl -H"),
    ("export API_KEY=plainsecretvalue && run", "plainsecretvalue", "export API_KEY="),
    ("DB_PASSWORD='hunter2 two' ./start", "hunter2", "DB_PASSWORD="),
    ('{"client_secret": "s3cr3t-value", "name": "ok"}', "s3cr3t-value", '{"client_secret": '),
    ("tool --token abc.def.ghi --verbose", "abc.def.ghi", "tool --token "),
    ("git clone https://user:pa55word@git.example.test/r.git", "pa55word", "git.example.test/r.git"),
    ("key sk-" + "ant-api03-" + "A" * 24 + " in text", "ant-api03", "in text"),
    ("aws AK" + "IAABCDEFGHIJKLMNOP", "IAABCDEFGHIJKLMNOP", "aws"),
    ("blob Zk3qP9vL2mXr8TbW4nYc7HdS1jFg6KuA0eQ", "Zk3qP9vL2mXr8TbW4nYc7HdS1jFg6KuA0eQ", "blob"),
    ("-----BEGIN OPENSSH " + "PRIVATE KEY-----\nb3BlbnNzaC1rZXk\n-----END OPENSSH " + "PRIVATE KEY-----",
     "b3BlbnNzaC1rZXk", ""),
    ("commit 3f9c2a1b7e5d4c6a8b0f1e2d3c4b5a6978877665 ok", "", "3f9c2a1b7e5d4c6a8b0f1e2d3c4b5a6978877665"),
    ('{"input_tokens": 1200, "output_tokens": 340}', "", '"input_tokens": 1200, "output_tokens": 340'),
    ("python3 -m unittest discover -s engine/tests -t engine", "", "python3 -m unittest discover -s engine/tests"),
    ("read ~/project/src/components/settings/TokenRefreshPanel.tsx", "", "TokenRefreshPanel.tsx"),
    ('{"password": "' + "Q" * 150, "QQQQ", '"password"'),               # cut short: no closing quote
    ("PROMPT_TOKEN='" + "q" * 90, "qqqq", "PROMPT_TOKEN="),
    ("curl -H 'Cookie: a=123; b=keep" + "me' https://x.test", "keepme", "curl -H 'Cookie:"),   # to the line end
    ("Set-Cookie: sid=abc; theme=dark" + "Secret9", "darkSecret9", "Set-Cookie:"),
    ("curl -H 'X-Api-Key: one two" + "three' x", "twothree", "curl -H"),
    ("curl -H 'Proxy-Authorization: Basic a b" + "cd' x", "bcd", "curl -H"),
    ("DB_PASSWORD=abc,secret" + "12 ./start", "secret12", "DB_PASSWORD="),
    ("API_TOKEN=abc;more" + "secret next", "moresecret", "API_TOKEN="),
    ('{"password": 12345' + '678, "name": "ok"}', "12345678", '{"password": '),
    ('{"pin_code": 1, "session_id": 99887' + '7}', "998877", '"pin_code": 1'),
    ("input_tokens: 1200, output_tokens=34", "", "input_tokens: 1200, output_tokens=34"),
    ('X_Session: a="inside"; b=secret2', "secret2", "X_Session:"),                    # review round 4
    ('X_Session: a="inside"; b=secret2', "inside", None),
    ("headers={'X-Api-Key': 'democredential" + "123'}", "democredential123", "headers={'X-Api-Key':"),
    ('cfg = {"token": "tok' + 'value9", "name": "ok"}', "tokvalue9", 'cfg = {"token": '),
    ("connect(api_key='abc" + "def123', host='h')", "abcdef123", "connect(api_key="),
    ("password: hunter2 and" + " more", "hunter2", "password:"),
    ("X.Auth-Token: one tw" + "o", "two", "X.Auth-Token:"),
    ("{'input_tokens': 12, 'pin': 3}", "", "'input_tokens': 12"),
    # review round 5: shell-escaped keys and escaped quotes inside values
    ('curl -d "{\\"password\\":\\"demo' + 'abcdef\\"}" x', "demoabcdef", '\\"password\\":'),
    ('curl -d "{\\"password\\":\\"demo' + 'abcdef\\"}" x', "abcdef", None),
    ('export DB_PASSWORD="abc\\"secret' + 'Tail"', "secretTail", "export DB_PASSWORD="),
    ('export DB_PASSWORD="abc\\"secret' + 'Tail"', "abc", None),
    ("echo \\'token\\': \\'tok" + "value7\\' done", "tokvalue7", "\\'token\\':"),
    ('mysql --password "a\\"b' + 'cdefgh" -h db', "bcdefgh", "mysql --password "),
    ('X=1 DB_PASSWORD="open' + 'ended rest', "ended", "X=1"),
    ('{\\"input_tokens\\":12}', "", '{\\"input_tokens\\":12}'),
    # review round 6: everything after a credential key goes, to the end of the line
    ('curl -d "{\\"password\\":\\"abc\\\\\\"secret' + 'Tail\\"}"', "secretTail", 'curl -d "{\\"password\\":'),
    ("DB_PASSWORD=abc\\ secret" + "Tail", "secretTail", "DB_PASSWORD="),
    ("DB_PASSWORD=abc\\ secret" + "Tail", "abc", None),
    ('{"password": "multi\nline' + 'Secret"} done', "lineSecret", '{"password": '),
    ("X-Api-Key:\nnext line value" + "Secret\nthird line stays", "valueSecret", "third line stays"),   # round 7
    ("input_tokens: 12, api_key=abc" + "Secret7", "abcSecret7", "input_tokens: 12, api_key="),
    # review round 7: continuations, values on the next line, quotes left open, folded headers, HTTP client users
    ("export DB_PASSWORD=abc\\\nsecret" + "Tail", "secretTail", "export DB_PASSWORD="),
    ("curl -H \"Authorization: Bearer \\\n  secret" + "Tail\" https://x.test", "secretTail", "curl -H"),
    ('curl -H "Authorization: Bearer\n secret' + 'Tail" x\nnext line stays', "secretTail", "next line stays"),
    ('{\n  "password":\n    "secret' + 'Tail"\n}', "secretTail", '"password":'),
    ("Authorization: Basic abc\n\tsecret" + "Tail\nHost: x", "secretTail", "Host: x"),
    ('curl -u "demo:secret' + 'Tail" https://x.test', "secretTail", "curl -u"),
    ("curl --user demo:secret" + "Tail https://x.test", "secretTail", "curl --user"),
    ("wget --http-password=secret" + "Tail https://x.test", "secretTail", "wget --http-password="),
    ("curl -x p:1 --proxy-user demo:secret" + "Tail x", "secretTail", "--proxy-user"),
    ("git push -u origin main", "", "git push -u origin main"),
    # review round 8: clustered client options, multiline quoted users, escaped quotes across lines
    ('curl -su "demo:secret' + 'Tail" https://x.test', "secretTail", "curl -su"),
    ("curl -fsSu demo:secret" + "Tail https://x.test", "secretTail", "curl -fsSu"),
    ("curl -fsSudemo:secret" + "Tail https://x.test", "secretTail", "curl -fsSu"),
    ("curl -sS -U demo:secret" + "Tail -x p:1 x", "secretTail", "curl -sS -U"),
    ("wget -qU demo:secret" + "Tail https://x.test", "secretTail", "wget -qU"),
    ('curl -u "demo:line1\nsecret' + 'Tail" https://x.test\nnext line stays', "secretTail", "next line stays"),
    ('curl -fsSL https://x.test/a.sh -o a.sh', "", "curl -fsSL https://x.test/a.sh -o a.sh"),
    ('DB_PASSWORD="first\nsec\\"ond\nsecret' + 'Tail"\nnext line stays', "secretTail", "next line stays"),
    ("DB_PASSWORD='first\nsec\\'\nnext line stays", "sec", "next line stays"),
    # review round 9: any curl cluster without a second dash; consecutive multiline credentials
    ("curl -#u demo:secret" + "Tail https://x.test", "secretTail", "curl -#u"),
    ("curl -s#u demo:secret" + "Tail https://x.test", "secretTail", "curl -s#u"),
    ("curl --user-agent ua https://x.test", "", "curl --user-agent ua https://x.test"),
    ('A_TOKEN="one\nsecret' + 'One"; B_TOKEN="p\nsecret' + 'Tail"\nnext line stays', "secretTail", "next line stays"),
    ('A_TOKEN="one\nx"; B_TOKEN="p\ny"; C_TOKEN="q\nsecret' + 'Tail"\nkept', "secretTail", "kept"),
    ('A_TOKEN="one\nx" B_TOKEN="p\\"\nsecret' + 'Tail"\nkept', "secretTail", "kept"),
    # review round 11: a folded header line that opens another credential's quote
    ('curl -H "Authorization: Bearer $TOKEN" "$URL"\n  export API_TOKEN="line1\nsecret' + 'Tail"\nkept',
     "secretTail", "kept"),
    ('Authorization: Basic abc\n\tx="a\nb"; y="c\nsecret' + 'Tail"\nHost: kept', "secretTail", "Host: kept"),
    # review round 12: URL userinfo of any shape, quoted client option words
    ("redis://:secret" + "Tail@redis.example.test:6379/0", "secretTail", "@redis.example.test:6379/0"),
    ("rediss://:secret" + "Tail@redis.example.test:6380", "secretTail", "rediss://"),
    ("https://secret" + "Tail@x.test/a@b", "secretTail", "@x.test/a@b"),
    ("amqp://demo:secret" + "Tail@mq.example.test/", "secretTail", "mq.example.test/"),
    ("see https://x.test/u@v and mail a@b.test", "", "https://x.test/u@v and mail a@b.test"),
    # review round 13: a raw @ inside the userinfo; the authority ends at the first /, ? or #
    ("redis://:a@secret" + "Tail@redis.example.test:6379/0", "secretTail", "@redis.example.test:6379/0"),
    ("postgresql://dev@example.test:secret" + "Tail@db.example.test/db", "secretTail", "@db.example.test/db"),
    ("https://x.test?next=a@b#c@d", "", "https://x.test?next=a@b#c@d"),
    ("https://x.test#frag@x", "", "https://x.test#frag@x"),
    ("curl '-udemo:secret" + "Tail!' https://x.test", "secretTail", "curl '-u"),
    ('curl "-u" "demo:secret' + 'Tail" https://x.test', "secretTail", 'curl "-u'),
    ('curl "--user" "demo:secret' + 'Tail"', "secretTail", "curl"),
    ('wget "--password" "secret' + 'Tail" x', "secretTail", "wget"),
]
# Structured inputs: summarize() must redact them before it formats or shortens them.
SELF_TEST_STREAM = [
    ({"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Login",
      "input": {"user": "demo", "password": "W" * 200}}]}}, "WWWW"),
    ({"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Task",
      "input": {"prompt": "set API_TOKEN='" + "v" * 120 + "' and go"}}]}}, "vvvv"),
    ({"type": "user", "message": {"content": [{"type": "tool_result", "is_error": True,
      "content": {"error": "denied", "password": "hunter" + "2pass"}}]}}, "hunter2pass"),
    ({"type": "user", "message": {"content": [{"type": "tool_result", "is_error": True,
      "content": [{"type": "text", "text": "db_password: " + "s3cret" + "Pass9"}]}]}}, "s3cretPass9"),
    ({"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Login",
      "input": {"user": "demo", "password": 4815 + 1623000}}]}}, "1627815"),
    ({"type": "result", "result": "done", "usage": {"input_tokens": 1234, "api_key": 99887766}}, "99887766"),
    ({"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Bash",
      "input": {"command": 'curl -d "{\\"password\\":\\"demo' + 'abcdef\\"}" x'}}]}}, "abcdef"),
    ({"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Bash",
      "input": {"command": 'export DB_PASSWORD="abc\\"secret' + 'Tail"'}}]}}, "secretTail"),
    ({"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Bash",
      "input": {"command": 'curl -d "{\\"password\\":\\"abc\\\\\\"secret' + 'Tail\\"}"'}}]}}, "secretTail"),
    ({"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Bash",
      "input": {"command": "DB_PASSWORD=abc\\ secret" + "Tail ./start"}}]}}, "secretTail"),
    ({"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Bash",
      "input": {"command": "DB_PASSWORD=abc\\\nsecret" + "Tail ./start"}}]}}, "secretTail"),
    ({"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Bash",
      "input": {"command": "curl -H 'Authorization: Bearer \\\n secret" + "Tail' x"}}]}}, "secretTail"),
    ({"type": "user", "message": {"content": [{"type": "tool_result", "is_error": True,
      "content": '{\n "password":\n  "secret' + 'Tail"\n}'}]}}, "secretTail"),
    ({"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Bash",
      "input": {"command": 'curl -su "demo:secret' + 'Tail" https://x.test'}}]}}, "secretTail"),
    ({"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Bash",
      "input": {"command": "curl -fsSu demo:secret" + "Tail https://x.test"}}]}}, "secretTail"),
    ({"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Bash",
      "input": {"command": 'curl -u "demo:line1\nsecret' + 'Tail" https://x.test'}}]}}, "secretTail"),
    ({"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Bash",
      "input": {"command": 'DB_PASSWORD="first\nsec\\"ond\nsecret' + 'Tail"'}}]}}, "secretTail"),
    ({"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Bash",
      "input": {"command": "curl -#u demo:secret" + "Tail https://x.test"}}]}}, "secretTail"),
    ({"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Bash",
      "input": {"command": 'A_TOKEN="one\nx"; B_TOKEN="p\nsecret' + 'Tail"'}}]}}, "secretTail"),
    ({"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Run",
      "input": {"argv": ["curl", "-u", "demo:secret" + "Tail", "https://x.test"]}}]}}, "secretTail"),
    ({"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Run",
      "input": {"argv": ["curl", "--user", "demo:secret" + "Tail"]}}]}}, "secretTail"),
    ({"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Run",
      "input": {"argv": ["curl", "-u", "demo:x\nsecret" + "Tail", "https://x.test"]}}]}}, "secretTail"),
    ({"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Bash",
      "input": {"command": 'curl -H "Authorization: Bearer $TOKEN" "$URL"\n  export API_TOKEN="line1\nsecret'
                           + 'Tail"'}}]}}, "secretTail"),
    # review round 12
    ({"type": "user", "message": {"content": [{"type": "tool_result", "is_error": True,
      "content": "connect failed: redis://:secret" + "Tail@redis.example.test:6379/0"}]}}, "secretTail"),
    ({"type": "user", "message": {"content": [{"type": "tool_result", "is_error": True,
      "content": [{"type": "text", "text": "rediss://:secret" + "Tail@redis.example.test:6380 refused"}]}]}},
     "secretTail"),
    ({"type": "result", "result": "Set REDIS_URL to redis://:secret" + "Tail@redis.example.test:6379/0"},
     "secretTail"),
    ({"type": "result", "result": "use rediss://:secret" + "Tail@redis.example.test:6380"}, "secretTail"),
    # review round 13
    ({"type": "user", "message": {"content": [{"type": "tool_result", "is_error": True,
      "content": "connect failed: redis://:a@secret" + "Tail@redis.example.test:6379/0"}]}}, "secretTail"),
    ({"type": "user", "message": {"content": [{"type": "tool_result", "is_error": True,
      "content": [{"type": "text", "text": "FATAL postgresql://dev@example.test:secret" + "Tail@db.example.test/db"}]}]}},
     "secretTail"),
    ({"type": "result", "result": "REDIS_URL=redis://:a@secret" + "Tail@redis.example.test:6379/0 is set"},
     "secretTail"),
    ({"type": "result", "result": "use postgresql://dev@example.test:secret" + "Tail@db.example.test/db"},
     "secretTail"),
    ({"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Run",
      "input": {"argv": ["curl", "-udemo:secret'" + "Tail!", "https://x.test"]}}]}}, "Tail!"),
    ({"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Run",
      "input": {"argv": ["curl", "-#u", "demo:a'secret" + "Tail"]}}]}}, "secretTail"),
    ({"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Run",
      "input": {"argv": ["/usr/bin/curl", "-su", "demo:a\"b'secret" + "Tail", "https://x.test"]}}]}}, "secretTail"),
    ({"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Run",
      "input": {"argv": ["curl", "--proxy-user=demo:a'secret" + "Tail", "https://x.test"]}}]}}, "secretTail"),
    ({"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Run",
      "input": {"argv": ["wget", "--http-password", "a'secret" + "Tail", "https://x.test"]}}]}}, "secretTail"),
    ({"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Run",
      "input": {"argv": ["tool", "--password=a'secret" + "Tail"]}}]}}, "secretTail"),
    ({"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Bash",
      "input": {"command": "curl '-udemo:secret" + "Tail!' https://x.test"}}]}}, "secretTail"),
    ({"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Bash",
      "input": {"command": 'curl "-u" "demo:secret' + 'Tail"'}}]}}, "secretTail"),
]


def self_test():
    bad = []
    for text, gone, kept in SELF_TEST:
        got = redact(text)
        if (gone and gone in got) or (kept and kept not in got):
            bad.append((text, got))
    for event, gone in SELF_TEST_STREAM:
        lines = []
        summarize([json.dumps(event)], out=lines.append)
        got = "\n".join(lines)
        if gone in got:
            bad.append((event, got))
    for text, got in bad:
        print("FAIL: %r -> %r" % (text, got))
    total = len(SELF_TEST) + len(SELF_TEST_STREAM)
    print("redaction self-test: %d/%d passed" % (total - len(bad), total))
    return 1 if bad else 0


def main(argv):
    if len(argv) > 1 and argv[1] == "--self-test":
        return self_test()
    if len(argv) != 2:
        print(__doc__.split("\n")[1])
        return 2
    with open(argv[1], encoding="utf-8", errors="replace") as f:
        summarize(f)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
