"""Server-Sent Events (SSE) broker for real-time dashboard updates.

Pure Python standard library (zero runtime dependencies):
* Clients subscribe to an in-memory queue via `GET /api/events`.
* A lazy background watcher thread starts only when >= 1 client is connected
  and exits cleanly when the last client disconnects (or on close()).
* Scans the dashboard every `poll_interval` (default 1.0s) or immediately
  when `notify()` is called after any state-mutating POST.
* Only pushes a `board` event when the semantic state actually changed, plus
  a `changed_keys` list so open detail / split views refresh immediately for
  just the sessions that updated.
"""

from __future__ import annotations

import json
import queue
import threading
import time


def session_signature(s: dict) -> tuple:
    """Compact comparable tuple representing a session's visible state."""
    ai = s.get("ai_summary") or {}
    return (
        s.get("state"),
        s.get("alive"),
        s.get("updated_at"),
        s.get("last_event_kind"),
        s.get("last_action"),
        s.get("seen_at"),
        s.get("collapsed"),
        s.get("pinned"),
        s.get("title"),
        s.get("note"),
        tuple(s.get("tags") or ()),
        s.get("git_branch"),
        s.get("is_worktree"),
        s.get("can_approve"),
        ai.get("text"),
        ai.get("stale"),
        ai.get("status"),
    )


def board_fingerprint(data: dict) -> tuple:
    """Deterministic fingerprint of a scan() payload, ignoring wall-clock `now`."""
    sessions = {}
    for s in data.get("sessions") or []:
        key = f"{s.get('host') or 'local'}/{s.get('tool')}/{s.get('id')}"
        sessions[key] = session_signature(s)
    projects = tuple(
        (p.get("host"), p.get("path"), p.get("name"), p.get("saved"),
         p.get("exists"), p.get("is_git"), p.get("git_branch"),
         p.get("active_count"), p.get("session_count"))
        for p in (data.get("projects") or [])
    )
    hosts = tuple(
        (h.get("name"), h.get("state"), h.get("phase"), h.get("error"),
         h.get("session_count"))
        for h in (data.get("hosts") or [])
    )
    ctl = data.get("control_settings") or {}
    fa = tuple(sorted((ctl.get("full_access") or {}).items()))
    return (
        tuple(sorted(sessions.items())),
        projects,
        hosts,
        fa,
        data.get("liveness"),
    ), sessions


def format_sse(event: str, payload) -> bytes:
    """Format an SSE message block as UTF-8 bytes."""
    text = json.dumps(payload, ensure_ascii=False)
    return f"event: {event}\ndata: {text}\n\n".encode("utf-8")


class EventBroker:
    """Thread-safe SSE broadcaster with lazy background polling."""

    def __init__(self, scan_fn, poll_interval: float = 1.0,
                 keepalive_interval: float = 15.0):
        self._scan = scan_fn
        self._poll_interval = float(poll_interval)
        self._keepalive = float(keepalive_interval)
        self._lock = threading.Lock()
        self._clients: set[queue.Queue] = set()
        self._wake = threading.Event()
        self._closed = False
        self._thread: threading.Thread | None = None
        self._last_fp = None
        self._last_sessions: dict = {}
        self._last_board: dict | None = None

    def subscribe(self) -> tuple[queue.Queue, dict | None]:
        """Register a new SSE client and ensure the watcher thread is running.
        Returns (client_queue, initial_board_snapshot)."""
        q: queue.Queue = queue.Queue(maxsize=16)
        with self._lock:
            self._clients.add(q)
            snap = self._last_board
            if not self._closed and (
                    self._thread is None or not self._thread.is_alive()):
                self._thread = threading.Thread(
                    target=self._loop, name="sb-sse-watcher", daemon=True)
                self._thread.start()
        if snap is None:
            try:
                snap = self._scan()
                fp, smap = board_fingerprint(snap)
                with self._lock:
                    self._last_board = snap
                    self._last_fp = fp
                    self._last_sessions = smap
            except Exception:
                snap = None
        return q, snap

    def unsubscribe(self, q: queue.Queue):
        with self._lock:
            self._clients.discard(q)
            if not self._clients:
                self._wake.set()

    def notify(self):
        """Trigger an immediate rescan & push if any SSE client is listening."""
        with self._lock:
            if not self._clients:
                return
        self._wake.set()

    def close(self):
        with self._lock:
            self._closed = True
            clients = list(self._clients)
            self._clients.clear()
        self._wake.set()
        for q in clients:
            try:
                q.put_nowait(None)
            except queue.Full:
                pass

    def _broadcast(self, chunk: bytes):
        with self._lock:
            clients = list(self._clients)
        for q in clients:
            try:
                q.put_nowait(chunk)
            except queue.Full:
                # Drop oldest message so slow clients stay fresh.
                try:
                    q.get_nowait()
                except queue.Empty:
                    pass
                try:
                    q.put_nowait(chunk)
                except queue.Full:
                    pass

    def _loop(self):
        last_ping = time.monotonic()
        while True:
            self._wake.wait(self._poll_interval)
            self._wake.clear()
            with self._lock:
                if self._closed or not self._clients:
                    return
            try:
                data = self._scan()
            except Exception:
                continue
            fp, smap = board_fingerprint(data)
            changed_keys = []
            with self._lock:
                prev_fp = self._last_fp
                prev_map = self._last_sessions
                if fp != prev_fp:
                    for k, sig in smap.items():
                        if prev_map.get(k) != sig:
                            changed_keys.append(k)
                    for k in prev_map:
                        if k not in smap:
                            changed_keys.append(k)
                    self._last_fp = fp
                    self._last_sessions = smap
                    self._last_board = data
                    changed = True
                else:
                    changed = False
            now_m = time.monotonic()
            if changed:
                payload = dict(data)
                payload["changed_keys"] = changed_keys
                self._broadcast(format_sse("board", payload))
                last_ping = now_m
            elif now_m - last_ping >= self._keepalive:
                self._broadcast(b": ping\n\n")
                last_ping = now_m
