# Lack adapter for OpenAI Codex CLI

Puts Codex under the same bash guard and the same brain as Claude Code. Codex sends Claude Code-shaped hook
payloads, so one script (`hooks/codex-hook.py <Event>`) covers every event and calls the engine in the brain
this directory belongs to (`engine/lack hook <event> --normalized`, or `engine/guard/bash-guard.py`).

| Codex hook | What it does |
|---|---|
| SessionStart | Prints `~/.claude/CLAUDE.md` (`@path` imports expanded), the engine's session-start context, then `MEMORY.md` as it is on disk afterwards. Codex adds plain stdout to the context. |
| PreToolUse (`Bash`) | Runs the bash guard. Exits 0 only when the guard ran and printed nothing; everything else is exit 2 (block). An "ask" also blocks: Codex runs an "ask" without prompting. |
| PostToolUse (`Bash`, `apply_patch`) | `apply_patch` becomes one Write event per file in the patch; `Bash` is a Bash event, plus a Read event for each brain Markdown file a `cat`/`sed`/`head`/... names (Codex has no Read tool). |
| Stop | Quick sync. A blocked file this session wrote continues the turn once (exit 2). |
| PreCompact, SessionEnd | As in Claude Code. |

When startup exceeds 7200 UTF-8 bytes the adapter emits a bounded overview and explicit instructions to
read the full rules, index and summary. Small sessions keep the full text. The shell read detector handles
literal directory changes and quoted paths. For expansions, pipelines with subshells or scripts, explicitly
run `lack decisions AREA`.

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

**Trust:** Codex runs a hook only while the hash of its definition (command, matcher, timeout) is stored under
`[hooks.state]`. Untrusted hooks are skipped without a warning, guard included. Editing the script does not
change the hash; editing a hook in `hooks.json` does, so run `install.py` again after an engine update that
changes `EVENTS` or `command()`. `bridge-rules.md` tells the agent what to do when the session-start block is missing.

## Differences from Claude Code

- File edits (`apply_patch`) are not guarded, as Claude Code's Write/Edit are not.
- Repo `CLAUDE.md` files are not auto-loaded (Codex reads `AGENTS.md`); the bridge rules say to read them.
- The engine's `.local` and the brain's git remote are reached from the hook process, outside the Codex sandbox.

## Verified (codex-cli 0.177.3, 2026-12-12, `codex exec`)

Payload shapes; plain-stdout SessionStart context; PostToolUse `additionalContext`; exit 2 blocks PreToolUse and
continues Stop; "ask" is not a block; untrusted hooks are skipped silently; the trust hash ignores script content;
a symlinked `AGENTS.md` and symlinked skills load. Not verified: interactive TUI and app-server (remote control) sessions.
