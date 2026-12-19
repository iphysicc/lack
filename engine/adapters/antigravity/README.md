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

Works for the `agy` CLI and Antigravity alike (both read `~/.gemini/config/plugins`).

```sh
python3 ~/lack/engine/adapters/antigravity/install.py           # links, enables, links skills; idempotent
python3 ~/lack/engine/adapters/antigravity/install.py --check   # changes nothing; exit 1 on any gap
```

It links `plugin.json`, `hooks.json`, `hooks/` and `rules/AGENTS.md` (the brain never carries a file named
AGENTS.md, so the rules file has another name here) into `~/.gemini/config/plugins/lack`, adds
`~/.gemini/config/skills` to `skills_links` in `.local/config.json`, runs `lack skills`, and only then sets
`plugins.lack.enabled` in `~/.gemini/config/config.json`. `recovery-url` (the clone the guard still allows when the
brain is gone; without it the guard denies every command while the brain is missing) is written only when the brain's
origin is a credential-free `https://github.com/owner/repo`; any other remote is reported and nothing is written.

Safe by construction: an unreadable or invalid config file, a wrong field type, or a file or link that is not ours
is reported with its path and nothing is changed or enabled. `--check` exits 0 only when the links resolve into this
brain, the skill link resolves to this brain's `skills/lack`, `recovery-url` matches and the plugin is enabled.
Check with `agy plugin list`.

## Differences from Claude Code

- No PreCompact or SessionEnd hooks in Antigravity: persist decisions to the brain during long sessions. The
  session-end memory-debt note and the pre-compact reminder never run here.
- Repo `CLAUDE.md` files are not auto-loaded: read them when entering a repo.
- Hook output is queued and shown on the next model call, not at the tool call itself.
- A guard "ask" (approval gates, brain merges, force push, destructive SQL or rm) is a deny here, not
  `force_ask`: under `agy -p` with the Turbo preset `force_ask` lets the command run (agy 1.5.30). The owner runs
  such a command himself.

- In `agy -p` with the Turbo permission preset, a guard "ask" (`force_ask`) is not stopped: the command runs. Hard
  denies (for example `npm unpublish`) are blocked.

## Verified (agy 1.5.30, 2026-12-12, `agy -p`)

Session-start injection (the model sees the index), a guard deny reaching the model, the plugin passing `agy plugin validate`.

## Not verified live

- Verified in a headless run on 2026-11-30: session-start injection, allow and deny from the guard, read logging (the read tool is `read_file`).
- That SessionStart's payload carries `conversationId` and `cwd` (the old bridge ignored it; without an id the session is `agy_default`).
- That the PostToolUse payload is sent for failed tool calls, and the `continuationActive` flag on Stop.
- Field names and output shapes come from an earlier bridge that worked; interactive (not headless) sessions are not verified.
