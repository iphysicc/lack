# Lack plugin for Google Antigravity (experimental)

Puts Antigravity under the same bash guard and the same brain as Claude Code. Every hook calls the engine in the
brain this directory belongs to (`engine/lack hook <event> --normalized`, or `engine/guard/bash-guard.py` for shell commands).

| Antigravity hook | What it does |
|---|---|
| SessionStart | Injects `~/.claude/CLAUDE.md` (`@path` imports expanded), the engine's session-start context, then `MEMORY.md` as it is on disk afterwards. |
| PreToolUse (`run_command`) | Runs the bash guard. Fails closed: anything except "the guard ran and said clean" is a deny. |
| PostToolUse (`write_file`, `edit_file`, `run_command`, `view_file`) | Sends a `post-tool` event (Write, Edit, Bash, Read); the engine's findings are queued for the next PreInvocation. |
| PreInvocation | Flushes the queued alerts into the model call. |
| Stop | Quick sync. A blocked file continues the turn once with the engine's message; other output is queued. |

## Install

```sh
mkdir -p ~/.gemini/config/plugins/lack/skills ~/.gemini/config/plugins/lack/rules
for x in plugin.json hooks.json hooks; do ln -sfn ~/lack/engine/adapters/antigravity/$x ~/.gemini/config/plugins/lack/$x; done
# the brain never carries a file named AGENTS.md (sync refuses it), so the rules file has another name here
ln -sfn ~/lack/engine/adapters/antigravity/bridge-rules.md ~/.gemini/config/plugins/lack/rules/AGENTS.md
# the clone the guard still allows when the brain is gone (your brain's own private repo)
git -C ~/lack remote get-url origin > ~/.gemini/config/plugins/lack/recovery-url
# then enable "lack" under "plugins" in ~/.gemini/config/config.json,
# set skills_link_dir (and skills_link_exclude) in ~/lack/.local/config.json, and run: lack skills
```

The brain root is found from this directory's real location (four levels up), or from `LACK_HOME`. If you copy the
directory instead of symlinking it, set `LACK_HOME`; without it the plugin falls back to `~/lack`.
Without `recovery-url` the guard denies every command while the brain is missing, including the clone that would restore it.

## Differences from Claude Code

- No PreCompact or SessionEnd hooks in Antigravity: persist decisions to the brain during long sessions. The
  session-end memory-debt note and the pre-compact reminder never run here.
- Repo `CLAUDE.md` files are not auto-loaded: read them when entering a repo.
- Hook output is queued and shown on the next model call, not at the tool call itself.
- A guard "ask" (approval gates, brain merges, force push, destructive SQL or rm) is a deny here, not
  `force_ask`: under `agy -p` with the Turbo preset `force_ask` lets the command run (agy 1.5.30). The owner runs
  such a command himself.

## Not verified live

- Verified in a headless run on 2026-11-30: session-start injection, allow and deny from the guard, read logging (the read tool is `read_file`).
- That SessionStart's payload carries `conversationId` and `cwd` (the old bridge ignored it; without an id the session is `agy_default`).
- That the PostToolUse payload is sent for failed tool calls, and the `continuationActive` flag on Stop.
- Field names and output shapes come from an earlier bridge that worked; interactive (not headless) sessions are not verified.
