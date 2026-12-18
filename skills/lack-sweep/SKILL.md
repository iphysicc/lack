---
name: lack-sweep
description: "Monthly health sweep of the brain: contradictions, stale and never-read notes, missed corrections, skill triggers. Load when the owner asks for a brain sweep or the monthly sweep fires."
---

# Brain sweep

The lint catches form. This sweep catches what only reading catches. It proposes; it applies only what the brain's own rules already let you decide, and everything that changes `rules/` goes to the owner as a diff.

Run from `~/lack`; `lack` below means `sh ~/lack/engine/lack`.

1. **Baseline.** `lack sync`, then `lack check`. Fix every finding first. If sync reports a gate or a refused remote, stop and tell the owner.
2. **Corrections.** `lack corrections`. For each real correction that `rules/` does not cover, draft the rule change. Show the owner all drafts together as one diff; write only the ones they accept; then `lack corrections --mark`. It also reports corrections already recorded as rules and which of them the phrase list missed: add a fitting short phrase to `correction_phrases`.
3. **Unread and stale.** `lack usage`. For each note listed as never read: open it, decide why (wrong description, duplicate of another note, dead topic), and fix the cause: rewrite the description, merge it into the note that is read, or delete it. For notes whose `verified` date `lack check` reports as stale: check two or three load-bearing claims against the live code or server, correct what drifted, then set `verified`.
4. **Contradictions.** Per area (one note at a time): read the note and `lack decisions <area>`. Look for a decision the note contradicts, two active decisions that cannot both hold, and rejected ideas that came back. Resolve by superseding, never by deleting; when the two sides are both the owner's words, ask them. A decision that names a condition for reopening it ("until", "unless", "reopen when") is checked against what happened since (the corrections list, open items, recent notes); when the condition has occurred, propose superseding the decision.
5. **Open items.** Read `open.md`. Delete what is closed. Items tagged `@host` for another machine are that machine's to chase: leave them. For items older than 30 days, ask the owner once whether they are still wanted.
6. **Skill triggers.** For each skill whose `description` changed since the last sweep (`git log --since=<last sweep> -- skills/`), run `lack skilltest <name>`. A skill that fails gets its description rewritten and is tested again. Each run starts real agent sessions: run only the changed skills.
7. **Budgets.** `wc -c rules/*.md MEMORY.md`. Rules are loaded into every session: if a rule has not mattered in months, propose removing it.
8. **Observe.** Stats alone do not show friction. Run two or three real pending tasks as ordinary sessions, not workers: from `~`, `claude -p --model opus --permission-mode auto --output-format stream-json --verbose "<task>" </dev/null > <scratch>/stream.jsonl`, in the background. Add `--disallowedTools "Bash(git push:*)"` (and any deploy commands) unless the owner approved that task going live. Then `python3 -I ~/lack/skills/lack-sweep/observe.py <scratch>/stream.jsonl` and look for calls spent finding what the brain should have said (paths, meaning of a hook message), wrong or noisy hook output, rules skipped, and cost. Fix causes in the engine or the note, not by adding rules.
9. **Report to the owner** in a few lines, only what needs their decision (rule diffs, old open items, contradictions between their own decisions) and anomalies (failed sync, refused remote, a skill that keeps failing its test). Brain upkeep itself stays silent: do not list what you merged or fixed. Record nothing about the sweep itself in the brain; the commits are the record.
