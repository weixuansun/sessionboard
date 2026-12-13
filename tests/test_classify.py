from sessionboard.classify import (
    classify, RUNNING_WINDOW_MS, TURN_END_SETTLE_MS,
    IDLE_AFTER_MS, HEURISTIC_ALIVE_WINDOW_MS)

NOW = 1_800_000_000_000


def sess(updated_at, kind="tool_call", collapsed=False):
    return {"updated_at": updated_at, "last_event_kind": kind,
            "collapsed": collapsed}


# ---- alive process -------------------------------------------------------

def test_running_recent_write():
    assert classify(sess(NOW - 5_000), alive=True, seen_at=None, now=NOW) \
        == "running"


def test_running_recent_write_wins_over_turn_end():
    # very recently written turn end (within 3s settle window): still running
    assert classify(sess(NOW - 1_000, "assistant_turn_end"),
                    alive=True, seen_at=NOW, now=NOW) == "running"
    # after 3s settle window: flips to waiting so chat input unlocks quickly
    assert classify(sess(NOW - TURN_END_SETTLE_MS - 1_000, "assistant_turn_end"),
                    alive=True, seen_at=NOW, now=NOW) == "waiting"


def test_waiting_turn_end():
    assert classify(sess(NOW - 60_000, "assistant_turn_end"),
                    alive=True, seen_at=None, now=NOW) == "waiting"


def test_waiting_permission_request():
    assert classify(sess(NOW - 60_000, "permission_request"),
                    alive=True, seen_at=None, now=NOW) == "waiting"


def test_waiting_beats_idle_even_after_long_time():
    # waiting takes priority over idle while it is the latest event type
    assert classify(sess(NOW - 6 * 3600_000, "assistant_turn_end"),
                    alive=True, seen_at=None, now=NOW) == "waiting"


def test_idle_stalled_midwork():
    assert classify(sess(NOW - IDLE_AFTER_MS - 1, "tool_result"),
                    alive=True, seen_at=None, now=NOW) == "idle"


def test_alive_midwork_within_idle_window_is_running():
    # alive, last event mid-work, wrote within the idle window: working
    assert classify(sess(NOW - 5 * 60_000, "tool_call"),
                    alive=True, seen_at=None, now=NOW) == "running"


# ---- dead process ---------------------------------------------------------

def test_done_unread_never_seen():
    assert classify(sess(NOW - 3600_000, "assistant_turn_end"),
                    alive=False, seen_at=None, now=NOW) == "done_unread"


def test_done_unread_updated_after_seen():
    assert classify(sess(NOW - 3600_000), alive=False,
                    seen_at=NOW - 7200_000, now=NOW) == "done_unread"


def test_history_seen_after_update():
    assert classify(sess(NOW - 3600_000), alive=False,
                    seen_at=NOW - 1800_000, now=NOW) == "history"


def test_history_seen_equal_update():
    assert classify(sess(NOW - 3600_000), alive=False,
                    seen_at=NOW - 3600_000, now=NOW) == "history"


# ---- unread window (backlog flood protection) ----------------------------

def test_old_never_seen_dead_is_history():
    # 54-day-old backlog session, never seen: NOT done_unread
    assert classify(sess(NOW - 54 * 24 * 3600_000), alive=False,
                    seen_at=None, now=NOW) == "history"


def test_recent_unseen_dead_within_window_is_unread():
    assert classify(sess(NOW - 2 * 3600_000), alive=False,
                    seen_at=None, now=NOW) == "done_unread"


def test_unread_window_boundary():
    assert classify(sess(NOW - 24 * 3600_000), alive=False,
                    seen_at=None, now=NOW) == "done_unread"
    assert classify(sess(NOW - 24 * 3600_000 - 1), alive=False,
                    seen_at=None, now=NOW) == "history"


def test_unread_window_configurable():
    assert classify(sess(NOW - 2 * 3600_000), alive=False, seen_at=None,
                    now=NOW, unread_window_ms=3600_000) == "history"
    # window does not resurrect already-seen sessions
    assert classify(sess(NOW - 3600_000), alive=False,
                    seen_at=NOW - 1000, now=NOW,
                    unread_window_ms=10 * 3600_000) == "history"
    # heuristic dead path honours the window too
    assert classify(sess(NOW - 3 * 3600_000), alive=None, seen_at=None,
                    now=NOW, unread_window_ms=3600_000) == "history"


def test_collapsed_always_history():
    assert classify(sess(NOW - 1000, collapsed=True),
                    alive=True, seen_at=None, now=NOW) == "history"
    assert classify(sess(NOW - 3600_000, collapsed=True),
                    alive=False, seen_at=None, now=NOW) == "history"


def test_unread_becomes_history_after_seen():
    s = sess(NOW - 3600_000, "assistant_turn_end")
    assert classify(s, alive=False, seen_at=None, now=NOW) == "done_unread"
    # user opens the workflow -> seen_at stamped now
    assert classify(s, alive=False, seen_at=NOW, now=NOW) == "history"


# ---- liveness unknown (heuristic fallback) --------------------------------

def test_heuristic_recent_is_running():
    assert classify(sess(NOW - 5_000), alive=None, seen_at=None,
                    now=NOW) == "running"


def test_heuristic_waiting():
    assert classify(sess(NOW - 60_000, "permission_request"),
                    alive=None, seen_at=None, now=NOW) == "waiting"


def test_heuristic_idle_within_window():
    assert classify(sess(NOW - 20 * 60_000, "tool_call"),
                    alive=None, seen_at=None, now=NOW) == "idle"


def test_heuristic_dead_after_window():
    assert classify(sess(NOW - HEURISTIC_ALIVE_WINDOW_MS - 1,
                         "assistant_turn_end"),
                    alive=None, seen_at=None, now=NOW) == "done_unread"
    assert classify(sess(NOW - HEURISTIC_ALIVE_WINDOW_MS - 1),
                    alive=None, seen_at=NOW, now=NOW) == "history"


def test_threshold_boundary_running_window():
    assert classify(sess(NOW - RUNNING_WINDOW_MS), alive=True,
                    seen_at=None, now=NOW) == "running"
    assert classify(sess(NOW - RUNNING_WINDOW_MS - 1, "tool_call"),
                    alive=True, seen_at=None, now=NOW) == "running"  # alive
    assert classify(sess(NOW - RUNNING_WINDOW_MS - 1, "tool_call"),
                    alive=None, seen_at=None, now=NOW) == "idle"  # heuristic


def test_recent_permission_request_is_waiting_immediately():
    assert classify(sess(NOW - 2_000, "permission_request"),
                    alive=True, seen_at=None, now=NOW) == "waiting"
