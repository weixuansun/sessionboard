import http.client
import json
import os
import stat
import threading

import pytest

from conftest import CLAUDE_ROOT, CODEX_ROOT, KIMI_ROOT, BASE_MS

from sessionboard.server import Dashboard, build_server, load_or_create_token
from sessionboard.store import StateStore
from sessionboard.summarizer import Summarizer

TOKEN = "test-token-123"

NOW = BASE_MS + 10_000  # demo-style: just after the latest fixture event


@pytest.fixture()
def server(tmp_path):
    store = StateStore(str(tmp_path / "state.json"))
    dash = Dashboard(
        {"claude": CLAUDE_ROOT, "codex": CODEX_ROOT, "kimi": KIMI_ROOT},
        store, liveness=None, now_fn=lambda: NOW)
    httpd = build_server("127.0.0.1", 0, dash, TOKEN)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    port = httpd.server_address[1]
    yield port, store
    httpd.shutdown()
    httpd.server_close()


@pytest.fixture()
def noauth_server(tmp_path):
    store = StateStore(str(tmp_path / "state.json"))
    dash = Dashboard({"claude": CLAUDE_ROOT, "codex": CODEX_ROOT,
                      "kimi": KIMI_ROOT},
                     store, liveness=None, now_fn=lambda: NOW)
    httpd = build_server("127.0.0.1", 0, dash, None)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield httpd.server_address[1]
    httpd.shutdown()
    httpd.server_close()


def req(port, method, path, headers=None, body=None):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    payload = json.dumps(body) if body is not None else None
    h = dict(headers or {})
    if payload is not None:
        h["Content-Type"] = "application/json"
    conn.request(method, path, body=payload, headers=h)
    res = conn.getresponse()
    data = res.read()
    conn.close()
    return res.status, dict(res.getheaders()), data


def bearer():
    return {"Authorization": f"Bearer {TOKEN}"}


# ------------------------------------------------------------------- auth

def test_api_401_without_token(server):
    port, _ = server
    status, _, data = req(port, "GET", "/api/sessions")
    assert status == 401
    assert json.loads(data) == {"error": "unauthorized"}


def test_page_401_without_token_html(server):
    port, _ = server
    status, _, data = req(port, "GET", "/",
                          headers={"Accept": "text/html"})
    assert status == 401
    assert b"token" in data.lower()
    assert b"<html" in data.lower()


def test_401_wrong_token(server):
    port, _ = server
    status, _, _ = req(port, "GET", "/api/sessions",
                       headers={"Authorization": "Bearer nope"})
    assert status == 401
    status, _, _ = req(port, "GET", "/api/sessions?token=nope")
    assert status == 401


def test_200_with_bearer(server):
    port, _ = server
    status, _, data = req(port, "GET", "/api/sessions", headers=bearer())
    assert status == 200
    payload = json.loads(data)
    assert payload["liveness"] == "heuristic"
    assert payload["now"] == NOW
    assert len(payload["sessions"]) == 6


def test_query_token_redirects_and_sets_cookie(server):
    port, _ = server
    status, headers, _ = req(port, "GET", "/?token=" + TOKEN)
    assert status == 302
    assert headers["Location"] == "/"
    cookie = headers["Set-Cookie"]
    assert "sb_token=" + TOKEN in cookie
    assert "HttpOnly" in cookie
    assert "SameSite=Strict" in cookie
    # the cookie alone now authorizes requests
    status, _, data = req(port, "GET", "/api/sessions",
                          headers={"Cookie": f"sb_token={TOKEN}"})
    assert status == 200


def test_no_auth_mode(noauth_server):
    status, _, data = req(noauth_server, "GET", "/api/sessions")
    assert status == 200
    assert len(json.loads(data)["sessions"]) == 6


def test_post_foreign_origin_rejected(server):
    port, _ = server
    headers = bearer()
    headers["Origin"] = "http://evil.example.com"
    status, _, _ = req(port, "POST",
                       "/api/sessions/claude/x/collapse",
                       headers=headers, body={})
    assert status == 403


def test_token_file_created_0600_and_reused(tmp_path):
    path = str(tmp_path / "sub" / "token")
    t1 = load_or_create_token(path)
    assert t1
    mode = stat.S_IMODE(os.stat(path).st_mode)
    assert mode == 0o600
    t2 = load_or_create_token(path)
    assert t1 == t2  # reused on second start


# ------------------------------------------------------------ API behavior

def test_states_across_fixtures(server):
    port, _ = server
    _, _, data = req(port, "GET", "/api/sessions", headers=bearer())
    states = {s["id"]: s["state"]
              for s in json.loads(data)["sessions"]}
    assert states["session_k2222222-0000-4000-8000-000000000022"] == "running"
    assert states["bbbb2222-0000-4000-8000-000000000002"] == "running"
    assert states["aaaa1111-0000-4000-8000-000000000001"] == "waiting"
    assert states["cccc3333-0000-4000-8000-000000000003"] == "waiting"
    assert states["dddd4444-0000-4000-8000-000000000004"] == "idle"
    assert states["session_k1111111-0000-4000-8000-000000000011"] == \
        "done_unread"


def test_unread_hours_exposed_and_enforced(tmp_path):
    # the old fixture session is 3 h stale; a 1 h unread window must
    # push it straight to history instead of done_unread
    store = StateStore(str(tmp_path / "state.json"))
    dash = Dashboard({"claude": CLAUDE_ROOT, "codex": CODEX_ROOT,
                      "kimi": KIMI_ROOT},
                     store, liveness=None, now_fn=lambda: NOW,
                     unread_hours=1)
    httpd = build_server("127.0.0.1", 0, dash, TOKEN)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        port = httpd.server_address[1]
        _, _, data = req(port, "GET", "/api/sessions", headers=bearer())
        payload = json.loads(data)
        assert payload["unread_hours"] == 1
        states = {s["id"]: s["state"] for s in payload["sessions"]}
        assert states["session_k1111111-0000-4000-8000-000000000011"] == \
            "history"
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_default_unread_hours_reported(server):
    port, _ = server
    _, _, data = req(port, "GET", "/api/sessions", headers=bearer())
    assert json.loads(data)["unread_hours"] == 24.0


def test_detail_includes_state_alive_liveness(server):
    port, _ = server
    sid = "session_k1111111-0000-4000-8000-000000000011"
    status, _, data = req(port, "GET", f"/api/sessions/kimi/{sid}",
                          headers=bearer())
    assert status == 200
    payload = json.loads(data)
    assert payload["state"] == "done_unread"
    assert payload["alive"] is None          # heuristic mode: unknown
    assert payload["liveness"] == "heuristic"
    sid2 = "aaaa1111-0000-4000-8000-000000000001"
    _, _, data = req(port, "GET", f"/api/sessions/claude/{sid2}",
                     headers=bearer())
    assert json.loads(data)["state"] == "waiting"


def test_redirect_preserves_path_and_query(server):
    port, _ = server
    status, headers, _ = req(
        port, "GET", "/api/sessions?token=" + TOKEN + "&foo=bar&foo=baz")
    assert status == 302
    assert headers["Location"] == "/api/sessions?foo=bar&foo=baz"
    status, headers, _ = req(port, "GET", "/?x=1&token=" + TOKEN)
    assert status == 302
    assert headers["Location"] == "/?x=1"


def test_full_workflow_marks_seen(server):
    port, store = server
    sid = "session_k1111111-0000-4000-8000-000000000011"
    status, _, data = req(port, "GET", f"/api/sessions/kimi/{sid}",
                          headers=bearer())
    assert status == 200
    payload = json.loads(data)
    assert payload["turns"][0]["prompt"] == "Reply with exactly: ok"
    assert store.get("kimi", sid)["seen_at"] == NOW
    # and it is history now, not unread
    _, _, data = req(port, "GET", "/api/sessions", headers=bearer())
    states = {s["id"]: s["state"]
              for s in json.loads(data)["sessions"]}
    assert states[sid] == "history"


def test_full_404(server):
    port, _ = server
    status, _, _ = req(port, "GET", "/api/sessions/kimi/nope",
                       headers=bearer())
    assert status == 404


def test_seen_endpoint(server):
    port, store = server
    sid = "dddd4444-0000-4000-8000-000000000004"
    status, _, data = req(port, "POST", f"/api/sessions/codex/{sid}/seen",
                          headers=bearer(), body={})
    assert status == 200
    assert json.loads(data)["ok"] is True
    assert store.get("codex", sid)["seen_at"] == NOW


def test_collapse_and_pin(server):
    port, store = server
    sid = "aaaa1111-0000-4000-8000-000000000001"
    req(port, "POST", f"/api/sessions/claude/{sid}/collapse",
        headers=bearer(), body={"value": True})
    _, _, data = req(port, "GET", "/api/sessions", headers=bearer())
    entry = {s["id"]: s for s in json.loads(data)["sessions"]}[sid]
    assert entry["state"] == "history"
    assert entry["collapsed"] is True
    # pin back to canvas: clears collapsed, sets pinned
    req(port, "POST", f"/api/sessions/claude/{sid}/pin",
        headers=bearer(), body={"value": True})
    _, _, data = req(port, "GET", "/api/sessions", headers=bearer())
    entry = {s["id"]: s for s in json.loads(data)["sessions"]}[sid]
    assert entry["pinned"] is True
    assert entry["collapsed"] is False
    assert entry["state"] == "waiting"


def test_state_file_persisted(tmp_path):
    path = str(tmp_path / "state.json")
    store = StateStore(path)
    store.mark_seen("claude", "x", 123)
    store.set_collapsed("claude", "x", True)
    store2 = StateStore(path)
    meta = store2.get("claude", "x")
    assert meta["seen_at"] == 123
    assert meta["collapsed"] is True


# ------------------------------------------------------- AI summary layer

FAKE_SUMMARY = "正在添加解析器测试，12 个测试已通过。"


@pytest.fixture()
def ai_server(tmp_path):
    store = StateStore(str(tmp_path / "state.json"))
    calls = []

    def transport(api_key, model, base_url, messages, timeout):
        calls.append(messages)
        return FAKE_SUMMARY

    sm = Summarizer(api_key="sk-apitest",
                    cache_path=str(tmp_path / "summaries.json"),
                    min_interval_s=0, transport=transport)
    dash = Dashboard(
        {"claude": CLAUDE_ROOT, "codex": CODEX_ROOT, "kimi": KIMI_ROOT},
        store, liveness=None, now_fn=lambda: NOW, summarizer=sm)
    httpd = build_server("127.0.0.1", 0, dash, TOKEN)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield httpd.server_address[1], sm, calls
    httpd.shutdown()
    httpd.server_close()


def test_summary_top_level_and_session_fields(ai_server):
    port, sm, _ = ai_server
    status, _, data = req(port, "GET", "/api/sessions", headers=bearer())
    assert status == 200
    payload = json.loads(data)
    assert payload["summary"] == {"enabled": True, "model": "deepseek-flash"}
    for s in payload["sessions"]:
        assert "ai_summary" in s
    assert sm.flush()
    # second poll: the active sessions now have generated text
    _, _, data = req(port, "GET", "/api/sessions", headers=bearer())
    by_id = {s["id"]: s for s in json.loads(data)["sessions"]}
    live = by_id["session_k2222222-0000-4000-8000-000000000022"]["ai_summary"]
    assert live["text"] == FAKE_SUMMARY
    assert live["status"] == "ok"
    assert live["stale"] is False
    assert live["generated_at"] > 0


def test_summary_disabled_by_default(server):
    port, _ = server
    _, _, data = req(port, "GET", "/api/sessions", headers=bearer())
    payload = json.loads(data)
    assert payload["summary"] == {"enabled": False, "model": None}
    for s in payload["sessions"]:
        assert s["ai_summary"] is None


def test_history_sessions_are_not_summarised(ai_server):
    port, sm, calls = ai_server
    # collapse one active session to history, then poll
    req(port, "POST",
        "/api/sessions/claude/bbbb2222-0000-4000-8000-000000000002/collapse",
        headers=bearer(), body={"value": True})
    req(port, "GET", "/api/sessions", headers=bearer())
    assert sm.flush()
    _, _, data = req(port, "GET", "/api/sessions", headers=bearer())
    by_id = {s["id"]: s for s in json.loads(data)["sessions"]}
    hist = by_id["bbbb2222-0000-4000-8000-000000000002"]
    assert hist["state"] == "history"
    assert hist["ai_summary"] is None
    # and the model was never asked about its prompt
    for messages in calls:
        user_text = messages[1]["content"]
        assert "Refactor the CLI" not in user_text


def test_full_endpoint_includes_ai_summary(ai_server):
    port, sm, _ = ai_server
    sid = "session_k2222222-0000-4000-8000-000000000022"
    req(port, "GET", "/api/sessions", headers=bearer())  # enqueue via poll
    assert sm.flush()
    status, _, data = req(port, "GET", f"/api/sessions/kimi/{sid}",
                          headers=bearer())
    assert status == 200
    payload = json.loads(data)
    assert payload["ai_summary"]["text"] == FAKE_SUMMARY
    assert payload["ai_summary"]["status"] == "ok"


def test_summary_input_is_bounded(ai_server):
    port, sm, calls = ai_server
    req(port, "GET", "/api/sessions", headers=bearer())
    assert sm.flush()
    assert calls
    for messages in calls:
        assert messages[0]["role"] == "system"
        assert len(messages[1]["content"]) <= 4000


# ------------------------------------------------------------ chat control

def _write_kimi_session(root, sid, cwd, updated_at, running=False):
    import json as _json
    sdir = os.path.join(root, "sessions", "wd_t", sid)
    os.makedirs(os.path.join(sdir, "agents", "main"), exist_ok=True)
    state = {"id": sid, "cwd": cwd, "createdAt": updated_at - 1000,
             "updatedAt": updated_at,
             "agents": {"main": {"type": "main"}}}
    with open(os.path.join(sdir, "state.json"), "w") as f:
        _json.dump(state, f)
    lines = [
        {"type": "turn.prompt", "input": [{"type": "text", "text": "hi"}],
         "origin": {"kind": "user"}, "time": updated_at - 500},
    ]
    if running:
        lines.append({"type": "context.append_loop_event",
                      "event": {"type": "tool.call", "name": "Bash",
                                "args": {"command": "ls"}, "toolCallId": "t1"},
                      "time": updated_at})
    else:
        lines.append({"type": "turn.ended", "reason": "completed",
                      "time": updated_at})
    with open(os.path.join(sdir, "agents", "main", "wire.jsonl"), "w") as f:
        for line in lines:
            f.write(_json.dumps(line) + "\n")
    with open(os.path.join(root, "session_index.jsonl"), "a") as f:
        f.write(_json.dumps({"sessionId": sid,
                             "sessionDir": os.path.join("sessions", "wd_t",
                                                        sid),
                             "workDir": cwd}) + "\n")


@pytest.fixture()
def send_server(tmp_path):
    from sessionboard.control import Controller
    from sessionboard.liveness import Liveness

    kimi_root = tmp_path / "kimi"
    kimi_root.mkdir()
    _write_kimi_session(str(kimi_root), "session_dead1", "/tmp",
                        NOW - 3 * 3600_000)          # done_unread
    _write_kimi_session(str(kimi_root), "session_live1", "/tmp",
                        NOW, running=True)           # running

    popens = []

    class FakeProc:
        def __init__(self, argv, **kw):
            self.argv = argv
            self.kw = kw

        def poll(self):
            return None                      # still running

    ctl = Controller(
        bins={"claude": "claude", "codex": "codex", "kimi": "kimi"},
        resume_args={"claude": ["--permission-mode", "default"],
                     "codex": ["--sandbox", "workspace-write"], "kimi": []},
        state_dir=str(tmp_path),
        which=lambda name: "/usr/bin/" + name,
        runner=lambda argv: type("R", (), {"returncode": 0})(),
        popen=lambda argv, **kw: popens.append((argv, kw))
        or FakeProc(argv, **kw),
        tmux_lister=lambda: [],
        ppid_of=lambda pid: None)
    # ps mode: live1 has a matching process, everything else is dead
    lv = Liveness(ps_provider=lambda: [(999, "kimi-code -S session_live1")],
                  cwd_resolver=lambda pid: None)
    store = StateStore(str(tmp_path / "state.json"))
    dash = Dashboard({"claude": CLAUDE_ROOT, "codex": CODEX_ROOT,
                      "kimi": str(kimi_root)},
                     store, liveness=lv, now_fn=lambda: NOW, controller=ctl)
    httpd = build_server("127.0.0.1", 0, dash, TOKEN)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield httpd.server_address[1], popens
    httpd.shutdown()
    httpd.server_close()


def test_send_requires_auth(send_server):
    port, _ = send_server
    status, _, _ = req(port, "POST", "/api/sessions/kimi/session_dead1/send",
                       body={"prompt": "hi"})
    assert status == 401


def test_send_foreign_origin_rejected(send_server):
    port, _ = send_server
    headers = bearer()
    headers["Origin"] = "http://evil.example.com"
    status, _, _ = req(port, "POST", "/api/sessions/kimi/session_dead1/send",
                       headers=headers, body={"prompt": "hi"})
    assert status == 403


def test_send_resume_success_and_inflight(send_server):
    port, popens = send_server
    status, _, data = req(port, "POST",
                          "/api/sessions/kimi/session_dead1/send",
                          headers=bearer(), body={"prompt": "继续修复"})
    assert status == 200
    payload = json.loads(data)
    assert payload["ok"] is True
    assert payload["channel"] == "resume"
    assert popens
    argv, kw = popens[0]
    assert argv == ["/usr/bin/kimi", "-S", "session_dead1", "--prompt=继续修复"]
    assert kw["start_new_session"] is True
    assert kw["cwd"] == "/tmp"
    # second send while the resume process is alive -> refused
    status, _, data = req(port, "POST",
                          "/api/sessions/kimi/session_dead1/send",
                          headers=bearer(), body={"prompt": "again"})
    assert status == 409
    assert "上一条" in json.loads(data)["error"]


def test_send_running_refused(send_server):
    port, _ = send_server
    status, _, data = req(port, "POST",
                          "/api/sessions/kimi/session_live1/send",
                          headers=bearer(), body={"prompt": "hi"})
    assert status == 409
    assert "正在运行" in json.loads(data)["error"]


def test_send_permission_request_refused(send_server):
    port, _ = send_server
    sid = "cccc3333-0000-4000-8000-000000000003"
    status, _, data = req(port, "POST", f"/api/sessions/codex/{sid}/send",
                          headers=bearer(), body={"prompt": "hi"})
    assert status == 409
    assert "批准" in json.loads(data)["error"]


def test_send_validation(send_server):
    port, _ = send_server
    status, _, _ = req(port, "POST", "/api/sessions/kimi/session_dead1/send",
                       headers=bearer(), body={"prompt": "   "})
    assert status == 400
    status, _, data = req(port, "POST",
                          "/api/sessions/kimi/session_dead1/send",
                          headers=bearer(), body={"prompt": "x" * 8001})
    assert status == 400
    assert "8000" in json.loads(data)["error"]


def test_send_disabled_server(tmp_path):
    from sessionboard.control import Controller
    store = StateStore(str(tmp_path / "state.json"))
    ctl = Controller(disabled=True, state_dir=str(tmp_path))
    dash = Dashboard({"claude": CLAUDE_ROOT, "codex": CODEX_ROOT,
                      "kimi": KIMI_ROOT},
                     store, liveness=None, now_fn=lambda: NOW, controller=ctl)
    httpd = build_server("127.0.0.1", 0, dash, TOKEN)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        port = httpd.server_address[1]
        status, _, data = req(
            port, "POST",
            "/api/sessions/claude/aaaa1111-0000-4000-8000-000000000001/send",
            headers=bearer(), body={"prompt": "hi"})
        assert status == 403
        assert "只读模式" in json.loads(data)["error"]
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_control_in_full_endpoint(send_server):
    port, _ = send_server
    status, _, data = req(port, "GET", "/api/sessions/kimi/session_dead1",
                          headers=bearer())
    assert status == 200
    ctl = json.loads(data)["control"]
    assert ctl["enabled"] is True
    assert ctl["channel"] == "resume"
    assert ctl["can_send"] is True
    assert "kimi -p" in ctl["mode"]
    assert ctl["pane"] is None
    # a running session cannot be sent to
    _, _, data = req(port, "GET", "/api/sessions/kimi/session_live1",
                     headers=bearer())
    ctl = json.loads(data)["control"]
    assert ctl["can_send"] is False
    assert "正在运行" in ctl["reason"]


def test_control_disabled_without_controller(server):
    port, _ = server
    sid = "aaaa1111-0000-4000-8000-000000000001"
    _, _, data = req(port, "GET", f"/api/sessions/claude/{sid}",
                     headers=bearer())
    ctl = json.loads(data)["control"]
    assert ctl["channel"] == "disabled"
    assert ctl["can_send"] is False


# ------------------------------------------------------- full-access API

def test_control_settings_defaults(server):
    # server fixture has no controller: send disabled, toggles off
    port, _ = server
    _, _, data = req(port, "GET", "/api/sessions", headers=bearer())
    cs = json.loads(data)["control_settings"]
    assert cs["send_enabled"] is False
    assert cs["full_access_allowed"] is False
    assert cs["full_access"] == {"claude": False, "codex": False,
                                 "kimi": False}


def test_full_access_toggle_flow(send_server):
    port, _ = send_server
    # default off
    _, _, data = req(port, "GET", "/api/sessions", headers=bearer())
    cs = json.loads(data)["control_settings"]
    assert cs["send_enabled"] is True
    assert cs["full_access_allowed"] is True
    assert cs["full_access"]["claude"] is False
    # turn on
    status, _, data = req(port, "POST", "/api/settings/full-access",
                          headers=bearer(),
                          body={"tool": "claude", "enabled": True})
    assert status == 200
    assert json.loads(data)["full_access"]["claude"] is True
    _, _, data = req(port, "GET", "/api/sessions", headers=bearer())
    assert json.loads(data)["control_settings"]["full_access"]["claude"] \
        is True
    # back off
    status, _, data = req(port, "POST", "/api/settings/full-access",
                          headers=bearer(),
                          body={"tool": "claude", "enabled": False})
    assert status == 200
    assert json.loads(data)["full_access"]["claude"] is False


def test_full_access_toggle_persisted(tmp_path):
    from sessionboard.store import StateStore as SS
    path = str(tmp_path / "state.json")
    store = SS(path)
    assert store.get_settings()["full_access"] == {}
    assert store.is_full_access("claude") is False
    store.set_full_access("claude", True)
    store2 = SS(path)
    assert store2.is_full_access("claude") is True
    assert store2.is_full_access("kimi") is False


def test_full_access_settings_auth_and_origin(send_server):
    port, _ = send_server
    status, _, _ = req(port, "POST", "/api/settings/full-access",
                       body={"tool": "claude", "enabled": True})
    assert status == 401
    headers = bearer()
    headers["Origin"] = "http://evil.example.com"
    status, _, _ = req(port, "POST", "/api/settings/full-access",
                       headers=headers,
                       body={"tool": "claude", "enabled": True})
    assert status == 403


def test_full_access_unknown_tool(send_server):
    port, _ = send_server
    status, _, data = req(port, "POST", "/api/settings/full-access",
                          headers=bearer(),
                          body={"tool": "emacs", "enabled": True})
    assert status == 400
    assert "未知工具" in json.loads(data)["error"]


def _settings_server(tmp_path, ctl):
    store = StateStore(str(tmp_path / "state.json"))
    dash = Dashboard({"claude": CLAUDE_ROOT, "codex": CODEX_ROOT,
                      "kimi": KIMI_ROOT},
                     store, liveness=None, now_fn=lambda: NOW, controller=ctl)
    httpd = build_server("127.0.0.1", 0, dash, TOKEN)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return httpd, httpd.server_address[1]


def test_full_access_settings_refused_when_disabled(tmp_path):
    from sessionboard.control import Controller
    # --no-send
    httpd, port = _settings_server(
        tmp_path, Controller(disabled=True, state_dir=str(tmp_path)))
    try:
        status, _, data = req(port, "POST", "/api/settings/full-access",
                              headers=bearer(),
                              body={"tool": "claude", "enabled": True})
        assert status == 403
    finally:
        httpd.shutdown()
        httpd.server_close()
    # --no-full-access
    httpd, port = _settings_server(
        tmp_path, Controller(state_dir=str(tmp_path),
                             full_access_enabled=False))
    try:
        status, _, data = req(port, "POST", "/api/settings/full-access",
                              headers=bearer(),
                              body={"tool": "claude", "enabled": True})
        assert status == 403
        assert "禁用" in json.loads(data)["error"]
        _, _, data = req(port, "GET", "/api/sessions", headers=bearer())
        cs = json.loads(data)["control_settings"]
        assert cs["full_access_allowed"] is False
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_full_access_resume_argv_via_api(tmp_path):
    from sessionboard.control import Controller
    from sessionboard.liveness import Liveness

    kimi_root = tmp_path / "kimi"
    kimi_root.mkdir()
    _write_kimi_session(str(kimi_root), "session_dead1", "/tmp",
                        NOW - 3 * 3600_000)
    popens = []

    class FakeProc:
        def __init__(self, argv, **kw):
            self.argv = argv

        def poll(self):
            return None

    store = StateStore(str(tmp_path / "state.json"))
    store.set_full_access("kimi", True)      # kimi: argv must not change
    ctl = Controller(
        bins={"kimi": "kimi"}, state_dir=str(tmp_path),
        which=lambda name: "/usr/bin/" + name,
        popen=lambda argv, **kw: popens.append(argv) or FakeProc(argv),
        tmux_lister=lambda: [], ppid_of=lambda pid: None,
        full_access_getter=store.is_full_access)
    lv = Liveness(ps_provider=lambda: [], cwd_resolver=lambda pid: None)
    dash = Dashboard({"kimi": str(kimi_root)}, store, liveness=lv,
                     now_fn=lambda: NOW, controller=ctl)
    httpd = build_server("127.0.0.1", 0, dash, TOKEN)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        port = httpd.server_address[1]
        status, _, _ = req(port, "POST",
                           "/api/sessions/kimi/session_dead1/send",
                           headers=bearer(), body={"prompt": "hi"})
        assert status == 200
        assert popens[0] == ["/usr/bin/kimi", "-S", "session_dead1",
                             "--prompt=hi"]          # unchanged by the toggle
    finally:
        httpd.shutdown()
        httpd.server_close()


# --------------------------------------------------------- slash commands

def test_slash_commands_in_detail(send_server):
    port, _ = send_server
    _, _, data = req(port, "GET", "/api/sessions/kimi/session_dead1",
                     headers=bearer())
    cmds = json.loads(data)["slash_commands"]
    names = {c["name"] for c in cmds}
    assert "/goal" in names and "/plan" in names
    assert all(c["headless"] is False for c in cmds)


def test_resume_refuses_non_headless_slash(send_server):
    port, _ = send_server
    status, _, data = req(port, "POST",
                          "/api/sessions/kimi/session_dead1/send",
                          headers=bearer(), body={"prompt": "/plan on"})
    assert status == 400
    assert "仅 tmux 会话可用" in json.loads(data)["error"]


def test_resume_allows_unknown_slash_text(send_server):
    port, _ = send_server
    # unknown /-text is sent as a regular message (documented behaviour)
    status, _, _ = req(port, "POST",
                       "/api/sessions/kimi/session_dead1/send",
                       headers=bearer(),
                       body={"prompt": "/not-a-command hi"})
    assert status == 200


def test_tmux_allows_slash_command(tmp_path):
    from sessionboard.control import Controller
    from sessionboard.liveness import Liveness

    kimi_root = tmp_path / "kimi"
    kimi_root.mkdir()
    _write_kimi_session(str(kimi_root), "session_tm1", "/tmp",
                        NOW - 60_000)                # waiting (alive)
    runs = []

    class R:
        returncode = 0

    ctl = Controller(
        bins={"kimi": "kimi"}, state_dir=str(tmp_path),
        which=lambda name: "/usr/bin/" + name,
        runner=lambda argv: runs.append(argv) or R(),
        tmux_lister=lambda: [(10, "%1")],
        ppid_of=lambda pid: {999: 10}.get(pid))
    # session_tm1 has a live process inside tmux pane %1
    lv = Liveness(ps_provider=lambda: [(999, "kimi-code -S session_tm1")],
                  cwd_resolver=lambda pid: None)
    store = StateStore(str(tmp_path / "state.json"))
    # mark it seen so it is waiting, not done_unread... (dead? no: alive)
    dash = Dashboard({"kimi": str(kimi_root)}, store, liveness=lv,
                     now_fn=lambda: NOW, controller=ctl)
    httpd = build_server("127.0.0.1", 0, dash, TOKEN)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        port = httpd.server_address[1]
        # session_tm1's last event is turn.ended (not running), alive ->
        # tmux channel; slash commands are allowed there
        status, _, data = req(port, "POST",
                              "/api/sessions/kimi/session_tm1/send",
                              headers=bearer(), body={"prompt": "/plan on"})
        assert status == 200, data
        assert runs[0][:6] == ["tmux", "send-keys", "-t", "%1", "-l", "--"]
        assert runs[0][6] == "/plan on"
    finally:
        httpd.shutdown()
        httpd.server_close()


# ------------------------------------------------------------- port file

def test_port_file_written(tmp_path):
    import sessionboard.__main__ as m
    httpd = build_server("127.0.0.1", 0, Dashboard(
        {"claude": CLAUDE_ROOT}, StateStore(str(tmp_path / "s.json")),
        liveness=None, now_fn=lambda: NOW), TOKEN)
    try:
        pf = tmp_path / "port"
        m._write_port_file(str(pf), httpd.server_address[1])
        assert int(pf.read_text()) == httpd.server_address[1]
    finally:
        httpd.server_close()
