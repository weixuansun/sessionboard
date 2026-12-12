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
