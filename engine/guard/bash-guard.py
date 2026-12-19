"""Retired. Lack no longer checks shell commands (the bash guard was removed).

An older engine wired a fail-closed wrapper into PreToolUse that blocks every command when this file is missing.
This stub keeps such a leftover entry harmless (it allows everything) until `lack setup --apply` removes it.
It can be deleted once every machine has run the slim engine's setup."""
import sys

try:
    sys.stdin.buffer.read()          # drain the hook payload so the caller never sees a broken pipe
except Exception:  # noqa: BLE001
    pass
sys.exit(0)
# bash-guard: end of file
