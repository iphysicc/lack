#!/usr/bin/env python3
"""lack: the engine's single entry point.

    lack init [--owner NAME] ...     personalise a fresh copy of the template (rules, profile, config)
    lack update [--apply SHA|--skip SHA]  show engine changes in the public template; apply after the owner agrees
    lack check [--fast] [PATH ...]   lint the brain (read-only)
    lack index                       regenerate MEMORY.md from frontmatter
    lack sync [--quick]              commit own/settled files, merge through the gate, push
    lack approve remote SHA          approve the gated remote changes of that commit (the owner only)
    lack review [--ack]              show rules/ changes the owner has not reviewed; --ack after they have
    lack recall [WORDS ...]          related notes and decisions for this repository and task
    lack recall --test               verify local examples and exact note names
    lack decisions AREA              active and rejected decisions for an area
    lack summary                     the session-start summary
    lack usage [--days N]            which notes and skills are actually read
    lack skills                      install brain skills into the harness skills directory
    lack setup [--print|--check]     hook wiring for this machine (--print: the settings JSON alone)
    lack setup --apply [--replace T] write the wiring into this machine's settings (backs up first)
    lack setup --revert              restore the settings from that backup
    lack corrections [--days N]      moments the owner corrected the agent in past sessions (candidates for rules)
    lack skilltest SKILL             does the skill load for the prompts in its triggers.json?
    lack hook EVENT [--normalized]   harness hook entry (reads the hook JSON on stdin)

Modules are imported per command so one broken module cannot take the rest down.
"""
from __future__ import annotations

import argparse
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))


def _utf8_streams() -> None:
    """Windows consoles default to a legacy code page; one arrow character in a note would otherwise turn
    the whole output into an error line. Output is UTF-8, unencodable text is replaced, never raised."""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:  # noqa: BLE001  (not a text stream, or an old Python)
            pass


_utf8_streams()


def cmd_init(brain, args) -> int:
    from lacklib import init
    code, msgs = init.run(brain, args.owner, args.assistant, args.language,
                          None if args.english_brain is None else args.english_brain == "yes",
                          allow_public=args.allow_public, force=args.force)
    print("\n".join(msgs))
    return code


def cmd_update(brain, args) -> int:
    from lacklib import update
    if args.apply:
        code, msg = update.apply(brain, args.apply)
    elif args.skip:
        code, msg = update.skip(brain, args.skip)
    else:
        code, msg = update.show(brain)
    print(msg)
    return code


def cmd_check(brain, args) -> int:
    from lacklib import check
    only = [r for r in (brain.rel(p) or p for p in args.paths)] or None
    findings = check.check(brain, fast=args.fast, only=only)
    print(check.format_findings(findings))
    return 1 if findings else 0


def cmd_index(brain, args) -> int:
    from lacklib import index
    print("MEMORY.md regenerated." if index.write_index(brain) else "MEMORY.md already current.")
    return 0


def cmd_sync(brain, args) -> int:
    from lacklib import sync
    res = sync.sync(brain, session=args.session, quick=args.quick)
    for m in res.messages:
        print(m)
    if not res.messages and not args.quick:
        bits = []
        if res.committed:
            bits.append("committed %d" % len(res.committed))
        if res.merged:
            bits.append("merged")
        if res.pushed:
            bits.append("pushed")
        print("lack sync: " + (", ".join(bits) if bits else "nothing to do") + ".")
    return 1 if res.messages else 0


def cmd_approve(brain, args) -> int:
    from lacklib import sync
    print(sync.approve_remote(brain, args.sha))
    return 0


def cmd_review(brain, args) -> int:
    from lacklib import sync
    if args.ack:
        print(sync.rules_review_ack(brain))
        return 0
    diff = sync.rules_review_diff(brain)
    print(diff if diff else "rules/: nothing to review.")
    return 0


def cmd_recall(brain, args) -> int:
    from lacklib import hooks, recall
    if args.test:
        if args.query:
            print("Use --test without a query.")
            return 2
        code, result = recall.benchmark(brain)
        print(result)
        return code
    cwd = os.getcwd()
    print(recall.suggest(brain, " ".join(args.query), hooks.repo_root(cwd) or cwd) or "No related notes.")
    return 0


def cmd_decisions(brain, args) -> int:
    from lacklib import index
    out = index.render_decisions(brain, args.area)
    print(out if out else "No active or rejected decisions for %s." % args.area)
    return 0


def cmd_summary(brain, args) -> int:
    from lacklib import summary
    out = summary.render(brain)
    if out:
        print(out)
    return 0


def cmd_usage(brain, args) -> int:
    from lacklib import usage
    print(usage.report(brain, days=args.days))
    return 0


def cmd_skills(brain, args) -> int:
    from lacklib import setup
    for m in setup.install_skills(brain):
        print(m)
    return 0


def cmd_corrections(brain, args) -> int:
    from lacklib import corrections
    print(corrections.mark(brain) if args.mark else corrections.report(brain, days=args.days))
    return 0


def cmd_skilltest(brain, args) -> int:
    from lacklib import skilltest
    try:
        results = skilltest.run(brain, args.skill, model=args.model, runs=args.runs, limit=args.limit)
    except ValueError as e:
        print("lack skilltest: %s" % e)
        return 2
    print(skilltest.report(results, args.skill))
    return 0 if all(r.ok for r in results) else 1


def cmd_setup(brain, args) -> int:
    from lacklib import setup
    if args.apply:
        for m in setup.apply(brain, replace=args.replace):
            print(m)
        problems = setup.doctor(brain)
        print("\n".join(problems) if problems else "lack setup: hooks and imports are in place.")
        return 1 if problems else 0
    if args.revert:
        for m in setup.revert(brain):
            print(m)
        return 0
    if args.check:
        problems = setup.doctor(brain)
        print("\n".join(problems) if problems else "lack setup: hooks and imports are in place.")
        return 1 if problems else 0
    if args.print:                       # the settings fragment alone, as JSON (for --settings <file>)
        print(json.dumps(setup.settings_fragment(brain), indent=2))
        return 0
    print(setup.render(brain))
    return 0


HOOK_BLOCK_STATUS = 3


def _plain(s) -> str:
    return "".join(c if c.isprintable() else "?" for c in str(s))


def cmd_hook(brain, args) -> int:
    """Never let a hook failure block the agent: any error, including an import error, exits 0 with a
    one-line note. (The only non-zero exit is the stop hook's deliberate block, status 3 here.)"""
    try:
        from lacklib import core
        brain = core.Brain()
        raw = sys.stdin.buffer.read().decode("utf-8", errors="replace")
        data = json.loads(raw) if raw.strip() else {}
        if args.normalized:
            data.setdefault("name", args.event)
            ev = core.Event.from_normalized(data)
        else:
            ev = core.Event.from_claude(data)
            if not ev.name:
                ev.name = args.event
        from lacklib import hooks
        out = hooks.handle(brain, ev)
        text = hooks.render_for(ev, out, normalized=args.normalized)
        if text:
            sys.stdout.write(text if text.endswith("\n") else text + "\n")
        if out.stderr:
            sys.stderr.write(out.stderr if out.stderr.endswith("\n") else out.stderr + "\n")
        # Exit 3, not 2: Python itself exits 2 for "cannot open file" and similar. The `engine/lack` launcher turns
        # exactly 3 into the harness's "block" status 2 and every other status into 0. (`--normalized` output
        # keeps `exit_code: 2` in its JSON; adapters read that, not the process status.)
        return HOOK_BLOCK_STATUS if out.exit_code == 2 else out.exit_code
    except Exception as e:  # noqa: BLE001
        try:
            sys.stdout.write("lack hook %s failed: %s: %s (run: lack setup --check)\n"
                             % (_plain(args.event)[:40], type(e).__name__, _plain(e)[:200]))
            sys.stdout.flush()
        except Exception:  # noqa: BLE001
            pass
        return 0


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="lack", description="Lack brain engine")
    sub = p.add_subparsers(dest="cmd")

    s = sub.add_parser("init"); s.add_argument("--owner"); s.add_argument("--assistant"); s.add_argument("--language")
    s.add_argument("--english-brain", choices=["yes", "no"]); s.add_argument("--allow-public", action="store_true")
    s.add_argument("--force", action="store_true"); s.set_defaults(fn=cmd_init)
    s = sub.add_parser("update"); g = s.add_mutually_exclusive_group(); g.add_argument("--apply", metavar="SHA")
    g.add_argument("--skip", metavar="SHA"); s.set_defaults(fn=cmd_update)
    s = sub.add_parser("check"); s.add_argument("--fast", action="store_true"); s.add_argument("paths", nargs="*"); s.set_defaults(fn=cmd_check)
    s = sub.add_parser("index"); s.set_defaults(fn=cmd_index)
    s = sub.add_parser("sync"); s.add_argument("--quick", action="store_true"); s.add_argument("--session", default=""); s.set_defaults(fn=cmd_sync)
    s = sub.add_parser("approve"); s.add_argument("what", choices=["remote"]); s.add_argument("sha"); s.set_defaults(fn=cmd_approve)
    s = sub.add_parser("review"); s.add_argument("--ack", action="store_true"); s.set_defaults(fn=cmd_review)
    s = sub.add_parser("recall")
    s.add_argument("--test", action="store_true")
    s.add_argument("query", nargs="*")
    s.set_defaults(fn=cmd_recall)
    s = sub.add_parser("decisions"); s.add_argument("area"); s.set_defaults(fn=cmd_decisions)
    s = sub.add_parser("summary"); s.set_defaults(fn=cmd_summary)
    s = sub.add_parser("usage"); s.add_argument("--days", type=int, default=30); s.set_defaults(fn=cmd_usage)
    s = sub.add_parser("skills"); s.set_defaults(fn=cmd_skills)
    s = sub.add_parser("setup"); s.add_argument("--print", action="store_true"); s.add_argument("--check", action="store_true")
    s.add_argument("--apply", action="store_true"); s.add_argument("--revert", action="store_true")
    s.add_argument("--replace", action="append", default=[], metavar="TEXT"); s.set_defaults(fn=cmd_setup)
    s = sub.add_parser("corrections"); s.add_argument("--days", type=int, default=30); s.add_argument("--mark", action="store_true"); s.set_defaults(fn=cmd_corrections)
    s = sub.add_parser("skilltest"); s.add_argument("skill"); s.add_argument("--model", default="sonnet")
    s.add_argument("--runs", type=int, default=1); s.add_argument("--limit", type=int, default=None); s.set_defaults(fn=cmd_skilltest)
    s = sub.add_parser("hook"); s.add_argument("event"); s.add_argument("--normalized", action="store_true"); s.set_defaults(fn=cmd_hook)

    raw_argv = sys.argv[1:] if argv is None else list(argv)
    try:
        args = p.parse_args(raw_argv)
    except SystemExit as e:
        # A hook invoked with bad arguments must still not block the agent.
        if raw_argv[:1] == ["hook"] and e.code not in (0, None):
            sys.stdout.write("lack hook: bad arguments (run: lack setup --check)\n")
            return 0
        raise
    if not getattr(args, "fn", None):
        p.print_help()
        return 2
    if args.fn is cmd_hook:
        return cmd_hook(None, args)       # imports and builds the brain inside its own guard
    from lacklib import core
    return args.fn(core.Brain(), args)


if __name__ == "__main__":
    sys.exit(main())
