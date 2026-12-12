"""Parsers for the three agent CLI log formats.

Each parser module exposes:
    discover(root)          -> iterable of session locations
    parse_summary(location) -> Session with summary fields only (cheap)
    parse_full(location)    -> Session with turns/steps/subagents filled in

Summary parsing avoids reading whole files: it scans the head for the
first prompt / cwd and only the tail for the last event.
"""

import json
import os

TAIL_BYTES = 64 * 1024
HEAD_BYTES = 32 * 1024


def iter_json_lines(path):
    """Yield parsed JSON objects, skipping blank/malformed lines."""
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(obj, dict):
                    yield obj
    except OSError:
        return


def head_json_lines(path, nbytes=HEAD_BYTES):
    """Yield parsed JSON objects from the first ~nbytes of the file."""
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            data = f.read(nbytes)
    except OSError:
        return
    for line in data.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue  # possibly a truncated last line of the window
        if isinstance(obj, dict):
            yield obj


def tail_json_lines(path, nbytes=TAIL_BYTES):
    """Yield parsed JSON objects from the last ~nbytes of the file."""
    try:
        size = os.path.getsize(path)
        with open(path, "rb") as f:
            if size > nbytes:
                f.seek(-nbytes, os.SEEK_END)
            data = f.read().decode("utf-8", "replace")
    except OSError:
        return
    lines = data.splitlines()
    if size > nbytes and lines:
        lines = lines[1:]  # drop the partial first line
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict):
            yield obj


def file_mtime_ms(path):
    try:
        return int(os.path.getmtime(path) * 1000)
    except OSError:
        return 0
