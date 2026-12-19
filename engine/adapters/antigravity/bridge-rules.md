# Brain bridge (Antigravity)

This machine shares the brain (`~/lack`) and the machine rules (`~/.claude/CLAUDE.md`) with Claude Code. Only what differs in Antigravity is listed here; every general rule is in `~/.claude/CLAUDE.md` and `~/lack/rules/`.

- **SessionStart injection:** the hook injects `~/.claude/CLAUDE.md` (with its `@` imports, which bring in `~/lack/rules/`), the engine's session summary and `~/lack/MEMORY.md`. Read them directly if they are missing. Load the `lack` skill before changing anything in `~/lack`.
- **Compact index and recall:** with `compact_index` on, `MEMORY.md` lists note names without descriptions. Before working in an area or starting outside its repo, run `sh ~/lack/engine/lack recall <topic words>` to find the relevant notes and decisions.
- **Reading notes:** when you read `~/lack/notes/<area>.md`, the hook queues that area's decisions for your next model call. If you need them immediately or read the note another way, run `sh ~/lack/engine/lack decisions <area>`. Follow active decisions and never re-propose rejected ones.
- **Repo `CLAUDE.md` is not auto-loaded:** when entering a repo, read its root `CLAUDE.md` (and any `@AGENTS.md`) yourself, and update it in the same commit when connections or gotchas change.
- **Subagents:** use the default `Model: "inherit"` in `invoke_subagent` unless the owner specifies otherwise.
- **Hooks:** `PostToolUse` reports each brain write and read to the engine (lint of brain edits, an area's decisions); what it finds arrives on your next model call. `Stop` runs `lack sync`, which commits and pushes the brain. Antigravity has no `PreCompact` or `SessionEnd` hook, so persist key decisions to the brain during long sessions.
