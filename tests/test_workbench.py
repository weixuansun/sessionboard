"""Tests for multi-agent workbench features:
- Git worktree detection, creation, removal & ProjectMapper grouping
- Session metadata (title, tags, note) persistence & API
- Control lifecycle: interrupt, stop, capture_pane, web approval
- Launcher with worktree & title
- SSE EventBroker fingerprinting, notification & streaming
- Static asset route safety
"""

import os
import subprocess
import time
from types import SimpleNamespace

import pytest

from sessionboard import worktree as wt_mod
from sessionboard.control import Controller, ControlError
from sessionboard.events import EventBroker, board_fingerprint, format_sse
from sessionboard.launcher import Launcher
from sessionboard.projects import ProjectMapper, ProjectStore, build_projects
from sessionboard.server import Dashboard, SAFE_STATIC_RE
from sessionboard.store import StateStore


def _ok(stdout="", stderr="", returncode=0):
    return SimpleNamespace(stdout=stdout, stderr=stderr, returncode=returncode)


# ---- Git worktree --------------------------------------------------------

def test_validate_branch():
    assert wt_mod.validate_branch("feat/auth-fix")[0] == "feat/auth-fix"
    assert wt_mod.validate_branch("sb/claude-a1b2c3")[0] == "sb/claude-a1b2c3"
    for bad in ("", "   ", "-leading-dash", "a..b", "a//b", "a.lock",
                "bad space", "foo/@{1}", "/leading", "trailing/"):
        b, err = wt_mod.validate_branch(bad)
        assert b is None and err


def test_real_git_worktree_lifecycle_and_project_mapping(tmp_path):
    repo = tmp_path / "myrepo"
    repo.mkdir()
    env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t",
               GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@t")
    subprocess.run(["git", "init", "-b", "main", str(repo)],
                   check=True, capture_output=True)
    (repo / "README.md").write_text("hi\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "README.md"],
                   check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "init"],
                   check=True, capture_output=True, env=env)

    info = wt_mod.git_info(str(repo))
    assert info["is_git"] is True
    assert info["is_worktree"] is False
    assert info["branch"] == "main"
    assert info["root"] == os.path.realpath(str(repo))
    assert info["main_root"] == os.path.realpath(str(repo))

    wt_base = tmp_path / "worktrees"
    res = wt_mod.create_worktree(str(repo), tool="claude",
                                 branch="feat/parallel",
                                 base_dir=str(wt_base))
    assert res["branch"] == "feat/parallel"
    assert res["main_root"] == os.path.realpath(str(repo))
    assert os.path.isdir(res["path"])

    wt_info = wt_mod.git_info(res["path"])
    assert wt_info["is_git"] is True
    assert wt_info["is_worktree"] is True
    assert wt_info["branch"] == "feat/parallel"
    assert wt_info["main_root"] == os.path.realpath(str(repo))

    # ProjectMapper maps a session in the linked worktree back to main repo!
    ps = ProjectStore(str(tmp_path / "projects.json"))
    ps.add(os.path.realpath(str(repo)), name="MyRepo")
    mapper = ProjectMapper(ps)
    assert mapper.root_for(res["path"]) == os.path.realpath(str(repo))

    # build_projects exposes is_git + git_branch
    projs = build_projects([], ps)
    assert projs[0]["is_git"] is True
    assert projs[0]["git_branch"] == "main"

    # Cleanup worktree
    rem = wt_mod.remove_worktree(res["path"])
    assert rem["ok"] is True
    assert not os.path.exists(res["path"])


# ---- StateStore session metadata -----------------------------------------

def test_store_meta_persistence_and_sanitization(tmp_path):
    p = str(tmp_path / "state.json")
    s1 = StateStore(p)
    out = s1.set_meta("claude", "s1",
                      title="  Fix   Auth Bug  ",
                      note="  Keep API compatible  ",
                      tags=["backend", "Backend", "  urgent  ", "", "t3",
                            "t4", "t5", "t6", "t7", "t8", "t9"])
    assert out["title"] == "Fix Auth Bug"
    assert out["note"] == "Keep API compatible"
    assert out["tags"] == ["backend", "urgent", "t3", "t4", "t5", "t6", "t7", "t8"]

    # Reload from disk
    s2 = StateStore(p)
    g = s2.get("claude", "s1")
    assert g["title"] == "Fix Auth Bug"
    assert g["note"] == "Keep API compatible"
    assert len(g["tags"]) == 8

    # Partial update preserves other fields
    s2.set_meta("claude", "s1", title="")
    g2 = s2.get("claude", "s1")
    assert g2["title"] == ""
    assert g2["note"] == "Keep API compatible"


# ---- Control: interrupt / stop / approve / capture_pane ------------------

def test_control_lifecycle_and_web_approval(tmp_path):
    calls = []

    def fake_run(argv):
        calls.append(argv)
        if argv[:2] == ["tmux", "capture-pane"]:
            return _ok(stdout="\n\nAllow Bash: rm -rf tmp?\n[1] Allow once\n[2] Deny\n\n")
        return _ok()

    ctl = Controller(
        runner=fake_run,
        tmux_lister=lambda: [(100, "%9")],
        ppid_of=lambda pid: 100 if pid == 200 else 1,
        state_dir=str(tmp_path),
        enter_delay=0.0,
    )

    cv = ctl.status("claude", "s1", state="waiting",
                    last_event_kind="permission_request",
                    alive=True, pid=200, capture_approval=True)
    assert cv["channel"] == "tmux"
    assert cv["can_send"] is False
    assert cv["can_approve"] is True
    assert cv["can_interrupt"] is True
    assert cv["can_stop"] is True
    assert "Allow Bash" in cv["approval_text"]

    # Approve via Enter
    r = ctl.approve("claude", "s1", "accept", cv)
    assert r["choice"] == "accept"
    assert ["tmux", "send-keys", "-t", "%9", "Enter"] in calls

    # Approve via 'y'
    r2 = ctl.approve("claude", "s1", "y", cv)
    assert r2["choice"] == "y"
    assert ["tmux", "send-keys", "-t", "%9", "-l", "--", "y"] in calls

    # Reject via Escape
    r3 = ctl.approve("claude", "s1", "reject", cv)
    assert r3["choice"] == "reject"
    assert ["tmux", "send-keys", "-t", "%9", "Escape"] in calls

    # Invalid choice
    with pytest.raises(ControlError):
        ctl.approve("claude", "s1", "bogus", cv)

    # Interrupt Ctrl-C
    ri = ctl.interrupt("claude", "s1", cv)
    assert ri["key"] == "C-c"
    assert ["tmux", "send-keys", "-t", "%9", "C-c"] in calls

    # Stop pane
    rs = ctl.stop("claude", "s1", cv)
    assert rs["action"] == "stop"
    assert ["tmux", "kill-pane", "-t", "%9"] in calls


def test_control_tmux_inflight_unlocks_early_on_turn_end(tmp_path):
    now_m = [100.0]
    ctl = Controller(
        runner=lambda argv: _ok(),
        tmux_lister=lambda: [(100, "%9")],
        ppid_of=lambda pid: 100 if pid == 200 else 1,
        clock=lambda: now_m[0],
        state_dir=str(tmp_path),
        enter_delay=0.0,
        in_flight_ttl=15.0,
    )
    cv = ctl.status("kimi", "s1", state="waiting",
                    last_event_kind="assistant_turn_end",
                    alive=True, pid=200)
    assert cv["can_send"] is True
    ctl.send("kimi", "s1", "hi", cv, str(tmp_path))

    # Immediately after send (same/old updated_at): still locked
    cv_locked = ctl.status("kimi", "s1", state="waiting",
                           last_event_kind="assistant_turn_end",
                           alive=True, pid=200, updated_at=1000)
    assert cv_locked["can_send"] is False
    assert "上一条" in cv_locked["reason"]

    # Once log advances past send time and settles to waiting + turn_end,
    # unlocks immediately without waiting out the 15s TTL!
    now_m[0] = 104.0
    cv_ready = ctl.status("kimi", "s1", state="waiting",
                          last_event_kind="assistant_turn_end",
                          alive=True, pid=200,
                          updated_at=int(time.time() * 1000) + 5000)
    assert cv_ready["can_send"] is True


def test_control_interrupt_and_stop_resume_subprocess(tmp_path):
    terminated = []

    class FakeProc:
        def poll(self):
            return None if not terminated else 0

        def terminate(self):
            terminated.append(True)

    ctl = Controller(
        which=lambda b: "/usr/bin/" + b,
        popen=lambda *a, **kw: FakeProc(),
        state_dir=str(tmp_path),
    )
    cv = ctl.status("codex", "s2", state="done_unread",
                    last_event_kind="assistant_turn_end", alive=False)
    assert cv["can_send"] is True
    ctl.send("codex", "s2", "hello", cv, str(tmp_path))

    # While resume is running, can_interrupt and can_stop are True
    cv2 = ctl.status("codex", "s2", state="running",
                     last_event_kind="user_prompt", alive=False)
    assert cv2["can_interrupt"] is True
    assert cv2["can_stop"] is True

    res = ctl.interrupt("codex", "s2", cv2)
    assert res["channel"] == "resume"
    assert terminated == [True]


# ---- Launcher with worktree & title --------------------------------------

def test_launcher_with_worktree_and_title(tmp_path):
    repo = tmp_path / "proj"
    repo.mkdir()
    env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t",
               GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@t")
    subprocess.run(["git", "init", "-b", "main", str(repo)],
                   check=True, capture_output=True)
    (repo / "a.txt").write_text("1\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "a.txt"],
                   check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "init"],
                   check=True, capture_output=True, env=env)

    tmux_cmds = []

    def runner(argv, timeout=15):
        if argv[0].endswith("git"):
            return subprocess.run(argv, capture_output=True, text=True,
                                  timeout=timeout)
        tmux_cmds.append(argv)
        return _ok(stdout="4242 %5\n")

    lau = Launcher(
        which=lambda b: "/usr/bin/" + b if b != "git" else
        subprocess.run(["which", "git"], capture_output=True, text=True).stdout.strip(),
        runner=runner,
        spawn_thread=lambda fn: None,
        state_dir=str(tmp_path / "sbstate"),
    )
    rec = lau.launch("claude", str(repo), prompt="fix tests",
                     worktree=True, branch="feat/wt-test", title="Fix Tests")
    assert rec["worktree"] is True
    assert rec["worktree_branch"] == "feat/wt-test"
    assert rec["title"] == "Fix Tests"
    assert rec["project_path"] == os.path.realpath(str(repo))
    assert rec["cwd"] != rec["project_path"]
    assert os.path.isdir(rec["cwd"])
    assert tmux_cmds and rec["cwd"] in tmux_cmds[0]

    # Cleanup
    wt_mod.remove_worktree(rec["cwd"], force=True)


# ---- SSE EventBroker -----------------------------------------------------

def test_event_broker_fingerprint_and_push():
    state = {"v": 1, "sessions": [
        {"host": "local", "tool": "claude", "id": "s1", "state": "running",
         "updated_at": 1000, "last_event_kind": "tool_call", "title": ""}
    ], "projects": [], "hosts": [], "control_settings": {}, "liveness": "ps"}

    def scan():
        return {"now": int(time.time() * 1000),
                "sessions": [dict(s) for s in state["sessions"]],
                "projects": [], "hosts": [], "control_settings": {},
                "liveness": "ps"}

    # Fingerprint ignores wall-clock `now`
    fp1, _ = board_fingerprint(scan())
    time.sleep(0.01)
    fp2, _ = board_fingerprint(scan())
    assert fp1 == fp2

    broker = EventBroker(scan, poll_interval=0.05)
    q, init = broker.subscribe()
    try:
        assert init is not None
        assert init["sessions"][0]["state"] == "running"

        # Mutate session and notify -> immediate push with changed_keys
        state["sessions"][0]["state"] = "waiting"
        state["sessions"][0]["title"] = "Updated"
        broker.notify()
        chunk = q.get(timeout=2.0)
        text = chunk.decode("utf-8")
        assert text.startswith("event: board\ndata: ")
        assert '"waiting"' in text
        assert '"local/claude/s1"' in text
    finally:
        broker.unsubscribe(q)
        broker.close()


def test_format_sse_and_static_regex():
    out = format_sse("board", {"ok": True}).decode("utf-8")
    assert out == 'event: board\ndata: {"ok": true}\n\n'
    assert SAFE_STATIC_RE.match("workbench.css")
    assert SAFE_STATIC_RE.match("workbench.js")
    assert not SAFE_STATIC_RE.match("../server.py")
    assert not SAFE_STATIC_RE.match("sub/workbench.js")
    assert not SAFE_STATIC_RE.match("secret.json")


# ---- Dashboard metadata & actions ----------------------------------------

def test_dashboard_meta_and_decorate(tmp_path):
    fixtures = os.path.join(os.path.dirname(__file__), "fixtures")
    roots = {"claude": os.path.join(fixtures, "claude"),
             "codex": os.path.join(fixtures, "codex"),
             "kimi": os.path.join(fixtures, "kimi")}
    store = StateStore(str(tmp_path / "state.json"))
    dash = Dashboard(roots, store, liveness=None)

    board = dash.scan()
    assert board["sessions"]
    first = board["sessions"][0]
    status, payload = dash.host_session_post(
        "local", first["tool"], first["id"], "meta",
        {"title": "Refactor Core", "tags": ["core", "v2"], "note": "Watch tests"})
    assert status == 200 and payload["ok"] is True

    board2 = dash.scan()
    updated = [s for s in board2["sessions"]
               if s["tool"] == first["tool"] and s["id"] == first["id"]][0]
    assert updated["title"] == "Refactor Core"
    assert updated["tags"] == ["core", "v2"]
    assert updated["note"] == "Watch tests"
    dash.events.close()


def test_http_static_and_sse_endpoints(tmp_path):
    import http.client
    import threading
    from sessionboard.server import build_server

    fixtures = os.path.join(os.path.dirname(__file__), "fixtures")
    roots = {"claude": os.path.join(fixtures, "claude"),
             "codex": os.path.join(fixtures, "codex"),
             "kimi": os.path.join(fixtures, "kimi")}
    store = StateStore(str(tmp_path / "state.json"))
    dash = Dashboard(roots, store, liveness=None)
    token = "test-tok-123"
    httpd = build_server("127.0.0.1", 0, dash, token)
    port = httpd.server_address[1]
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    try:
        hdrs = {"Authorization": f"Bearer {token}"}
        # Static assets served with auth
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        conn.request("GET", "/static/workbench.css", headers=hdrs)
        r = conn.getresponse()
        body = r.read().decode("utf-8")
        assert r.status == 200
        assert "text/css" in r.getheader("Content-Type", "")
        assert "#split-pane" in body

        conn.request("GET", "/static/workbench.js", headers=hdrs)
        r = conn.getresponse()
        body = r.read().decode("utf-8")
        assert r.status == 200
        assert "javascript" in r.getheader("Content-Type", "")
        assert "EventSource" in body

        # Path traversal rejected
        conn.request("GET", "/static/../server.py", headers=hdrs)
        r = conn.getresponse()
        r.read()
        assert r.status == 404
        conn.close()

        # SSE stream returns initial board event
        conn2 = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        conn2.request("GET", "/api/events", headers=hdrs)
        r2 = conn2.getresponse()
        assert r2.status == 200
        assert "text/event-stream" in r2.getheader("Content-Type", "")
        line1 = r2.readline().decode("utf-8")
        line2 = r2.readline().decode("utf-8")
        assert line1.strip() == "event: board"
        assert line2.startswith("data: {")
        assert '"sessions"' in line2
        conn2.close()
    finally:
        httpd.shutdown()
        httpd.server_close()
