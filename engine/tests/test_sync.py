import subprocess
import tempfile
import unittest
from pathlib import Path

from lacklib import core, sync
from tests.test_hooks import note_text


def git(path, *args):
    return subprocess.run(["git", "-C", str(path), *args], check=True, capture_output=True, text=True).stdout


def clone(origin, dest):
    subprocess.run(["git", "clone", "-q", str(origin), str(dest)], check=True, capture_output=True)
    git(dest, "config", "user.name", "t")
    git(dest, "config", "user.email", "t@t")


class SyncTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name).resolve()
        self.origin = self.tmp / "origin.git"
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(self.origin)], check=True, capture_output=True)
        seed = self.tmp / "seed"
        clone(self.origin, seed)
        git(seed, "checkout", "-q", "-b", "main")
        (seed / ".gitignore").write_text(".local/\nMEMORY.md\n", encoding="utf-8")
        git(seed, "add", ".gitignore")
        git(seed, "commit", "-q", "-m", "seed")
        git(seed, "push", "-q", "origin", "main")
        self.a = self.machine("a")
        self.b = self.machine("b")

    def machine(self, name):
        root = self.tmp / name
        clone(self.origin, root)
        return core.Brain(root, host=name)

    def write(self, brain, rel, text):
        p = brain.root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")

    def test_every_change_is_committed_pushed_and_merged_elsewhere(self):
        self.write(self.a, "notes/x.md", note_text("x"))
        self.write(self.a, "rules/r.md", note_text("r", typ="feedback"))
        self.write(self.a, "engine/tool.py", "print(1)\n")
        res = sync.sync(self.a)
        self.assertTrue(res.pushed, res.messages)
        self.assertEqual(git(self.a.root, "status", "--porcelain").strip(), "")
        res = sync.sync(self.b)
        self.assertTrue(res.merged, res.messages)
        for rel in ("notes/x.md", "rules/r.md", "engine/tool.py"):
            self.assertTrue((self.b.root / rel).is_file(), rel)

    def test_local_and_index_are_never_committed(self):
        self.write(self.a, "MEMORY.md", "index\n")
        self.write(self.a, ".local/state", "x\n")
        self.write(self.a, "notes/x.md", note_text("x"))
        sync.sync(self.a)
        tracked = git(self.a.root, "ls-files").split()
        self.assertIn("notes/x.md", tracked)
        self.assertNotIn("MEMORY.md", tracked)

    def test_secret_file_stays_uncommitted_and_is_named(self):
        self.write(self.a, "notes/leak.md", note_text("leak") + "key: %s\n" % ("sk-ant-" + "B" * 24))
        self.write(self.a, "notes/ok.md", note_text("ok"))
        res = sync.sync(self.a)
        self.assertIn("notes/leak.md", res.blocked)
        self.assertTrue(any(m.startswith("not committed: notes/leak.md:") for m in res.messages), res.messages)
        self.assertNotIn("sk-ant-", "\n".join(res.messages))
        self.assertIn("notes/leak.md", git(self.a.root, "status", "--porcelain"))
        self.assertIn("notes/ok.md", git(self.a.root, "ls-files"))

    def test_conflict_aborts_the_merge_and_says_where(self):
        self.write(self.a, "notes/x.md", note_text("x", desc="from a"))
        sync.sync(self.a)
        self.write(self.b, "notes/x.md", note_text("x", desc="from b"))
        res = sync.sync(self.b)
        self.assertFalse(res.merged)
        self.assertTrue(any("conflict in notes/x.md" in m for m in res.messages), res.messages)
        self.assertFalse((self.b.root / ".git" / "MERGE_HEAD").exists())
        self.assertIn("from b", (self.b.root / "notes/x.md").read_text(encoding="utf-8"))

    def test_quick_sync_is_silent_offline(self):
        git(self.a.root, "remote", "set-url", "origin", str(self.tmp / "gone.git"))
        self.write(self.a, "notes/x.md", note_text("x"))
        res = sync.sync(self.a, quick=True)
        self.assertTrue(res.committed)
        self.assertEqual(res.messages, [])
        self.assertTrue(any("fetch failed" in m for m in sync.sync(self.a).messages))

    def test_other_branch_is_left_alone(self):
        git(self.a.root, "checkout", "-q", "-b", "side")
        self.write(self.a, "notes/x.md", note_text("x"))
        res = sync.sync(self.a)
        self.assertFalse(res.committed)
        self.assertTrue(res.messages)

    def test_no_git_is_silent(self):
        root = self.tmp / "plain"
        root.mkdir()
        res = sync.sync(core.Brain(root, host="p"))
        self.assertEqual((res.messages, bool(res.committed)), ([], False))


if __name__ == "__main__":
    unittest.main()
