# Lack

A long-term memory and rulebook for your coding agents, kept as plain Markdown in your own private git repo. It's built for Claude Code; Google Antigravity and OpenAI Codex CLI work through adapters. Every agent session starts with your rules and an index of everything it has learned. The agent then writes new decisions, gotchas and project state back as it works. A small engine (Python standard library plus git) lints every write, keeps the index current and syncs the brain between your machines. It is a memory, not a process: it does not gate commands, assign workflows or police your agent.

The folder is also an Obsidian vault, so you can read it like a wiki.

## What it does that a CLAUDE.md file doesn't

- **Decisions don't come back.** Every decision lives in its own file, active or rejected. When an agent opens a topic's note, it sees that topic's decisions, so an idea you rejected last month isn't pitched again. A rejection the agent recorded on its own is shown as `REJECTED by agent`, so it is never mistaken for yours.
- **Your message finds the note.** When you type a message, the engine runs recall on it and adds the matching note names and their closest decisions (pointers of at most 850 characters, never note text; once per note and session; nothing when nothing matches). Turn it off with `"prompt_recall": false` in `.local/config.json`.
- **Plain git sync.** When a session ends, every changed brain file is committed, `origin/main` is merged and the result is pushed. A conflict aborts the merge and names the files. A file with a secret-looking line, a conflict marker or invisible characters is never committed until it is cleaned.
- **Writes are linted.** Frontmatter, dead `[[links]]`, stale `verified` dates, undated open items, secret-looking lines and invisible characters are all reported to the agent right after it writes.
- **Corrections become rules.** `lack corrections` finds moments in past sessions where you corrected the agent, as candidate rules.

## Layout

| Path | What | Git |
|---|---|---|
| `rules/` | Rules loaded into every session (`lack init` writes a starter set) | synced |
| `skills/<name>/SKILL.md` | Procedures, loaded on demand | synced |
| `engine/` | The `lack` CLI, hooks, adapters, tests | synced |
| `notes/` | Current state, one note per project or topic | synced |
| `decisions/` | One decision or rejected idea per file | synced |
| `me/` | You: profile, preferences, taste | synced |
| `machines/<host>/` | Notes that belong to one machine | synced |
| `open.md` | Items waiting on you, `- YYYY-MM-DD [@host] text` (the optional `@host` shows it on that machine only) | synced |
| `MEMORY.md` | Generated index | not tracked |
| `.local/` | Machine state and config | not tracked |

## Install

Needs git and Python 3.8+. CI runs Linux (Python 3.10, 3.13) and Windows under Git Bash (3.12, 3.14). macOS should work but is not tested yet.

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
   `setup --apply` backs up `~/.claude/settings.json` and `~/.claude/CLAUDE.md`, then merges in the hooks and the `@` imports for your rules. Every other setting is kept, and hooks an older Lack engine wrote (the bash guard, the session-end hook) are removed. When `~/.local/bin` or `~/bin` is already on your PATH, it also installs a small `lack` command there, so the commands the engine's messages name (`lack sync`, `lack recall`) run as written; an existing `lack` file it didn't write is left alone. `lack setup --revert` restores both files exactly and removes that command. `lack setup` on its own prints the fragment if you'd rather merge it by hand.
4. Push what `init` committed: `sh ~/lack/engine/lack sync`. Start a new session: it opens with a short summary and the index.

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
the topic, even inside a repository. Note names, descriptions and aliases rank first; after them the text
of notes, decisions, skills, `me/`, this machine's notes and its open items is searched section by section. A section
counts when it shares two uncommon words with the question or holds an exact identifier such as `CVE-2026-1234`
or `hooks.py`. The result points to it as `notes/<name>.md  § <heading>` and never quotes it. English and Turkish terms,
current decisions and local aliases help rank the results. An absolute path or a path starting with `~/` takes precedence over a repository
basename.

`lack recall --misses` shows where recall may fall short, from the session traces the hooks already keep:
notes read without a pointer to them first, notes pointed at but not read, and notes not read at all. It only
reads, records no prompt text, and covers a short window because old traces are removed.

A subagent starts with only the prompt it is given, not with the recall pointers. `lack brief <area>` (or
`lack brief --for "<task text>"`) prints an area's active and rejected decisions, plus the global ones, as a short
pack to paste into that prompt. It never includes note text.

In Claude Code the hooks also do this on their own: when the task of a subagent names an area, the subagent starts with
a pack of at most about 4000 characters. Only area names are kept between the two hooks, never the task text. Turn it off
with `"subagent_brief": false` in `.local/config.json`.

To find current decisions by their recorded date, try `lack recall yesterday billing` or
`lack recall "dünkü ödeme kararları"`. You can use today, yesterday, a number of days ago,
last week (Monday through Sunday) or one ISO date. Relative dates use the machine's calendar.
When the date is unclear or no matching decision exists, suggested notes are leads only.
This search never uses chat logs or treats a file edit as a decision.

Example config entries

```json
{
  "recall_repos": {"~/mobile/client": "mobile", "~/web/client": "website"},
  "recall_aliases": {"mobile": ["android app", "telefon uygulaması"]},
  "recall_words": {"defter": "ledger", "provider": "upstreams"}
}
```

`recall_words` adds single words to the built-in vocabulary: the word on the left counts as the word
on the right, also in its inflected forms, so a term your notes spell differently still finds them.

Keep private examples in `.local/recall-cases.json`. Run `lack recall --test` to check the first
result for each example and every exact note name. Use a null expectation for an unrelated query.
Invalid or missing examples and mismatched results produce a nonzero exit status. Examples you never tuned on
can go in `.local/recall-holdout.json`: they are reported as hit@1 and hit@3 and never change the exit status.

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
| `correction_phrases` | Extra phrases for `lack corrections`, in any language, e.g. `["nein", "falsch"]`. One phrase is enough to list a message; the built-in English and Turkish signals have to add up. |
| `repos` | Repos whose recent commits appear in the session-start summary, and whose repo map `lack check` measures. |
| `repo_map_max_bytes` | Size limit for a configured repo's `CLAUDE.md` (else `AGENTS.md`) plus the files it imports with `@path` lines; `lack check` reports a larger map as `repo-map-size` (default 18432). |
| `monitor_file`, `monitor_silent` | A status file the summary shows (for example from your own server monitor). |
| `check_paths`, `path_ignore` | Have `lack check` report `~/` paths in notes that no longer exist. |
| `skills_target`, `skills_link_dir`, `skills_link_exclude`, `skills_links` | Where `lack skills` installs the brain's skills; `skills_links` is a list of `{"dir": ..., "exclude": [...]}`, one per extra harness (Codex). |

## Commands

`sh ~/lack/engine/lack --help` lists them all: `init`, `update`, `check`, `index`, `sync`, `recall`, `decisions`, `summary`, `skills`, `setup`, `corrections`, `hook`.

Every hook run is timed in `.local/hook-log.tsv` (machine-local, never synced; no message text or paths). `lack setup --check` also reports slow, failed and killed hooks over the last 7 days; these are warnings, so the exit code still only reflects the wiring. When a hook was killed or failed in the last 24 hours, the session summary says so once a day.

## Updating the engine

Once a day, the session-start summary checks this repo for a newer engine. When there is one, the agent tells you. Nothing is applied on its own: the engine runs as hooks on your machine, so a change to it waits for your yes.

```sh
sh ~/lack/engine/lack update                 # what would change (engine/, skills/lack)
sh ~/lack/engine/lack update --apply <sha>   # after you have seen the diff
sh ~/lack/engine/lack update --skip <sha>    # stop mentioning this version
```

Your rules, notes and other skills are never touched. After applying, run `lack setup --apply` and `lack skills`. Your other machines receive the new engine with their next sync; run `lack setup --apply` there too. To turn the daily check off, set `"upstream_check": false` in `.local/config.json`.

**Coming from an engine with gates (before the slim engine):** apply the update on one machine with `lack update --apply <sha>`. Each other machine still runs the old engine, which holds the incoming engine change until you run `lack approve remote <sha>` there once; after that, run `lack setup --apply` (and the Codex `install.py`, if you use it) on that machine to drop the old guard hooks. Until then `engine/guard/bash-guard.py` is an allow-all stub, so a leftover guard entry never blocks a command; the session summary reminds you while one is left.

## Antigravity

`engine/adapters/antigravity/` is a plugin that gives Antigravity the same hooks: rules and index at start, lint after writes, sync at the end. It's experimental; its README covers install steps and what hasn't been verified.

## Codex

`engine/adapters/codex/` gives Codex CLI the same hooks, your rules and index at session start, and links your skills into it. Run `python3 ~/lack/engine/adapters/codex/install.py` once (and again whenever the adapter's hooks change); its README covers what differs from Claude Code.

## Tests

```sh
python3 -m unittest discover -s engine/tests -t engine
```

CI runs them on Linux and on Windows under Git Bash.

## License

MIT
