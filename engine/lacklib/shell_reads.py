"""Recognize simple shell reads without executing commands or expanding arbitrary globs."""
import os
import re
import shlex

READ_CMDS = {"cat", "sed", "head", "tail", "less", "more", "bat", "nl", "grep", "rg", "awk"}
HOME_LEAD = re.compile(r"^\$(?:\{HOME\}|HOME(?![A-Za-z0-9_]))")   # $HOME or ${HOME}, not $HOME_REPO


def read_paths(cmd, cwd, root, *, kinds=False):
    home = os.path.expanduser("~")
    found = {}
    base = cwd or home
    root_prefix = os.path.normcase(os.path.realpath(root)) + os.path.sep
    try:
        lexer = shlex.shlex((cmd or "").replace("\n", ";"), posix=True, punctuation_chars=";&|")
        if os.name == "nt":
            lexer.escape = ""  # Backslashes in native paths are directory separators.
        lexer.whitespace_split = True
        lexer.whitespace = " \t\r\n"
        lexer.commenters = ""
        segments = [[]]
        for word in lexer:
            if word in ("&&", "||", ";", "|", "&", "\n"):
                segments.append([])
            else:
                segments[-1].append(word)
    except ValueError:
        return []
    for words in segments:
        if not words:
            continue
        if words[0] == "cd":
            target = os.path.expanduser(HOME_LEAD.sub(lambda _m: home, words[-1])) if len(words) > 1 else home
            path = os.path.join(base, target)
            if os.path.isdir(path):
                base = os.path.realpath(path)
            continue
        if os.path.basename(words[0]) not in READ_CMDS:
            continue
        for w in words[1:]:
            if w.startswith("-") or not w.endswith(".md"):
                continue
            # Bounded flat alternatives only, e.g. notes/{alpha,beta}.md.
            brace = re.fullmatch(r"([^{}]*)\{([a-z0-9_,-]+)\}([^{}]*)", w)
            choices = [w]
            if brace:
                prefix, names, suffix = brace.groups()
                choices = [prefix + n + suffix for n in names.split(",")[:32]]
            for choice in choices:
                p = os.path.expanduser(HOME_LEAD.sub(lambda _m: home, choice))
                p = os.path.realpath(p if os.path.isabs(p) else os.path.join(base, p))
                if os.path.normcase(p).startswith(root_prefix):
                    partial = os.path.basename(words[0]) not in {"cat", "bat", "nl", "less", "more"}
                    found[p] = partial and found.get(p, True)
    return list(found.items()) if kinds else list(found)
