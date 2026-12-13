"""Hub integration: a real in-process HTTP server plays the remote
sessionboard (with its own token); the hub reaches it through a RemoteHost
whose 'tunnel' is just a direct connection to that server's port."""

import json
import threading

import pytest

from conftest import CLAUDE_ROOT, CODEX_ROOT, KIMI_ROOT, BASE_MS

from sessionboard.remote import Hub, RemoteHost
from sessionboard.server import Dashboard, build_server
from sessionboard.store import StateStore

from test_api import req, bearer, TOKEN   # reuse helpers

NOW = BASE_MS + 10_000
REMOTE_TOKEN = "remote-secret-token"
VER = "abcdef123456"


class R:
    def __init__(self, returncode=0, stdout="", stderr=""):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


class FakeTunnel:
    def __init__(self, argv, **kw):
        self.stderr = None

    def poll(self):
        return None

    def terminate(self):
        pass


@pytest.fixture()
def remote_server(tmp_path):
    """The 'remote' sessionboard: fixture roots, its own token."""
    store = StateStore(str(tmp_path / "remote-state.json"))
    dash = Dashboard({"claude": CLAUDE_ROOT, "codex": CODEX_ROOT,
                      "kimi": KIMI_ROOT},
                     store, liveness=None, now_fn=lambda: NOW)
    httpd = build_server("127.0.0.1", 0, dash, REMOTE_TOKEN)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield httpd.server_address[1]
    httpd.shutdown()
    httpd.server_close()


@pytest.fixture()
def hub_server(tmp_path, remote_server):
    """The hub: local fixtures + one connected remote host."""
    rport = remote_server
    state_dir = tmp_path / "hub"
    state_dir.mkdir()

    def runner(argv, input_bytes=None, timeout=20):
        cmd = argv[-1] if argv else ""
        if "command -v python3" in cmd:
            return R(0, f"/usr/bin/python3\n(3, 11)\n{VER}\n")
        if "agent.pid" in cmd and "kill -0" in cmd:
            return R(0, f"ALIVE\n{rport}\n{VER}\n")
        if "agent/token" in cmd:
            return R(0, REMOTE_TOKEN + "\n")
        return R(0, "")

    def mk_remote(entry):
        return RemoteHost(
            entry, str(state_dir), runner=runner,
            popen_factory=lambda argv, **kw: FakeTunnel(argv),
            free_port=lambda: rport,      # 'tunnel' == the remote server
            sleeper=lambda s: None, app_version=VER)

    hub = Hub(str(state_dir / "hosts.json"), str(state_dir),
              mk_remote=mk_remote)
    entry, err = hub.add_host({"name": "gpu1", "alias": "gpu1"})
    assert err is None
    # drive the connect synchronously (connect() is background by default)
    r = hub.get("gpu1")
    assert r._connect_flow() is True, r.error
    status, payload = r.proxy("GET", "/api/sessions")
    assert status == 200
    r.cached_sessions = payload["sessions"]
    r.session_count = len(payload["sessions"])

    store = StateStore(str(state_dir / "state.json"))
    dash = Dashboard({"claude": CLAUDE_ROOT, "codex": CODEX_ROOT,
                      "kimi": KIMI_ROOT},
                     store, liveness=None, now_fn=lambda: NOW, hub=hub)
    httpd = build_server("127.0.0.1", 0, dash, TOKEN)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield httpd.server_address[1], r
    httpd.shutdown()
    httpd.server_close()


def test_healthz_unauthenticated_and_empty(hub_server):
    port, _ = hub_server
    status, _, data = req(port, "GET", "/healthz")
    assert status == 200
    assert json.loads(data) == {"ok": True}


def test_merged_sessions_have_host_field(hub_server):
    port, _ = hub_server
    status, _, data = req(port, "GET", "/api/sessions", headers=bearer())
    assert status == 200
    payload = json.loads(data)
    hosts = {s.get("host") for s in payload["sessions"]}
    assert "local" in hosts and "gpu1" in hosts
    # remote session ids appear (from the remote fixture dashboard)
    gpu = [s for s in payload["sessions"] if s["host"] == "gpu1"]
    assert len(gpu) == 6
    # the remote token never leaks into the merged payload
    assert REMOTE_TOKEN not in data.decode()


def test_hosts_top_level(hub_server):
    port, _ = hub_server
    _, _, data = req(port, "GET", "/api/sessions", headers=bearer())
    hosts = {h["name"]: h for h in json.loads(data)["hosts"]}
    assert hosts["local"]["state"] == "connected"
    assert hosts["local"]["label"] == "本机"
    assert hosts["gpu1"]["state"] == "connected"
    assert hosts["gpu1"]["session_count"] == 6


def test_hub_requires_auth(hub_server):
    port, _ = hub_server
    assert req(port, "GET", "/api/sessions")[0] == 401
    assert req(port, "GET", "/api/hosts")[0] == 401


def test_get_hosts_and_suggestions(hub_server, tmp_path):
    port, _ = hub_server
    status, _, data = req(port, "GET", "/api/hosts", headers=bearer())
    assert status == 200
    assert any(h["name"] == "gpu1" for h in json.loads(data)["hosts"])
    status, _, data = req(port, "GET", "/api/ssh-config-hosts",
                          headers=bearer())
    assert status == 200
    assert "hosts" in json.loads(data)


def test_host_prefixed_session_routes(hub_server):
    port, _ = hub_server
    sid = "session_k2222222-0000-4000-8000-000000000022"
    # remote full session through the proxy
    status, _, data = req(port, "GET",
                          f"/api/hosts/gpu1/sessions/kimi/{sid}",
                          headers=bearer())
    assert status == 200
    payload = json.loads(data)
    assert payload["turns"][0]["prompt"].startswith("Add tests")
    assert REMOTE_TOKEN not in data.decode()
    # same session via the local host route
    status, _, data = req(port, "GET",
                          f"/api/hosts/local/sessions/kimi/{sid}",
                          headers=bearer())
    assert status == 200
    # unknown host / unknown session
    assert req(port, "GET", f"/api/hosts/nope/sessions/kimi/{sid}",
               headers=bearer())[0] == 404
    assert req(port, "GET", "/api/hosts/gpu1/sessions/kimi/nope",
               headers=bearer())[0] == 404


def test_host_prefixed_posts_proxy_through(hub_server):
    port, _ = hub_server
    sid = "dddd4444-0000-4000-8000-000000000004"
    status, _, data = req(
        port, "POST", f"/api/hosts/gpu1/sessions/codex/{sid}/seen",
        headers=bearer(), body={})
    assert status == 200
    assert json.loads(data)["ok"] is True
    status, _, _ = req(
        port, "POST", f"/api/hosts/local/sessions/codex/{sid}/seen",
        headers=bearer(), body={})
    assert status == 200


def test_disconnected_host_503(hub_server):
    port, r = hub_server
    r.state = "error"
    sid = "session_k2222222-0000-4000-8000-000000000022"
    status, _, data = req(port, "GET", f"/api/hosts/gpu1/sessions/kimi/{sid}",
                          headers=bearer())
    assert status == 503
    assert "未连接" in json.loads(data)["error"]


def test_add_host_api_validation(hub_server):
    port, _ = hub_server
    status, _, data = req(port, "POST", "/api/hosts", headers=bearer(),
                          body={"name": "bad;name", "alias": "x"})
    assert status == 400
    assert "不合法" in json.loads(data)["error"]
    status, _, data = req(port, "POST", "/api/hosts", headers=bearer(),
                          body={"name": "gpu2", "alias": "gpu2"})
    assert status == 200
    # duplicate
    status, _, _ = req(port, "POST", "/api/hosts", headers=bearer(),
                       body={"name": "gpu2", "alias": "gpu2"})
    assert status == 400


def test_host_actions_api(hub_server):
    port, _ = hub_server
    for action in ("disconnect", "connect", "reconnect"):
        status, _, _ = req(port, "POST", f"/api/hosts/gpu1/{action}",
                           headers=bearer(), body={})
        assert status == 200, action
    status, _, _ = req(port, "POST", "/api/hosts/nope/connect",
                       headers=bearer(), body={})
    assert status == 404
    status, _, _ = req(port, "POST", "/api/hosts/gpu1/remove",
                       headers=bearer(), body={})
    assert status == 200
    _, _, data = req(port, "GET", "/api/hosts", headers=bearer())
    assert all(h["name"] != "gpu1" for h in json.loads(data)["hosts"])


def test_no_hosts_mode(tmp_path):
    store = StateStore(str(tmp_path / "state.json"))
    dash = Dashboard({"claude": CLAUDE_ROOT, "codex": CODEX_ROOT,
                      "kimi": KIMI_ROOT},
                     store, liveness=None, now_fn=lambda: NOW, hub=None)
    httpd = build_server("127.0.0.1", 0, dash, TOKEN)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        port = httpd.server_address[1]
        _, _, data = req(port, "GET", "/api/hosts", headers=bearer())
        hosts = json.loads(data)["hosts"]
        assert [h["name"] for h in hosts] == ["local"]
        _, _, data = req(port, "GET", "/api/sessions", headers=bearer())
        assert all(s["host"] == "local"
                   for s in json.loads(data)["sessions"])
        assert req(port, "POST", "/api/hosts", headers=bearer(),
                   body={"name": "x", "alias": "x"})[0] == 404
    finally:
        httpd.shutdown()
        httpd.server_close()
