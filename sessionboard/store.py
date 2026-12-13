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
