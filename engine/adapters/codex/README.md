# Lack adapter for OpenAI Codex CLI

Connects Codex to the same brain as Claude Code. Codex sends Claude Code-shaped hook
payloads, so one script (`hooks/codex-hook.py <Event>`) covers every event and calls the engine in the brain
this directory belongs to (`engine/lack hook <event> --normalized`).

| Codex hook | What it does |
|---|---|
| SessionStart | Prints `~/.claude/CLAUDE.md` (`@path` imports expanded), the engine's session-start context, then `MEMORY.md` as it is on disk afterwards. Codex adds plain stdout to the context. |
| PostToolUse (`Bash`, `apply_patch`) | `apply_patch` becomes one Write event per file. The engine handles shell reads in the same Bash event for all three adapters. |
| Stop | Sync: commit and push the brain. |
| PreCompact | As in Claude Code. |
| UserPromptSubmit | Recall on what the user typed: note names and their closest decisions as `additionalContext`, once per note and session. A subagent's prompt (`agent_id` set) is skipped. |

The installer sets Codex's `additionalContextLimit` for SessionStart to 4096 tokens. Codex displays a preview
and a path to the full output when it exceeds that limit. The adapter sends the complete rules and index after
the engine runs so they reflect any changes from startup sync.

The shell read detector handles literal directory changes, quoted paths and simple brace lists like
`notes/{one,two}.md`. For other expansions, pipelines with subshells or scripts, explicitly run
`lack decisions AREA`.

Sessions are named `codex_<session_id>`.

## Install

```sh
python3 ~/lack/engine/adapters/codex/install.py           # writes, trusts, links; idempotent
python3 ~/lack/engine/adapters/codex/install.py --check   # changes nothing; exit 1 on any gap
```

It writes `$CODEX_HOME/hooks.json` (other hooks in it stay), links `$CODEX_HOME/AGENTS.md` to `bridge-rules.md`,
records hook trust in `$CODEX_HOME/config.toml`, adds `$CODEX_HOME/skills` to `skills_links` in
`.local/config.json` and runs `lack skills`. Restart running Codex processes (the TUI, `codex app-server`,
`codex remote-control`) to load the hooks.

**Trust:** Codex runs a hook only while the hash of its definition is stored under
`[hooks.state]`. Untrusted hooks are skipped without a warning. Editing the script does not
change the hash. Run `install.py` again when `install.py --check` reports a changed hook definition.
`bridge-rules.md` tells the agent what to do when the session-start block is missing.

## Differences from Claude Code

- Repo `CLAUDE.md` files are not auto-loaded (Codex reads `AGENTS.md`); the bridge rules say to read them.
- The engine's `.local` and the brain's git remote are reached from the hook process, outside the Codex sandbox.

## Verified (codex-cli 0.177.3, 2026-12-12, `codex exec`)

Payload shapes; plain-stdout SessionStart context; PostToolUse `additionalContext`; exit 2 continues Stop; untrusted hooks are skipped silently; the trust hash ignores script content;
a symlinked `AGENTS.md` and symlinked skills load. Not verified: interactive TUI and app-server (remote control) sessions.
UserPromptSubmit (2026-12-20): the input and output shapes come from the schema inside the codex-cli 0.177.3 binary (`prompt`, `session_id`, `cwd`, optional `agent_id`; `hookSpecificOutput.additionalContext`), not from a live run.
