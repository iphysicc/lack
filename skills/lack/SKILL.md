---
name: lack
description: "How to read and write the brain (~/lack): where each kind of fact goes, the save filter, note and decision format, sync and approval gates. Load before any brain or skill edit."
---

# Writing to the brain (`~/lack`)

The engine (`sh ~/lack/engine/lack <command>`, below just `lack`; `lack setup --apply` installs that short command when a personal bin directory is on PATH) lints every edit, regenerates the index and commits your files. This skill covers what it cannot check: what deserves saving and where it goes.

## Where a fact goes (one place only)
| Kind | Place | Loaded |
|---|---|---|
| How the assistant behaves on every machine | `rules/*.md` | every session; the owner reviews each change |
| Physics of one machine (RAM, deploy style, git hygiene) | `machines/<host>/*.md` (that machine's `~/.claude/CLAUDE.md` changes only after the owner's explicit yes) | index on that machine |
| A repeatable procedure with commands | `skills/<name>/SKILL.md` | on demand |
| Current state of a product or infra topic | `notes/<area>.md`, one per area | via the index |
| A decision or a rejected idea | `decisions/YYYY-MM-DD-slug.md`, one per file | shown when its area's note is read |
| The owner: profile, taste, preferences | `me/*.md` | via the index |
| Something waiting on the owner | `open.md`, `- YYYY-MM-DD [@host] text`; one short first sentence (the summary shows only it); `@host` for one machine | session summary |
| Facts about one machine | `machines/<host>/*.md` | index on that machine only |
| How code in one repo connects | `<repo>/CLAUDE.md` | in that repo |

Never state the same fact in two places; link with `[[name]]` instead.

## Save filter (in order)
1. **Does it change what a future session does?** Decisions, rejections, preferences, gotchas, lessons, permanent locations: yes. Steps taken, logs, status of finished work: no.
2. **Is it already recorded?** If code, git history, a config file or a command answers it, write where to look, not the value (ports, versions, counts, colors).
3. **Whose claim is it?** The owner's decisions carry the date and their words. Mark your own inference as inferred. Mark anything unchecked `(unverified)`.
4. **Did you check it?** Run the cheap check (`ls`, `grep`, a request) before writing a path, endpoint or behavior. A `~/` path that is deliberately not on this machine gets `(gone)` or `(elsewhere)` on the same line, or the lint reports it as dead.
5. **Does a note already cover it?** Update that note. A new note needs a new area.
6. **Does it contradict existing text?** Fix the old line in place and grep the brain for other mentions. For a decision, supersede it (below); do not delete it.
7. **Secrets:** never a value, token or password. Write the file path and the key name. Nothing the owner wants private.

## Format
Every file starts with frontmatter. `name` equals the file name; `description` is one line (max 200 chars) written for recall: `lack recall` ranks by it and the index shows nothing else of the note (with `compact_index` on, the index lists names only and the description is reached through `lack recall`).

```markdown
---
name: example-area
description: What this note answers, in one line
metadata:
  type: project
  verified: 2026-11-30
---
```
- Only `name` and `description` sit at the root. Every other field goes under `metadata:`. Claude Code rewrites the frontmatter on each write to enforce this and adds `node_type`, `originSessionId` and `modified` itself: leave those alone and do not move fields back to the root. This also applies to `SKILL.md` files in the brain, so a skill here can only use `name` and `description`.
- `type`: `feedback` in `rules/`, `user` in `me/`, `project` or `reference` in `notes/` and `machines/`, `project` in `decisions/`.
- `verified` (notes, machine notes): the last date you checked the note's claims against reality. Change it only when you actually checked.
- A note about code names its checkout in the body as ``Repo map: `~/<repo>/CLAUDE.md` ``; `lack recall` then shows that path next to the note.
- `review_at: YYYY-MM-DD` (optional): the session summary resurfaces the note on that date.
- Notes hold the present only. No history sections and no dated logs: the past is in git and in `decisions/`.

### Decisions
```markdown
---
name: 2026-11-30-short-slug
description: The decision in one line, as an instruction
metadata:
  type: project
  status: active
  area: example-area
  source: owner
---
What was decided, why, and what would reopen it.
```
- `status`: `active`, `rejected` (an idea that must not be proposed again) or `superseded`. A rejected decision's `description` starts with `Rejected:` and names the idea that must not come back, never the choice that was kept: it is shown as `REJECTED <name> — <description>`.
- `area`: a note name, `global`, or `lack`. `source`: `owner` (the owner decided) or `agent` (your own call).
- To change a decision, write the new file with `supersedes: <old name>` (comma-separated names for multiple predecessors). Set each old file to `status: superseded` with `superseded_by: <new name>`. Preserve any parts that still apply.
- If an active decision retires a feature across areas, add `retires: feature name, older name` under metadata. Use specific phrases. Full checks flag other active decision descriptions mentioning those phrases. Review the matches before changing anything.
- Record a decision only when it constrains future work. Small reversible choices go nowhere.
- Write the area's note first, then its decisions (a decision's `area` must name an existing note). Do not list or link an area's decisions in its note: the engine shows them whenever the note is read.

## Engine
- `lack recall [topic words]` ranks English and Turkish terms, current decisions and direct wiki links. Read the suggested notes for full decisions. An explicit task takes precedence over repository hints. In `.local/config.json`, `recall_repos` maps absolute paths, home-relative paths or basenames to note names. `recall_aliases` maps note names to lists of alternate phrases.
- `lack recall --test` requires `.local/recall-cases.json`, a list of objects with `query` or `repo` and `expect` (first note name or null for no result). It checks every exact note name as well.
- For questions about past decisions, include one date in `lack recall` (today, yesterday, last week, N days ago or YYYY-MM-DD, also in Turkish). Dates come from current decision filenames in the local calendar. Suggested topics without a matching decision are leads only. Ask which subject the owner meant if several remain plausible.
- Set `review_days` under metadata for a note or machine note to override its freshness window (1-3650 days). Local `stale_days` maps note stems or directory names to days, default 60. Explicit `review_at` dates stay independent.
- Full checks flag matching statements with opposite directives across notes, rules and current decisions. Review these by hand. Paraphrases and implicit contradictions still need review.
- `lack check` lints the whole brain; a hook runs the fast form after each edit and reports findings to you. Fix them before finishing.
- `lack index` rebuilds `MEMORY.md`. Hooks do this for you.
- `lack decisions <area>` lists an area's active and rejected decisions.
- `lack sync` commits and pushes. The stop hook commits only the files your session wrote; files changed through Bash, or by the owner in Obsidian, are committed once they have been still for two minutes. A file another live session wrote is left to that session, until someone else changes it afterwards.
- `lack usage` reports shell excerpts, skill file reads and skill invocations separately. Check why before treating a note as unused.
- `lack corrections` finds candidate corrections in supported local transcripts. Claude records rule writes in the transcript. For Codex and Antigravity, the engine associates the preceding user turn with a same-session rule write logged by the hook. This is a heuristic. Propose changes and never write from the list alone.
- `lack skilltest <skill>` starts real isolated sessions with the prompts in `skills/<skill>/triggers.json` and reports whether the skill loaded. Run it after changing a skill's `description`.
- The monthly sweep that ties these together is the `lack-sweep` skill.

## Gates
- **Remote gate.** Only plain notes merge from the remote on their own: `notes/*.md`, `me/*.md`, `decisions/*.md`, `machines/<host>/*.md` and `open.md`. Every other incoming change (`engine/`, `rules/`, `skills/`, `README.md`, git config files) waits until the owner approves that exact commit. The summary tells you when this is pending: show the owner the diff it names, and only after they agree run `lack approve remote <sha>`; the bash guard asks him to confirm. An unexpected change means the GitHub account needs checking, not approving. When you change a gated path, tell the owner the other machine will ask.
- **Refused paths.** Sync never merges symlinks, submodules, harness config (`.claude/`, `CLAUDE.md`, `AGENTS.md`, `.mcp.json`) or anything under `.local/`, approved or not. If it reports them, tell the owner and do not merge by hand.
- **Rules review.** Your edits to `rules/` take effect at once, and the owner reviews them after: show them `lack review` in your reply, then run `lack review --ack` once they have seen it.
- Installed skill copies under `~/.claude/skills/` are overwritten at session start. Edit the source in `~/lack/skills/`.

## Delegating brain edits
Give a subagent the exact files, what to verify, and what not to touch (`rules/`, `engine/`, other notes). It does not commit. Read its diff before you accept it. A whole session started as a worker (told not to write the brain) is launched with `LACK_WORKER=1` in its environment, or, when it is started where no environment can be passed (the Claude app, `create_session`), marked with `touch ~/lack/.local/workers/<its canonical session id>` (the id the hooks use: Claude's session id as is, `codex_<thread id>` for Codex). Its session end is then not reported as memory debt, it never syncs, and a brain file it writes stays uncommitted until a lead session takes it over; the session summary names such files.
