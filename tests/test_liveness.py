from sessionboard.liveness import Liveness


def make_sessions():
    return [
        {"tool": "claude", "id": "aaa-1", "cwd": "/work/proj",
         "updated_at": 1000},
        {"tool": "claude", "id": "aaa-2", "cwd": "/work/proj",
         "updated_at": 2000},   # same cwd, more recent
        {"tool": "kimi", "id": "session_k-1", "cwd": "/work/other",
         "updated_at": 1500},
        {"tool": "codex", "id": "ccc-1", "cwd": "/work/codex",
         "updated_at": 500},
    ]


def test_match_by_session_id_in_cmdline():
    procs = [(101, "/usr/bin/claude --resume aaa-1"),
             (102, "python3 -m sessionboard"),   # not an agent
             (103, "grep claude")]                # not argv0-matched
    lv = Liveness(ps_provider=lambda: procs, cwd_resolver=lambda pid: None)
    alive = lv.alive_ids(make_sessions())
    assert alive == {("claude", "aaa-1")}


def test_match_by_cwd_prefers_most_recent():
    # one process, two claude sessions sharing a cwd -> newest wins
    procs = [(201, "/usr/local/bin/claude")]
    lv = Liveness(ps_provider=lambda: procs,
                  cwd_resolver=lambda pid: "/work/proj")
    alive = lv.alive_ids(make_sessions())
    assert alive == {("claude", "aaa-2")}


def test_one_process_maps_to_at_most_one_session():
    procs = [(201, "claude"), (202, "claude")]
    cwds = {201: "/work/proj", 202: "/work/proj"}
    lv = Liveness(ps_provider=lambda: procs,
                  cwd_resolver=lambda pid: cwds[pid])
    alive = lv.alive_ids(make_sessions())
    # two processes, two sessions on that cwd: both get one each
    assert alive == {("claude", "aaa-2"), ("claude", "aaa-1")}


def test_tool_detection_kimi_code_binary():
    procs = [(301, "/opt/kimi-code/bin/kimi-code -s session_k-1")]
    lv = Liveness(ps_provider=lambda: procs, cwd_resolver=lambda pid: None)
    alive = lv.alive_ids(make_sessions())
    assert ("kimi", "session_k-1") in alive


def test_wrong_tool_process_does_not_match():
    # a codex process in the claude sessions' cwd must not claim them
    procs = [(401, "codex")]
    lv = Liveness(ps_provider=lambda: procs,
                  cwd_resolver=lambda pid: "/work/proj")
    alive = lv.alive_ids(make_sessions())
    assert not any(tool == "claude" for tool, _ in alive)


def test_id_match_beats_cwd_match():
    sessions = [
        {"tool": "kimi", "id": "session_old", "cwd": "/work/other",
         "updated_at": 9000},   # more recent but wrong session
        {"tool": "kimi", "id": "session_k-1", "cwd": "/work/other",
         "updated_at": 1000},
    ]
    procs = [(501, "kimi -r session_k-1")]
    lv = Liveness(ps_provider=lambda: procs,
                  cwd_resolver=lambda pid: "/work/other")
    alive = lv.alive_ids(sessions)
    assert alive == {("kimi", "session_k-1")}


def test_disabled_liveness_reports_nothing():
    lv = Liveness(ps_provider=lambda: [(1, "claude")],
                  cwd_resolver=lambda pid: None, enabled=False)
    assert lv.processes() == []
    assert lv.alive_ids(make_sessions()) == set()


def test_processes_cached():
    calls = []

    def provider():
        calls.append(1)
        return [(1, "claude")]

    lv = Liveness(ps_provider=provider, cwd_resolver=lambda pid: None,
                  cache_ttl=60)
    lv.processes()
    lv.processes()
    assert len(calls) == 1
