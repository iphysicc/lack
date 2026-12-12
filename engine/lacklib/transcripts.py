"""Read local user turns only. Unknown transcript formats are skipped."""
from __future__ import annotations

import json
import os
import re
from pathlib import Path
import sqlite3


def codex(path):
    with path.open(encoding="utf-8", errors="replace") as stream:
        for line in stream:
            if len(line) > 200000:
                continue
            try:
                row = json.loads(line)
                event = row["payload"]
                if row["type"] == "session_meta":
                    if isinstance(event.get("source"), dict) and "subagent" in event["source"]:
                        return
                    continue
                if row["type"] != "event_msg":
                    continue
                if event["type"] == "user_message":
                    text = event["message"]
                elif event["type"] == "item_completed" and event["item"]["type"] == "UserMessage":
                    text = "\n".join(b["text"] for b in event["item"]["content"] if b.get("type") == "text")
                else:
                    continue
                if isinstance(text, str):
                    yield row["timestamp"], text
            except (TypeError, KeyError, ValueError, AttributeError):
                continue


def _varint(blob, pos):
    value = 0
    for shift in range(0, 70, 7):
        byte = blob[pos]
        pos += 1
        value |= (byte & 127) << shift
        if byte < 128:
            return value, pos
    raise ValueError


def _field(blob, target, wire=2):
    """Read one protobuf field from the observed Antigravity step format 0."""
    pos = 0
    while pos < len(blob):
        tag, pos = _varint(blob, pos)
        kind = tag & 7
        if kind == 0:
            value, pos = _varint(blob, pos)
        elif kind in (1, 2, 5):
            size, pos = _varint(blob, pos) if kind == 2 else (8 if kind == 1 else 4, pos)
            if size > len(blob) - pos:
                raise ValueError
            value = blob[pos:pos + size]
            pos += size
        else:
            raise ValueError
        if tag >> 3 == target and kind == wire:
            return value
    raise ValueError


def antigravity(path):
    conn = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.25)
    try:
        conn.execute("PRAGMA trusted_schema=OFF")
        for (blob,) in conn.execute("SELECT step_payload FROM steps WHERE step_type=14 "
                                    "AND step_format=0 AND length(step_payload)<=1000000"):
            try:
                if _field(blob, 1, 0) != 14:
                    continue
                seconds = _field(_field(_field(blob, 5), 1), 1, 0)
                text = _field(_field(blob, 19), 2).decode()
                yield seconds, text
            except (ValueError, TypeError, IndexError, AttributeError):
                continue
    finally:
        conn.close()


def turns(cutoff):
    home = Path.home()
    for agent, base, pattern, reader in (
        ("codex", Path(os.environ.get("CODEX_HOME") or home / ".codex"), "sessions/*/*/*/*.jsonl", codex),
        ("antigravity", home / ".gemini" / "antigravity-cli", "conversations/*.db", antigravity),
        ("antigravity", home / ".gemini" / "antigravity", "conversations/*.db", antigravity),
    ):
        for path in base.glob(pattern):
            try:
                if path.is_symlink() or not path.is_file() or path.stat().st_mtime < cutoff:
                    continue
                session = re.sub(r"^rollout-\d{4}-\d\d-\d\dT\d\d-\d\d-\d\d-", "", path.stem)
                for ts, text in reader(path):
                    yield agent, session, ts, text
            except (OSError, sqlite3.Error):
                continue
