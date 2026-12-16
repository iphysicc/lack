# Lack

A long-term memory and rulebook for your coding agents, kept as plain Markdown in your own private git repo. It's built for Claude Code; Google Antigravity and OpenAI Codex CLI work through adapters. Every agent session starts with your rules and an index of everything it has learned. The agent then writes new decisions, gotchas and project state back as it works. A small engine (Python standard library plus git) lints every write, keeps the index current and syncs the brain between your machines.

The folder is also an Obsidian vault, so you can read it like a wiki.

## What it does that a CLAUDE.md file doesn't

- **Decisions don't come back.** Every decision lives in its own file, active or rejected. When an agent opens a topic's note, it sees that topic's decisions, so an idea you rejected last month isn't pitched again.
- **Sync is gated.** Notes merge between machines on their own. Changes to rules, skills or the engine wait until you approve that exact commit (`lack approve remote <sha>`), so a compromised remote or a confused agent on another machine can't quietly rewrite your agent's instructions. Symlinks, submodules, harness config files (`.claude/`, `CLAUDE.md`, `.mcp.json`) and `.local/` never merge.
- **Bash guard, fail-closed.** A PreToolUse hook asks before irreversible commands: `npm publish`, `git push --force`, `git reset --hard`, recursive `rm` in your project roots, destructive SQL, Docker volume removal and similar. If the guard can't run (file missing, file cut off, no Python), every command is blocked. The only exception is re-cloning your brain. An optional shared-server mode also blocks `pkill`/`killall`, test runners with no worker limit, and heavy jobs when RAM is low.
- **Writes are linted.** Frontmatter, dead `[[links]]`, stale `verified` dates, undated open items, secret-looking lines and invisible characters are all reported to the agent right after it writes.
- **The brain watches itself.** `lack corrections` finds moments in past sessions where you corrected the agent, as candidate rules. `lack usage` shows notes nobody reads. `lack skilltest` runs real sessions to check that a skill loads for the prompts it should. The `lack-sweep` skill ties these into a monthly health check.

## Layout

| Path | What | Sync |
|---|---|---|
| `rules/` | Rules loaded into every session (`lack init` writes a starter set) | gated |
| `skills/<name>/SKILL.md` | Procedures, loaded on demand | gated |
| `engine/` | The `lack` CLI, hooks, bash guard, tests | gated |
| `notes/` | Current state, one note per project or topic | free |
| `decisions/` | One decision or rejected idea per file | free |
| `me/` | You: profile, preferences, taste | free |
| `machines/<host>/` | Notes that belong to one machine | free |
| `open.md` | Items waiting on you, `- YYYY-MM-DD [@host] text` (the optional `@host` shows it on that machine only) | free |
| `MEMORY.md` | Generated index | not tracked |
| `.local/` | Machine state and config | not tracked |

## Install

Needs git, Python 3.8+ and `timeout` (GNU coreutils). CI runs Linux (Python 3.10, 3.13) and Windows under Git Bash (3.12). macOS should work with `brew install coreutils` but is not tested yet.

> **Your brain must be a private repository.** The engine commits and pushes your notes on its own. A GitHub fork of this repo is always public, so do not fork it. `lack init` refuses to run against a public origin.

1. On GitHub, click **Use this template**, choose **Private**, and clone your copy to `~/lack`:
   ```sh
   git clone https://github.com/<you>/<your-brain> ~/lack
   ```
2. Personalise it:
   ```sh
   sh ~/lack/engine/lack init
   ```
   It asks for your name, the assistant's name (default `Lack`) and the language replies should use. It then writes `rules/core.md`, `rules/working.md`, `me/profile.md` and `open.md`. Non-interactive: `--owner NAME --assistant NAME --language LANG [--english-brain yes|no]`.
3. Wire it into Claude Code:
   ```sh
   sh ~/lack/engine/lack setup --apply
   sh ~/lack/engine/lack skills
   sh ~/lack/engine/lack setup --check
   ```
   `setup --apply` backs up `~/.claude/settings.json` and `~/.claude/CLAUDE.md`, then merges in the hooks and the `@` imports for your rules. Every other setting is kept. Before writing anything it runs the guard on two probe commands and stops if the guard wouldn't work on this machine. When `~/.local/bin` or `~/bin` is already on your PATH, it also installs a small `lack` command there, so the commands the engine's messages name (`lack sync`, `lack approve remote <sha>`) run as written; an existing `lack` file it didn't write is left alone. `lack setup --revert` restores both files exactly and removes that command. `lack setup` on its own prints the fragment if you'd rather merge it by hand.
4. Push what `init` committed: `sh ~/lack/engine/lack sync`. Start a new session. The guard is live if `lack-guard-probe` is blocked and `echo ok` passes.

On a second machine, clone the same private repo to `~/lack` and run steps 3 and 4. Skip `init`: your rules are already in the repo.

### Try it without touching your settings

```sh
sh ~/lack/engine/lack setup --print > /tmp/lack-settings.json
claude --setting-sources project,local --settings /tmp/lack-settings.json --append-system-prompt-file ~/lack/rules/core.md
```

The hooks still run as your user: session start installs the brain's skills into `~/.claude/skills/`, overwriting any skill there with the same name.

## Machine config (`.local/config.json`, never synced)

Set `"compact_index": true` in `.local/config.json` to list note names on startup and load
descriptions through recall only. Global decisions and rejections stay visible. Run `lack index`
after switching. Full checks scan other notes, skills, rules and active decisions for retired
phrases. The owning note can describe its own retirement. For obsolete statements anywhere,
set `"obsolete_claims": {"store": ["store is still in test mode"]}` locally. Matches are literal,
case-insensitive review hints and never rewrite memory.

`lack recall` uses the current repository when called without words. An explicit question must match
the topic, even inside a repository. English and Turkish terms, current decisions and local aliases
help rank the results. An absolute path or a path starting with `~/` takes precedence over a repository
basename.

To find current decisions by their recorded date, try `lack recall yesterday billing` or
`lack recall "dünkü ödeme kararları"`. You can use today, yesterday, a number of days ago,
last week (Monday through Sunday) or one ISO date. Relative dates use the machine's calendar.
When the date is unclear or no matching decision exists, suggested notes are leads only.
This search never uses chat logs or treats a file edit as a decision.

Example config entries

```json
{
  "recall_repos": {"~/mobile/client": "mobile", "~/web/client": "website"},
  "recall_aliases": {"mobile": ["android app", "telefon uygulaması"]}
}
```

Keep private examples in `.local/recall-cases.json`. Run `lack recall --test` to check the first
result for each example and every exact note name. Use a null expectation for an unrelated query.
Invalid or missing examples and mismatched results produce a nonzero exit status.

```json
[
  {"query": "android app", "expect": "mobile"},
  {"repo": "~/mobile/client", "expect": "mobile"},
  {"query": "unrelated noise", "expect": null}
]
```

| Key | Meaning |
|---|---|
| `english_only` | Lint non-English letters outside quotes (default `true`; models read English best). `lack init` sets it. |
| `allowed_words` | Words the English-only lint skips, such as names (`lack init` adds non-ASCII owner and assistant names). |
| `upstream_check`, `upstream` | Daily check for engine updates (default on) and the repo it checks (default this one). |
| `correction_phrases` | Extra phrases for `lack corrections`, in any language, e.g. `["nein", "falsch"]`. |
| `repos` | Repos whose recent commits appear in the session-start summary, and whose repo map `lack check` measures. |
| `repo_map_max_bytes` | Size limit for a configured repo's `CLAUDE.md` (else `AGENTS.md`) plus the files it imports with `@path` lines; `lack check` reports a larger map as `repo-map-size` (default 18432). |
| `monitor_file`, `monitor_silent` | A status file the summary shows (for example from your own server monitor). |
| `check_paths`, `path_ignore` | Have `lack check` report `~/` paths in notes that no longer exist. |
| `skills_target`, `skills_link_dir`, `skills_link_exclude`, `skills_links` | Where `lack skills` installs the brain's skills; `skills_links` is a list of `{"dir": ..., "exclude": [...]}`, one per extra harness (Codex). |

Guard files, also in `.local/`:
- `guard-protected`: roots where recursive `rm` asks first, one per line (`~` allowed, `#` comments). Without this file the defaults are `~/projects ~/code ~/src ~/dev ~/work ~/repos`. `~/lack` is always protected.
- `guard-shared-server`: if this file exists (it can be empty), shared-server mode is on.

## Commands

`sh ~/lack/engine/lack --help` lists them all: `init`, `update`, `check`, `index`, `sync`, `approve`, `review`, `recall`, `decisions`, `summary`, `usage`, `skills`, `setup`, `corrections`, `skilltest`, `hook`.

## Updating the engine

Once a day, the session-start summary checks this repo for a newer engine. When there is one, the agent tells you. Nothing is applied on its own: the engine is what guards your machine, so a change to it waits for your yes.

```sh
sh ~/lack/engine/lack update                 # what would change (engine/, skills/lack, skills/lack-sweep)
sh ~/lack/engine/lack update --apply <sha>   # after you have seen the diff; the bash guard asks you first
sh ~/lack/engine/lack update --skip <sha>    # stop mentioning this version
```

Your rules, notes and other skills are never touched. After applying, run `lack setup --check` and `lack skills`. Your other machines will then ask you to approve the engine change, as with any gated change. To turn the daily check off, set `"upstream_check": false` in `.local/config.json`.

## Antigravity

`engine/adapters/antigravity/` is a plugin that puts Antigravity behind the same guard and hooks. It's experimental; its README covers install steps and what hasn't been verified.

## Codex

`engine/adapters/codex/` puts Codex CLI behind the same guard and hooks, gives it your rules and index at session start, and links your skills into it. Run `python3 ~/lack/engine/adapters/codex/install.py` once (and again whenever the adapter's hooks change); its README covers what differs from Claude Code.

## Tests

```sh
python3 -m unittest discover -s engine/tests -t engine
python3 engine/guard/bash-guard-test.py
```

CI runs both on Linux and on Windows under Git Bash.

## License

MIT
