"""Worker identity reaches the guard from every harness: a worker marked only by <brain>/.local/workers/<id> (no
LACK_WORKER in the environment) cannot commit or push in the brain, whether the guard is called by Claude Code
directly, by the Codex adapter or by the Antigravity adapter. <id> is the canonical session id the engine hooks use
as ev.session for that harness: Claude Code's session_id as is, codex_<thread id>, agy_<conversationId>."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ENGINE = Path(__file__).resolve().parent.parent
GUARD = ENGINE / "guard" / "bash-guard.py"
CODEX_HOOK = ENGINE / "adapters" / "codex" / "hooks" / "codex-hook.py"
AGY_HOOK = ENGINE / "adapters" / "antigravity" / "hooks" / "pre-tool-use.py"

COMMIT = "git -C ~/lack commit -m x"
OK = "git -C ~/lack status"


class WorkerIdentity(unittest.TestCase):
    def setUp(self):
        if shutil.which("sh") is None:
            self.skipTest("no sh")
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name).resolve()
        self.home = self.tmp / "home"
        (self.home / "lack" / ".local" / "workers").mkdir(parents=True)
        # The adapters find the guard under LACK_HOME; the guard itself looks for markers under ~/lack.
        self.root = self.tmp / "brain"
        shutil.copytree(str(ENGINE), str(self.root / "engine"),
                        ignore=shutil.ignore_patterns("__pycache__", "tests", "adapters"))

    def env(self):
        e = {k: v for k, v in os.environ.items()
             if k not in ("LACK_HOME", "HOME", "USERPROFILE", "LACK_WORKER", "LACK_GUARD_SHARED_SERVER")}
        e.update({"HOME": str(self.home), "USERPROFILE": str(self.home), "LACK_HOME": str(self.root),
                  "LACK_HOST": "testhost"})
        return e

    def mark(self, sid):
        (self.home / "lack" / ".local" / "workers" / sid).touch()

    def run_py(self, script, payload, *args):
        res = subprocess.run([sys.executable, str(script), *args], input=json.dumps(payload).encode("utf-8"),
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=self.env(), timeout=60)
        return res.returncode, res.stdout.decode("utf-8", "replace"), res.stderr.decode("utf-8", "replace")

    # Claude Code: the payload's session_id is already the canonical id.
    def claude(self, cmd, sid):
        code, out, _ = self.run_py(GUARD, {"tool_input": {"command": cmd}, "cwd": str(self.tmp), "session_id": sid})
        return "block" if code == 2 else ("allow" if code == 0 and not out.strip() else out)

    def codex(self, cmd, thread):
        code, _, _ = self.run_py(CODEX_HOOK, {"session_id": thread, "cwd": str(self.tmp), "hook_event_name": "PreToolUse",
                                              "tool_name": "Bash", "tool_input": {"command": cmd}}, "PreToolUse")
        return "block" if code == 2 else "allow"

    def agy(self, cmd, conv):
        _, out, _ = self.run_py(AGY_HOOK, {"conversationId": conv, "toolCall": {
            "name": "run_command", "args": {"CommandLine": cmd, "Cwd": str(self.tmp)}}})
        return "block" if json.loads(out)["decision"] == "deny" else "allow"

    def test_claude_marker_only_worker(self):
        self.mark("0f1e-claude")
        self.assertEqual(self.claude(COMMIT, "0f1e-claude"), "block")
        self.assertEqual(self.claude(OK, "0f1e-claude"), "allow")
        self.assertEqual(self.claude(COMMIT, "another-session"), "allow")

    def test_codex_marker_uses_the_prefixed_id(self):
        self.mark("codex_t-42")
        self.assertEqual(self.codex(COMMIT, "t-42"), "block")
        self.assertEqual(self.codex("git --git-dir=$HOME/lack/.git push", "t-42"), "block")
        self.assertEqual(self.codex(OK, "t-42"), "allow")
        self.assertEqual(self.codex(COMMIT, "t-43"), "allow")

    def test_codex_unprefixed_marker_is_not_this_session(self):
        # The guard does not re-prefix: a marker named after the raw thread id is not the canonical one.
        self.mark("t-42")
        self.assertEqual(self.codex(COMMIT, "t-42"), "allow")

    def test_antigravity_marker_uses_the_conversation_id(self):
        self.mark("agy_c-7")
        self.assertEqual(self.agy(COMMIT, "c-7"), "block")
        self.assertEqual(self.agy("lack sync", "c-7"), "block")
        self.assertEqual(self.agy(OK, "c-7"), "allow")
        self.assertEqual(self.agy(COMMIT, "c-8"), "allow")


if __name__ == "__main__":
    unittest.main()
