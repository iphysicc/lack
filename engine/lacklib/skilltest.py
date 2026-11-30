"""Skill trigger tests: run real, isolated agent sessions and report whether a skill was invoked.

Detection comes from a PreToolUse hook log written by the real session (matcher `Skill`), never from
the model's text. Sessions run one at a time in a temp project directory; the machine's own hooks,
rules and skills are excluded with `--setting-sources project,local`.
"""
import json
import os
import re
import shlex
import shutil
import subprocess
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import List, Optional, Tuple

from . import core

SKILL_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]*$")


@dataclass
class TriggerResult:
    prompt: str
    expected: bool
    hits: int          # runs in which the skill was invoked
    runs: int
    problems: List[str] = field(default_factory=list)   # timeouts, non-zero exits, start failures

    @property
    def ok(self) -> bool:
        if self.expected:
            return self.runs > 0 and self.hits == self.runs
        return self.hits == 0


def load_triggers(brain, skill: str) -> Tuple[List[str], List[str]]:
    """Return (should, should_not) from skills/<skill>/triggers.json. Raises ValueError with a fix hint."""
    if not SKILL_NAME_RE.match(skill or ""):
        raise ValueError("invalid skill name %r: use the directory name under skills/" % (skill,))
    path = brain.root / "skills" / skill / "triggers.json"
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except OSError:
        raise ValueError("no %s: create it as {\"should\": [...], \"should_not\": [...]}" % path)
    except ValueError as e:
        raise ValueError("%s is not valid JSON (%s)" % (path, e))
    if not isinstance(data, dict):
        raise ValueError("%s must be a JSON object with keys should and should_not" % path)
    out = []
    for key in ("should", "should_not"):
        items = data.get(key, [])
        if not isinstance(items, list) or not all(isinstance(x, str) and x.strip() for x in items):
            raise ValueError("%s: \"%s\" must be a list of non-empty strings" % (path, key))
        out.append(list(items))
    return out[0], out[1]


def _clean_env() -> dict:
    env = {k: v for k, v in os.environ.items() if not (k.startswith("CLAUDE_CODE_") or k.startswith("CLAUDECODE"))}
    # The child must not write memory: with auto-memory on, a test prompt such as "remember X" would write into the
    # real memory directory (the brain) and corrupt what the test measures. Set after the strip above.
    env["CLAUDE_CODE_DISABLE_AUTO_MEMORY"] = "1"
    return env


_ALLOWED_TOOLS_RE = re.compile(r"^[ \t]*allowed[-_]tools[ \t]*:", re.I | re.M)


def _frontmatter_block(text: str) -> str:
    lines = text.lstrip("\ufeff").split("\n")
    if not lines or lines[0].rstrip() != "---":
        return ""
    for i in range(1, len(lines)):
        if lines[i].rstrip() == "---":
            return "\n".join(lines[1:i])
    return ""


def _check_no_allowed_tools(brain) -> None:
    """A skill that declares `allowed-tools` pre-approves those tools for the child session, which would let a
    test prompt run them (Bash, Write) outside the temp project. Refuse to run rather than test that."""
    src = brain.root / "skills"
    if not src.is_dir():
        return
    for d in sorted(src.iterdir()):
        md = d / "SKILL.md"
        if not (d.is_dir() and md.is_file()):
            continue
        try:
            text = md.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if _ALLOWED_TOOLS_RE.search(_frontmatter_block(text)):
            raise ValueError("skills/%s/SKILL.md declares allowed-tools, which would pre-approve tools in the test "
                             "session (it could write outside the temp project). Remove it from the frontmatter "
                             "(or test on a brain copy without it), then run again." % core.safe_text(d.name, 60, quote=False))


def _mangle(path: str) -> str:
    """How the harness names a project directory: every non-alphanumeric character becomes `-`."""
    return re.sub(r"[^A-Za-z0-9]", "-", str(path))


def _projects_root(projects_dir: Optional[Path]) -> Path:
    if projects_dir is not None:
        return Path(projects_dir)
    base = os.environ.get("CLAUDE_CONFIG_DIR")
    return (Path(base).expanduser() if base else Path.home() / ".claude") / "projects"


def _remove_harness_project_dirs(tmp: Path, projects_dir: Optional[Path]) -> None:
    """Delete what the harness recorded for the temp project (its transcripts and caches). Only directories whose
    name starts with the mangled temp path (as typed and with symlinks resolved) and contains `lack-skilltest`
    are removed; anything else under projects/ is left alone. Never raises."""
    try:
        root = _projects_root(projects_dir)
        if not root.is_dir():
            return
        prefixes = {_mangle(str(tmp)), _mangle(os.path.realpath(str(tmp)))}
        for d in root.iterdir():
            if "lack-skilltest" not in d.name or d.is_symlink() or not d.is_dir():
                continue
            if any(d.name.startswith(p) for p in prefixes):
                shutil.rmtree(str(d), ignore_errors=True)
    except Exception:  # noqa: BLE001
        pass


def _make_project(brain, tmp: Path) -> Tuple[Path, Path]:
    """Temp project with a copy of every brain skill and a settings file logging Skill hook input."""
    project = tmp / "project"
    skills_dst = project / ".claude" / "skills"
    skills_dst.mkdir(parents=True)
    src = brain.root / "skills"
    if src.is_dir():
        for d in sorted(src.iterdir()):
            if d.is_dir() and not d.is_symlink() and (d / "SKILL.md").is_file():
                shutil.copytree(str(d), str(skills_dst / d.name), symlinks=False)
    log = tmp / "skill-hook.log"
    log.write_text("", encoding="utf-8")
    settings = {"autoMemoryEnabled": False, "hooks": {"PreToolUse": [{"matcher": "Skill", "hooks": [
        {"type": "command", "command": "cat >> " + shlex.quote(log.as_posix())}]}]}}
    settings_path = tmp / "settings.json"
    settings_path.write_text(json.dumps(settings), encoding="utf-8")
    return project, settings_path


def _invoked(log_text: str, skill: str) -> bool:
    """True when a logged hook input names the skill (a `plugin:` prefix is ignored)."""
    dec = json.JSONDecoder()
    i, n = 0, len(log_text)
    while i < n:
        while i < n and log_text[i].isspace():
            i += 1
        if i >= n:
            break
        try:
            obj, i = dec.raw_decode(log_text, i)
        except ValueError:
            nxt = log_text.find("\n", i)
            if nxt < 0:
                break
            i = nxt + 1
            continue
        if not isinstance(obj, dict):
            continue
        ti = obj.get("tool_input")
        name = ti.get("skill") if isinstance(ti, dict) else None
        if obj.get("tool_name") in (None, "Skill") and isinstance(name, str):
            if name.split(":")[-1] == skill:
                return True
    return False


def _is_batch_shim(exe: str) -> bool:
    """True for a Windows batch launcher (`claude.cmd`), which needs cmd.exe and its quoting rules."""
    return os.name == "nt" and exe.lower().endswith((".cmd", ".bat"))


def _cmd_unsafe(arg: str) -> bool:
    """True when cmd.exe would reinterpret this argument (metacharacters, quotes, variable expansion)."""
    return any(c in arg for c in '&|<>^%"!\r\n')


def _run_once(project: Path, settings: Path, log: Path, prompt: str, skill: str, model: str,
              claude_bin: str, timeout: int) -> Tuple[bool, Optional[str]]:
    """One session. Returns (invoked, problem). A timeout or non-zero exit is never counted as invoked."""
    try:
        log.write_text("", encoding="utf-8")
    except OSError:
        pass
    exe = shutil.which(claude_bin) or claude_bin
    # On Windows the CLI is usually an npm `.cmd` shim, which CreateProcess runs through cmd.exe: the prompt
    # (free text with quotes, %, &, newlines) must not travel on that command line, so it goes through stdin
    # (`claude -p` reads the prompt from stdin when none is given). Everywhere else it stays an argument.
    shim = _is_batch_shim(exe)
    rest = ["--model", model, "--setting-sources", "project,local", "--settings", str(settings),
            "--tools", "Skill", "--allowedTools", "Skill", "--permission-mode", "dontAsk", "--output-format", "text"]
    if shim:
        bad = [a for a in rest if _cmd_unsafe(a)]
        if bad:
            return False, "refusing to pass %s through cmd.exe: %s" % (exe, core.safe_text(bad[0], 60, quote=False))
        cmd = [exe, "-p"] + rest
    else:
        cmd = [exe, "-p", prompt] + rest
    kw: dict = {}
    if os.name == "nt":
        kw["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    else:
        kw["start_new_session"] = True
    try:
        proc = subprocess.Popen(cmd, cwd=str(project), env=_clean_env(),
                                stdin=subprocess.PIPE if shim else subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, **kw)
    except OSError as e:
        return False, "could not start %s: %s" % (claude_bin, core.safe_text(str(e), 100, quote=False))
    try:
        _out, err = proc.communicate(input=prompt.encode("utf-8") if shim else None, timeout=timeout)
    except subprocess.TimeoutExpired:
        core._kill_tree(proc)
        try:
            proc.communicate(timeout=2)
        except Exception:
            pass
        return False, "timeout after %ds" % timeout
    except Exception as e:
        core._kill_tree(proc)
        return False, "run failed: %s" % core.safe_text(str(e), 100, quote=False)
    if proc.returncode != 0:
        tail = core.safe_text((err or b"").decode("utf-8", "replace")[-200:], 120, quote=False)
        return False, "exit code %s (%s)" % (proc.returncode, tail)
    try:
        text = log.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False, "hook log unreadable"
    return _invoked(text, skill), None


def run(brain, skill: str, model: str = "sonnet", runs: int = 1, claude_bin: str = "claude",
        timeout: int = 120, limit: Optional[int] = None, projects_dir: Optional[Path] = None) -> List[TriggerResult]:
    """Run every trigger prompt of `skill`, one session at a time. `limit` keeps only the first N
    prompts of each list. Raises ValueError when triggers.json is missing or malformed, or when a brain skill
    declares `allowed-tools`. The child session cannot write outside its temp project (no memory, only the Skill
    tool); afterwards the project directory the harness created for it under `projects_dir` (default
    ~/.claude/projects) is deleted."""
    should, should_not = load_triggers(brain, skill)
    _check_no_allowed_tools(brain)
    if limit is not None:
        should, should_not = should[:max(limit, 0)], should_not[:max(limit, 0)]
    runs = max(int(runs), 1)
    results: List[TriggerResult] = []
    tmp = Path(tempfile.mkdtemp(prefix="lack-skilltest-"))
    try:
        project, settings = _make_project(brain, tmp)
        log = tmp / "skill-hook.log"
        for expected, prompts in ((True, should), (False, should_not)):
            for prompt in prompts:
                res = TriggerResult(prompt=prompt, expected=expected, hits=0, runs=runs)
                for _ in range(runs):
                    hit, problem = _run_once(project, settings, log, prompt, skill, model, claude_bin, timeout)
                    res.hits += 1 if hit else 0
                    if problem:
                        res.problems.append(problem)
                results.append(res)
    finally:
        shutil.rmtree(str(tmp), ignore_errors=True)
        _remove_harness_project_dirs(tmp, projects_dir)
    return results


def report(results: List[TriggerResult], skill: str) -> str:
    lines = ["Skill trigger test: %s" % skill, "expect      result  hits  prompt"]
    for r in results:
        lines.append("%-11s %-7s %-5s %s" % ("should" if r.expected else "should-not", "ok" if r.ok else "FAIL",
                                              "%d/%d" % (r.hits, r.runs), core.safe_text(r.prompt, 70)))
    flagged = [r for r in results if r.problems]
    if flagged:
        lines.append("Run problems (counted as not invoked):")
        for r in flagged:
            lines.append("  %s: %s" % (core.safe_text(r.prompt, 40), "; ".join(sorted(set(r.problems)))))
    good = sum(1 for r in results if r.ok)
    lines.append("%d/%d as expected" % (good, len(results)))
    return "\n".join(lines)
