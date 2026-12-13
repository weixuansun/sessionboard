"""Local UI state: per-session seen_at / collapsed / pinned.

Stored as JSON at ~/.sessionboard/state.json (configurable). Writes are
atomic (tmp file + os.replace) so a crash mid-poll can't corrupt the file.
Thread-safe for the ThreadingHTTPServer.
"""

from __future__ import annotations

import json
import os
import tempfile
import threading


MAX_TITLE_CHARS = 80
MAX_NOTE_CHARS = 400
MAX_TAGS = 8
MAX_TAG_CHARS = 24


def clean_tags(tags) -> list[str]:
    if not isinstance(tags, list):
        return []
    out = []
    seen = set()
    for t in tags:
        if not isinstance(t, str):
            continue
        s = " ".join(t.split())[:MAX_TAG_CHARS]
        if not s:
            continue
        low = s.lower()
        if low in seen:
            continue
        seen.add(low)
        out.append(s)
        if len(out) >= MAX_TAGS:
            break
    return out


class StateStore:
    def __init__(self, path: str):
        self.path = os.path.expanduser(path)
        self._lock = threading.Lock()
        self._data = {"sessions": {}, "settings": {}}
        self._load()

    def _load(self):
        try:
            with open(self.path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict) and isinstance(
                    data.get("sessions"), dict):
                if not isinstance(data.get("settings"), dict):
                    data["settings"] = {}
                self._data = data
        except FileNotFoundError:
            pass
        except (json.JSONDecodeError, OSError):
            # Corrupt state file: start fresh rather than crash the UI.
            pass

    def _save(self):
        d = os.path.dirname(self.path)
        if d:
            os.makedirs(d, mode=0o700, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=d or ".", prefix=".state-", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(self._data, f)
            os.replace(tmp, self.path)
        except OSError:
            try:
                os.unlink(tmp)
            except OSError:
                pass

    @staticmethod
    def _key(tool: str, session_id: str) -> str:
        return f"{tool}:{session_id}"

    def get(self, tool: str, session_id: str) -> dict:
        with self._lock:
            return dict(self._data["sessions"].get(
                self._key(tool, session_id)) or {})

    def update(self, tool: str, session_id: str, **fields):
        with self._lock:
            entry = self._data["sessions"].setdefault(
                self._key(tool, session_id), {})
            entry.update(fields)
            self._save()

    def mark_seen(self, tool: str, session_id: str, when: int):
        self.update(tool, session_id, seen_at=when)

    def set_collapsed(self, tool: str, session_id: str, value: bool):
        self.update(tool, session_id, collapsed=bool(value))

    def set_pinned(self, tool: str, session_id: str, value: bool):
        # Pinning back to the canvas also uncollapses.
        if value:
            self.update(tool, session_id, pinned=True, collapsed=False)
        else:
            self.update(tool, session_id, pinned=False)

    def set_meta(self, tool: str, session_id: str, title=None, note=None,
                 tags=None) -> dict:
        """Update user-defined title / note / tags for a session.
        Omitted (None) fields are left untouched; empty string clears."""
        fields = {}
        if title is not None:
            t = " ".join(str(title).split())[:MAX_TITLE_CHARS]
            fields["title"] = t
        if note is not None:
            n = str(note).strip()[:MAX_NOTE_CHARS]
            fields["note"] = n
        if tags is not None:
            fields["tags"] = clean_tags(tags)
        if fields:
            self.update(tool, session_id, **fields)
        entry = self.get(tool, session_id)
        return {
            "title": entry.get("title") or "",
            "note": entry.get("note") or "",
            "tags": list(entry.get("tags") or []),
        }

    def set_launch_meta(self, tool: str, session_id: str, **fields):
        """Record launcher-provided metadata (tmux name/pane, worktree info)."""
        clean = {k: v for k, v in fields.items() if v is not None}
        if clean:
            self.update(tool, session_id, **clean)

    # -- global settings ------------------------------------------------

    def get_settings(self) -> dict:
        with self._lock:
            fa = self._data["settings"].get("full_access") or {}
            return {"full_access": {t: bool(v) for t, v in fa.items()}}

    def is_full_access(self, tool: str) -> bool:
        return self.get_settings()["full_access"].get(tool, False)

    def set_full_access(self, tool: str, enabled: bool):
        with self._lock:
            fa = self._data["settings"].setdefault("full_access", {})
            fa[tool] = bool(enabled)
            self._save()
