# Brain bridge (Codex)

This machine shares the brain (`~/lack`) and the machine rules (`~/.claude/CLAUDE.md`) with Claude Code. Every general rule is in `~/.claude/CLAUDE.md` and `~/lack/rules/`; this file lists only what differs in Codex. Where they conflict, the rules there win over Codex defaults.

- **Session start:** a hook injects a block headed `## ~/.claude/CLAUDE.md`, then `## Lack session start` (the session summary) and `## MEMORY.md (Lack index)`. **If that block is missing, the Lack hooks did not run** (untrusted or broken). Read `~/.claude/CLAUDE.md`, every file it imports with `@` and `~/lack/MEMORY.md` yourself, tell the owner at once that the Codex hooks are not running, and do not change anything in `~/lack` until they are fixed (`python3 ~/lack/engine/adapters/codex/install.py --check`).
- **Compact startup:** If marked compact, read the full machine file, its `@` imports and `~/lack/MEMORY.md` before acting. Run `sh ~/lack/engine/lack summary` for omitted alerts. For a task starting outside its repo, use `sh ~/lack/engine/lack recall <topic words>` to find the relevant notes and decisions.
- **Skills:** the brain's skills are linked into `~/.codex/skills`. Load the `lack` skill before changing anything in `~/lack`. Skills written for Claude Code may name Claude tools (Read, Edit, Agent, Skill): use your own equivalents.
- **Reading notes:** when you read `~/lack/notes/<area>.md` with `cat`, `sed`, `head` or similar, the hook shows that area's decisions. If you read it another way, run `sh ~/lack/engine/lack decisions <area>`. Follow active decisions and never re-propose rejected ones.
- **Repo maps:** Codex loads `AGENTS.md`, not `CLAUDE.md`. When you enter a repo, read its root `CLAUDE.md` (and the `AGENTS.md` it imports) yourself, and update it in the same commit when connections or gotchas change.
- **Brain writes:** edit brain files with `apply_patch`. The hook lints each one, and the stop hook commits and pushes the brain.
- **Subagents and delegation:** do not start Claude, Antigravity or another Codex from here unless the owner asks for it.
