# Brain bridge (Antigravity)

This machine shares the brain (`~/lack`) and the machine rules (`~/.claude/CLAUDE.md`) with Claude Code. Only what differs in Antigravity is listed here; every general rule is in `~/.claude/CLAUDE.md` and `~/lack/rules/`.

- **SessionStart injection:** the hook injects `~/.claude/CLAUDE.md` (with its `@` imports, which bring in `~/lack/rules/`), the engine's session summary and `~/lack/MEMORY.md`. Read them directly if they are missing. Load the `lack` skill before changing anything in `~/lack`.
- **Compact index and recall:** with `compact_index` on, `MEMORY.md` lists note names without descriptions. Before working in an area or starting outside its repo, run `sh ~/lack/engine/lack recall <topic words>` to find the relevant notes and decisions.
- **Reading notes:** when you read `~/lack/notes/<area>.md`, the hook queues that area's decisions for your next model call. If you need them immediately or read the note another way, run `sh ~/lack/engine/lack decisions <area>`. Follow active decisions and never re-propose rejected ones.
- **Repo `CLAUDE.md` is not auto-loaded:** when entering a repo, read its root `CLAUDE.md` (and any `@AGENTS.md`) yourself, and update it in the same commit when connections or gotchas change.
- **Shell and guard:** `PreToolUse` runs the bash guard (`~/lack/engine/guard/bash-guard.py`); npm/pnpm/yarn/bun `publish`, `unpublish` and `deprecate` are hard-denied. In shared-server mode the guard also blocks test runners without a worker limit: prefix `vitest`, `turbo run test`, `pnpm test` or `npm test` with `VITEST_MAX_WORKERS=1` (or `--maxWorkers=1`).
- **Subagents:** use the default `Model: "inherit"` in `invoke_subagent` unless the owner specifies otherwise.
- **Hooks:** `PostToolUse` reports each write and read to the engine (parallel-session trace, lint of brain edits); what it finds arrives on your next model call. `Stop` runs `lack sync`, which commits the brain files this session wrote: finish each brain file in one write. Antigravity has no `PreCompact` or `SessionEnd` hook, so persist key decisions to the brain during long sessions.
