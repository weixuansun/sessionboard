"""Session state classification.

Pure function, no I/O: easy to unit-test every state and transition.

States
------
running     : log written within RUNNING_WINDOW (and process alive, or
              liveness unknown).
waiting     : process alive AND last event is an assistant turn end or a
              permission/approval request (and not recently written).
              Waiting takes priority over idle: while the latest event is a
              turn end / approval request, the session stays "waiting" no
              matter how long ago it happened (the agent is parked on the
              user).
idle        : process alive, last event was mid-work (tool call/result,
              prompt) and nothing written for > IDLE_AFTER.
done_unread : process not alive (or dead by heuristic), updated_at is
              newer than the stored seen_at (never seen counts as unread)
              AND the update is recent -- within the unread window
              (--unread-hours, default 24 h).  Older never-seen dead
              sessions go straight to history so a big old backlog does
              not flood the canvas.
history     : process not alive and seen_at >= updated_at; also any session
              the user collapsed manually, and dead sessions older than
              the unread window that were never seen.

Liveness unknown (--no-ps, or no /proc, no ps): fall back to mtime
heuristics -- written < RUNNING_WINDOW => running; else if updated within
HEURISTIC_ALIVE_WINDOW treat as alive-unknown (waiting if the last event
was a turn end / permission request, else idle); older => dead. The API
exposes which mode was used as liveness: "ps" | "heuristic".

Pinning is not a state: a pinned session that would be "history" is shown
on the canvas by the frontend; classify() still reports its base state.
Collapsing IS a state override: collapsed sessions are always "history".
"""

from __future__ import annotations

RUNNING_WINDOW_MS = 30_000            # 30 s (mid-work writes)
TURN_END_SETTLE_MS = 3_000            # 3 s settle after assistant_turn_end
IDLE_AFTER_MS = 15 * 60_000           # 15 min
HEURISTIC_ALIVE_WINDOW_MS = 2 * 3600_000  # 2 h
DEFAULT_UNREAD_WINDOW_MS = 24 * 3600_000  # 24 h (--unread-hours)

RUNNING = "running"
WAITING = "waiting"
IDLE = "idle"
DONE_UNREAD = "done_unread"
HISTORY = "history"

ENDISH_KINDS = ("assistant_turn_end", "permission_request")


def classify(session, alive, seen_at, now,
             unread_window_ms=DEFAULT_UNREAD_WINDOW_MS):
    """Return the state string for a session.

    session         : object/dict with updated_at, last_event_kind and
                      collapsed
    alive           : True/False from process liveness, or None when unknown
    seen_at         : ms epoch of last "seen" mark, or None
    now             : ms epoch
    unread_window_ms: a dead session is only done_unread when its last
                      update is within this window; older never-seen dead
                      sessions are history (backlog flood protection).
    """
    get = (lambda k, d=None: session.get(k, d)) if isinstance(session, dict) \
        else (lambda k, d=None: getattr(session, k, d))

    if get("collapsed", False):
        return HISTORY

    updated = get("updated_at", 0) or 0
    kind = get("last_event_kind", "other")
    age = now - updated
    endish = kind in ENDISH_KINDS
    recent = age <= RUNNING_WINDOW_MS

    def dead_state():
        if (seen_at is None or updated > seen_at) and \
                age <= unread_window_ms:
            return DONE_UNREAD
        return HISTORY

    if alive is None:
        # Heuristic fallback when process liveness is unavailable.
        if recent:
            return RUNNING
        if age <= HEURISTIC_ALIVE_WINDOW_MS:
            return WAITING if endish else IDLE
        return dead_state()

    if alive:
        # An approval request is unambiguous: the agent is blocked on the
        # user right now, even if it was written a second ago.
        if kind == "permission_request":
            return WAITING
        # After an explicit assistant_turn_end on a live process, use a
        # short 3s settle window instead of 30s so chat control unlocks fast.
        if kind == "assistant_turn_end":
            return RUNNING if age <= TURN_END_SETTLE_MS else WAITING
        if recent:
            return RUNNING
        if endish:
            return WAITING
        if age > IDLE_AFTER_MS:
            return IDLE
        # Alive, mid-work, wrote within the idle window: still working
        # (thinking / long-running tool), just not writing right now.
        return RUNNING

    return dead_state()
