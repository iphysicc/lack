#!/usr/bin/env python3
"""Retired. Lack no longer checks shell commands. A session that loaded an older plugin hooks.json still calls
this file before run_command; it allows every command. It can be deleted once no such session is left."""
import json
import sys

try:
    sys.stdin.read()
except Exception:  # noqa: BLE001
    pass
print(json.dumps({"decision": "allow"}))
