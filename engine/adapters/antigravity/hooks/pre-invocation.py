#!/usr/bin/env python3
"""Antigravity PreInvocation hook: flush alerts queued by post-tool-use.py and stop.py. Never raises."""
import glob
import json
import os
import re
import sys
import tempfile
import time

PREFIX = "agy-lack-alerts-"


def tmp_dir():
    return tempfile.gettempdir()


def cleanup_stale():
    now = time.time()
    for p in glob.glob(os.path.join(tmp_dir(), PREFIX + "*.txt")):
        try:
            if now - os.path.getmtime(p) > 86400:
                os.unlink(p)
        except OSError:
            pass


def main():
    try:
        data = json.load(sys.stdin)
        if not isinstance(data, dict):
            data = {}
    except Exception:
        print("{}")
        return 0

    conv_id = re.sub(r"[^A-Za-z0-9_-]", "", str(data.get("conversationId") or "default")) or "default"
    sid = "agy_%s" % conv_id
    path = os.path.join(tmp_dir(), "%s%s.txt" % (PREFIX, sid))
    tmp_path = "%s.reading.%d" % (path, os.getpid())

    try:
        os.rename(path, tmp_path)
    except OSError:
        print("{}")
        return 0

    try:
        with open(tmp_path, encoding="utf-8", errors="replace") as f:
            content = f.read().strip()
    except OSError:
        content = ""
    finally:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass

    cleanup_stale()

    if not content:
        print("{}")
        return 0

    print(json.dumps({"injectSteps": [{"systemMessage": {"systemMessage": content}}]}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    try:
        for _s in (sys.stdout,):
            try:
                _s.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass
        code = main()
    except BaseException:  # noqa: BLE001  never break the agent's turn
        try:
            print("{}")
        except Exception:
            pass
        code = 0
    sys.exit(code)
