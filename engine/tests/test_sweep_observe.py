"""The lack-sweep observer never prints secret-looking values (its own self-test, plus one stream end to end)."""
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

OBSERVE = Path(__file__).resolve().parent.parent.parent / "skills" / "lack-sweep" / "observe.py"


@unittest.skipUnless(OBSERVE.is_file(), "skills/lack-sweep/observe.py not present")
class ObserveRedacts(unittest.TestCase):
    def run_observe(self, *args):
        return subprocess.run([sys.executable, "-I", str(OBSERVE), *args], capture_output=True, text=True, timeout=30)

    def test_self_test_passes(self):
        res = self.run_observe("--self-test")
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)

    def test_stream_output_is_redacted(self):
        events = [
            {"type": "assistant", "message": {"content": [
                {"type": "tool_use", "name": "Bash",
                 "input": {"command": "curl -H 'Authorization: Bearer Abc123Def456Ghi789' https://x.test"}},
                {"type": "tool_use", "name": "Bash", "input": {"command": "ls -la src"}}]}},
            {"type": "user", "message": {"content": [
                {"type": "tool_result", "is_error": True, "content": "API_TOKEN=leakedvalue1 rejected"}]}},
            {"type": "result", "num_turns": 3, "duration_ms": 2000, "total_cost_usd": 0.5,
             "usage": {"input_tokens": 42}, "result": "Done. The key is sk-" + "ant-api03-" + "Z" * 24 + "."},
        ]
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "stream.jsonl"
            p.write_text("\n".join(json.dumps(e) for e in events) + "\n", encoding="utf-8")
            res = self.run_observe(str(p))
        self.assertEqual(res.returncode, 0, res.stderr)
        for secret in ("Abc123Def456Ghi789", "leakedvalue1", "ant-api03"):
            self.assertNotIn(secret, res.stdout)
        self.assertIn("ls -la src", res.stdout)
        self.assertIn('"input_tokens": 42', res.stdout)
        self.assertIn("[REDACTED]", res.stdout)

    def test_structured_and_long_values_are_redacted_before_they_are_cut(self):
        long_pw = "Pw" + "x7" * 120
        events = [
            {"type": "assistant", "message": {"content": [
                {"type": "tool_use", "name": "Login", "input": {"user": "demo", "password": long_pw}},
                {"type": "tool_use", "name": "Task", "input": {"prompt": "use SESSION_TOKEN='" + "k9" * 60 + "'"}}]}},
            {"type": "user", "message": {"content": [
                {"type": "tool_result", "is_error": True, "content": {"error": "denied", "db_password": "Zq" + "81lm"}}]}},
        ]
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "stream.jsonl"
            p.write_text("\n".join(json.dumps(e) for e in events) + "\n", encoding="utf-8")
            res = self.run_observe(str(p))
        self.assertEqual(res.returncode, 0, res.stderr)
        for secret in ("x7x7x7", "k9k9k9", "Zq81lm"):
            self.assertNotIn(secret, res.stdout)
        self.assertIn('"user": "demo"', res.stdout)
        self.assertIn('"error": "denied"', res.stdout)

if __name__ == "__main__":
    unittest.main()
