"""R2.7: the CLI entry point and the guard survive a legacy console code page, raw bytes on stdin and a
broken import. Everything runs as a subprocess against a temp brain and a temp HOME."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ENGINE = Path(__file__).resolve().parent.parent
LACK = ENGINE / "lack.py"
GUARD = ENGINE / "guard" / "bash-guard.py"
LAUNCHER = ENGINE / "lack"
ARROW = "←"
HAVE_SH = shutil.which("sh") is not None


def git(path, *args):
    subprocess.run(["git", "-C", str(path), *args], check=True, capture_output=True)


class CliBase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name).resolve()
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.root = self.tmp / "brain"
        (self.root / "notes").mkdir(parents=True)
        git(self.root, "init", "-q", "-b", "main")
        git(self.root, "config", "user.name", "t")
        git(self.root, "config", "user.email", "t@t")
        (self.root / ".gitignore").write_text(".local/\nMEMORY.md\n")
        (self.root / "notes" / "arrow.md").write_text(
            "---\nname: arrow\ndescription: go %s back çş “quoted”\nmetadata:\n  type: project\n"
            "verified: 2026-11-30\n---\nbody\n" % ARROW, encoding="utf-8")
        git(self.root, "add", "-A")
        git(self.root, "commit", "-qm", "init")

    def env(self, **extra):
        e = dict(os.environ, LACK_HOME=str(self.root), HOME=str(self.home), USERPROFILE=str(self.home), LACK_HOST="t")
        e.pop("PYTHONIOENCODING", None)
        e.update(extra)
        return e

    def hook(self, event, payload, engine=None, extra_args=(), **extra):
        """Hooks run the way the harness runs them: through the `engine/lack` launcher, so the process status is the
        one the harness sees (the launcher, not Python, decides it)."""
        if not HAVE_SH:
            self.skipTest("no sh")
        data = payload if isinstance(payload, bytes) else json.dumps(payload, ensure_ascii=False).encode("utf-8")
        return subprocess.run(["sh", str((engine or ENGINE) / "lack"), "hook", event, *extra_args], input=data,
                              capture_output=True, env=self.env(**extra), timeout=60)

    def leak_for(self, session="s1"):
        """A note holding a secret-like line that `session` wrote (its trace says so)."""
        (self.root / "notes" / "leak.md").write_text(
            "---\nname: leak\ndescription: d\nmetadata:\n  type: project\nverified: 2026-11-30\n---\nkey: %s\n"
            % ("sk-ant-" + "B" * 24), encoding="utf-8")
        d = self.root / ".local" / "sessions"
        d.mkdir(parents=True, exist_ok=True)
        (d / (session + ".tsv")).write_text("%d\twrite\tnotes/leak.md\n" % time.time(), encoding="utf-8")


class EncodingTests(CliBase):
    def test_session_start_survives_a_legacy_console_code_page(self):
        (self.root / "MEMORY.md").write_text("# stale index\n", encoding="utf-8")     # so the index delta is echoed
        p = self.hook("session-start", {"hook_event_name": "SessionStart", "session_id": "s1", "source": "startup"},
                      PYTHONIOENCODING="cp1254")
        self.assertEqual(p.returncode, 0, p.stderr)
        out = p.stdout.decode("utf-8")                       # stdout is UTF-8 whatever the console says
        self.assertNotIn("failed", out)
        self.assertIn("go %s back" % ARROW, out)

    def test_hook_input_is_decoded_as_utf8_with_replacement(self):
        raw = b'{"hook_event_name":"PostToolUse","session_id":"s1","tool_name":"Bash","tool_input":{"command":"echo \xff\xfe %s"}}' % ARROW.encode("utf-8")
        p = self.hook("post-tool", raw, PYTHONIOENCODING="cp1254")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertNotIn(b"failed", p.stdout)

    def test_non_hook_command_prints_utf8_too(self):
        p = subprocess.run([sys.executable, str(LACK), "decisions", "x"], capture_output=True, env=self.env(PYTHONIOENCODING="cp1254"))
        self.assertEqual(p.returncode, 0)

    def test_guard_reads_raw_utf8_bytes_under_a_legacy_code_page(self):
        for cmd in ("git commit -m \"fix “q”\"", "echo \"%s back\"" % ARROW):
            data = json.dumps({"tool_input": {"command": cmd}, "cwd": "/tmp"}, ensure_ascii=False).encode("utf-8")
            p = subprocess.run([sys.executable, str(GUARD)], input=data, capture_output=True,
                               env=self.env(PYTHONIOENCODING="cp1254"))
            self.assertEqual(p.returncode, 0, (cmd, p.stderr))
            self.assertEqual(p.stdout, b"")

    def test_guard_with_invalid_utf8_still_decides(self):
        data = b'{"tool_input":{"command":"echo \xff\xfe hi"},"cwd":"/tmp"}'
        p = subprocess.run([sys.executable, str(GUARD)], input=data, capture_output=True, env=self.env())
        self.assertEqual(p.returncode, 0, p.stderr)


class LauncherExitStatusTests(CliBase):
    """S2.2: only the stop hook's deliberate block reaches the harness as exit 2. Python's own exit 2 (cannot open
    file, usage error), 1 (crash) and a missing Python must never block a turn."""

    STOP = {"hook_event_name": "Stop", "session_id": "s1", "cwd": "/"}

    def engine_copy(self, lack_py=None):
        eng = self.tmp / ("engine-copy-%d" % len(list(self.tmp.glob("engine-copy-*"))))
        shutil.copytree(str(ENGINE), str(eng), ignore=shutil.ignore_patterns("tests", "__pycache__"))
        if lack_py is not None:
            (eng / "lack.py").write_text(lack_py, encoding="utf-8")
        return eng

    def test_deliberate_block_is_status_3_in_python_and_2_through_the_launcher(self):
        self.leak_for()
        direct = subprocess.run([sys.executable, str(LACK), "hook", "stop"], input=json.dumps(self.STOP).encode(),
                                capture_output=True, env=self.env(), timeout=60)
        self.assertEqual(direct.returncode, 3, direct.stderr)
        p = self.hook("stop", self.STOP)
        self.assertEqual(p.returncode, 2, p.stderr)
        self.assertIn(b"not committed: notes/leak.md", p.stderr)

    def test_normalized_output_keeps_exit_code_2_in_its_json(self):
        self.leak_for("agy_c1")
        p = self.hook("stop", {"name": "stop", "session": "agy_c1", "cwd": "/"}, extra_args=("--normalized",))
        out = json.loads(p.stdout.decode("utf-8"))
        self.assertEqual(out["exit_code"], 2)
        self.assertIn("not committed: notes/leak.md", out["stderr"])

    def test_clean_stop_exits_zero(self):
        p = self.hook("stop", self.STOP)
        self.assertEqual(p.returncode, 0, p.stderr)

    def test_missing_lack_py_exits_zero_with_one_line(self):
        eng = self.engine_copy()
        (eng / "lack.py").unlink()
        for event in ("stop", "session-start", "post-tool"):
            p = self.hook(event, self.STOP, engine=eng)
            self.assertEqual(p.returncode, 0, (event, p.stderr))
            lines = p.stdout.decode("utf-8").strip().splitlines()
            self.assertEqual(len(lines), 1, lines)
            self.assertIn("lack.py", lines[0])

    def test_python_exit_codes_other_than_3_never_block(self):
        for code in ("sys.exit(2)", "sys.exit(1)", "sys.exit(4)", "raise RuntimeError('x')", "sys.exit(0)"):
            eng = self.engine_copy("import sys\n" + code + "\n")
            p = self.hook("stop", self.STOP, engine=eng)
            self.assertEqual(p.returncode, 0, (code, p.stderr))

    def test_a_syntax_error_in_lack_py_does_not_block(self):
        eng = self.engine_copy("def (:\n")
        self.assertEqual(self.hook("stop", self.STOP, engine=eng).returncode, 0)

    def test_only_python_status_3_becomes_2(self):
        eng = self.engine_copy("import sys\nsys.exit(3)\n")
        self.assertEqual(self.hook("stop", self.STOP, engine=eng).returncode, 2)

    def test_hook_stdin_reaches_python(self):
        eng = self.engine_copy("import sys\nsys.stdout.write(sys.stdin.read())\n")
        p = self.hook("stop", {"marker": "from-stdin"}, engine=eng)
        self.assertIn(b"from-stdin", p.stdout)
        self.assertEqual(p.returncode, 0)

    def test_other_commands_keep_the_python_status(self):
        if not HAVE_SH:
            self.skipTest("no sh")
        eng = self.engine_copy("import sys\nsys.exit(5)\n")
        p = subprocess.run(["sh", str(eng / "lack"), "check"], capture_output=True, env=self.env(), timeout=60)
        self.assertEqual(p.returncode, 5)

    def test_no_python_exits_zero_with_a_line(self):
        if not HAVE_SH or os.name == "nt":
            self.skipTest("needs a POSIX sh and an empty PATH")
        empty = self.tmp / "empty-path"
        empty.mkdir()
        p = subprocess.run([shutil.which("sh"), str(LAUNCHER), "hook", "stop"], input=b"{}", capture_output=True,
                           env=self.env(PATH=str(empty)), timeout=60)
        self.assertEqual(p.returncode, 0)
        self.assertIn(b"Python 3 not found", p.stdout)


class ImportSafetyTests(CliBase):
    def broken_engine(self):
        eng = self.tmp / "engine"
        shutil.copytree(str(ENGINE), str(eng), ignore=shutil.ignore_patterns("tests", "__pycache__"))
        (eng / "lacklib" / "core.py").write_text('raise ImportError("boom from core")\n', encoding="utf-8")
        return eng

    def test_import_failure_in_a_hook_exits_zero_with_a_note(self):
        eng = self.broken_engine()
        for event in ("session-start", "post-tool", "stop"):
            p = self.hook(event, {"hook_event_name": "x", "session_id": "s1"}, engine=eng)
            self.assertEqual(p.returncode, 0, (event, p.stderr))
            self.assertIn("lack hook %s failed: ImportError: boom from core" % event, p.stdout.decode("utf-8"))

    def test_import_failure_in_a_normal_command_may_fail(self):
        eng = self.broken_engine()
        p = subprocess.run([sys.executable, str(eng / "lack.py"), "check"], capture_output=True, env=self.env())
        self.assertNotEqual(p.returncode, 0)

    def test_garbage_stdin_still_exits_zero(self):
        p = self.hook("post-tool", b"\xff\xfe not json")
        self.assertEqual(p.returncode, 0)
        self.assertIn(b"lack hook post-tool failed", p.stdout)


if __name__ == "__main__":
    unittest.main()
