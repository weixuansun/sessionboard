"""API tests for projects + launching new sessions (local and via hub)."""

import json
import os
import shlex
import threading
from datetime import datetime, timezone

import pytest

from conftest import CODEX_ROOT, KIMI_ROOT, BASE_MS

from sessionboard.control import Controller
from sessionboard.launcher import Launcher
from sessionboard.projects import ProjectStore
from sessionboard.remote import Hub, RemoteHost
from sessionboard.server import Dashboard, build_server
from sessionboard.store import StateStore

from test_api import req, bearer, TOKEN
from test_projects_launch import FakeTmux

NOW = BASE_MS + 10_000
REMOTE_TOKEN = "remote-secret-token-2"
VER = "abcdef123456"
WALL = 1_800_000_000_000      # launcher wall clock (ms)


def iso(ms):
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%S.000Z")


def write_claude_session(root, cwd, sid, start_ms):
    d = os.path.join(root, "proj-slug")
    os.makedirs(d, exist_ok=True)
    lines = [
        {"type": "user", "message": {"role": "user", "content": "hi"},
         "timestamp": iso(start_ms), "cwd": cwd, "sessionId": sid,
         "uuid": "u1", "isSidechain": False},
        {"type": "assistant", "message": {"role": "assistant", "content": [
            {"type": "text", "text": "hello"}]},
         "timestamp": iso(start_ms + 2000), "cwd": cwd, "sessionId": sid,
         "uuid": "u2", "parentUuid": "u1", "isSidechain": False},
    ]
    with open(os.path.join(d, sid + ".jsonl"), "w") as f:
        for ln in lines:
            f.write(json.dumps(ln) + "\n")


def make_dash(tmp_path, launcher="default", controller=None, fake=None,
              claude_root=None, hub=None, tag="local"):
    store = StateStore(str(tmp_path / f"{tag}-state.json"))
    projects = ProjectStore(str(tmp_path / f"{tag}-projects.json"))
    fake = fake or FakeTmux()
    t = [0.0]
    if launcher == "default":
        launcher = Launcher(bins={}, which=lambda b: "/usr/bin/" + b,
                            runner=fake, clock=lambda: t[0],
                            sleeper=lambda s: None,
                            spawn_thread=lambda fn: None,
                            wall_clock=lambda: WALL)
    if controller is None:
        controller = Controller(full_access_getter=store.is_full_access)
    croot = claude_root or str(tmp_path / f"{tag}-claude")
    os.makedirs(croot, exist_ok=True)
    dash = Dashboard({"claude": croot, "codex": CODEX_ROOT,
                      "kimi": KIMI_ROOT}, store, liveness=None,
                     now_fn=lambda: NOW, controller=controller,
                     projects=projects, launcher=launcher, hub=hub)
    return dash, fake, t, croot


def serve(dash, token=TOKEN):
    httpd = build_server("127.0.0.1", 0, dash, token)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return httpd


@pytest.fixture()
def local(tmp_path):
    dash, fake, t, croot = make_dash(tmp_path)
    httpd = serve(dash)
    yield httpd.server_address[1], dash, fake, t, croot
    httpd.shutdown()
    httpd.server_close()


def J(res):
    status, _, data = res
    return status, json.loads(data)


# -------------------------------------------------------------------- auth

def test_new_endpoints_require_auth(local):
    port = local[0]
    for method, path in (("GET", "/api/agents"), ("GET", "/api/projects"),
                         ("POST", "/api/projects"),
                         ("POST", "/api/projects/remove"),
                         ("POST", "/api/launch"),
                         ("GET", "/api/launches/abcdef12"),
                         ("POST", "/api/launches/abcdef12/answer"),
                         ("GET", "/api/hosts/local/agents"),
                         ("POST", "/api/hosts/local/launch"),
                         ("POST", "/api/hosts/local/projects")):
        assert req(port, method, path, body={} if method == "POST"
                   else None)[0] == 401, path


def test_foreign_origin_rejected(local, tmp_path):
    port = local[0]
    h = dict(bearer(), Origin="http://evil.example")
    st, d = J(req(port, "POST", "/api/projects", headers=h,
                  body={"path": str(tmp_path), "create": False}))
    assert st == 403
    st, d = J(req(port, "POST", "/api/launch", headers=h,
                  body={"tool": "claude", "path": str(tmp_path)}))
    assert st == 403
    assert local[2].calls == []


def test_query_token_wins_over_stale_cookie(local):
    port = local[0]
    status, headers, _ = req(port, "GET", "/?token=" + TOKEN,
                             headers={"Cookie": "sb_token=stale-other-port"})
    assert status == 302
    assert TOKEN in headers.get("Set-Cookie", "")


# ---------------------------------------------------------------- projects

def test_create_list_remove_project(local, tmp_path):
    port, dash = local[0], local[1]
    target = tmp_path / "work" / "new-app"
    st, d = J(req(port, "POST", "/api/projects", headers=bearer(),
                  body={"path": str(target)}))
    assert st == 400 and "不存在" in d["error"]
    st, d = J(req(port, "POST", "/api/projects", headers=bearer(),
                  body={"path": str(target), "create": True,
                        "name": "New App"}))
    assert st == 200 and d["ok"]
    real = os.path.realpath(str(target))
    assert target.is_dir() and d["project"]["path"] == real
    saved = json.loads((tmp_path / "local-projects.json").read_text())
    assert saved["projects"][0]["name"] == "New App"
    st, d = J(req(port, "GET", "/api/sessions", headers=bearer()))
    pr = [p for p in d["projects"] if p["path"] == real][0]
    assert pr["saved"] and pr["host"] == "local" and pr["session_count"] == 0
    # fixture sessions are grouped by their cwd
    assert all("project_path" in s for s in d["sessions"])
    demo = [s for s in d["sessions"] if s["cwd"] == "/home/demo/kimi-live"]
    assert demo and demo[0]["project_path"] == "/home/demo/kimi-live"
    assert d["launch_settings"]["enabled"] is True
    st, d = J(req(port, "GET", "/api/projects", headers=bearer()))
    assert real in [p["path"] for p in d["projects"]]
    st, d = J(req(port, "POST", "/api/projects/remove", headers=bearer(),
                  body={"path": real}))
    assert st == 200
    st, d = J(req(port, "POST", "/api/projects/remove", headers=bearer(),
                  body={"path": real}))
    assert st == 404
    assert target.is_dir()        # removing a project never deletes files


def test_project_path_validation_errors(local, tmp_path):
    port = local[0]
    for body, msg in (({"path": "rel/x", "create": True}, "绝对路径"),
                      ({"path": str(tmp_path) + "/a/../b", "create": True},
                       ".."),
                      ({"path": "/", "create": True}, "根目录"),
                      ({}, "请填写")):
        st, d = J(req(port, "POST", "/api/projects", headers=bearer(),
                      body=body))
        assert st == 400 and msg in d["error"], body
    assert not (tmp_path / "b").exists()


def test_read_only_blocks_projects_and_launch(tmp_path):
    dash, fake, _, _ = make_dash(tmp_path,
                                 controller=Controller(disabled=True))
    httpd = serve(dash)
    port = httpd.server_address[1]
    try:
        st, d = J(req(port, "POST", "/api/projects", headers=bearer(),
                      body={"path": str(tmp_path), "create": False}))
        assert st == 403 and "只读" in d["error"]
        st, d = J(req(port, "POST", "/api/launch", headers=bearer(),
                      body={"tool": "claude", "path": str(tmp_path)}))
        assert st == 403
        st, d = J(req(port, "GET", "/api/agents", headers=bearer()))
        assert d["enabled"] is False and "只读" in d["reason"]
        st, d = J(req(port, "GET", "/api/sessions", headers=bearer()))
        assert d["launch_settings"]["enabled"] is False
        assert d["launch_settings"]["projects_enabled"] is False
        assert fake.calls == []
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_no_launch_flag(tmp_path):
    dash, fake, _, _ = make_dash(tmp_path, launcher=None)
    httpd = serve(dash)
    port = httpd.server_address[1]
    try:
        st, d = J(req(port, "POST", "/api/launch", headers=bearer(),
                      body={"tool": "claude", "path": str(tmp_path)}))
        assert st == 403 and "--no-launch" in d["error"]
        st, d = J(req(port, "GET", "/api/agents", headers=bearer()))
        assert d["enabled"] is False and "--no-launch" in d["reason"]
        # projects still work under --no-launch
        st, d = J(req(port, "POST", "/api/projects", headers=bearer(),
                      body={"path": str(tmp_path)}))
        assert st == 200
    finally:
        httpd.shutdown()
        httpd.server_close()


# ------------------------------------------------------------------ launch

def test_launch_validation(local, tmp_path):
    port, dash = local[0], local[1]
    bad = [({"tool": "bash", "path": str(tmp_path)}, 400, "未知"),
           ({"tool": "claude", "path": str(tmp_path / "missing")}, 400,
            "不存在"),
           ({"tool": "claude", "path": "relative"}, 400, "绝对路径"),
           ({"tool": "claude", "path": str(tmp_path), "prompt": "x" * 9000},
            400, "太长")]
    for body, code, msg in bad:
        st, d = J(req(port, "POST", "/api/launch", headers=bearer(),
                      body=body))
        assert st == code and msg in d["error"], body
    assert local[2].calls == []
    for lid in ("nothex!!", "abc", "deadbeef"):
        assert req(port, "GET", "/api/launches/" + lid,
                   headers=bearer())[0] == 404


def test_launch_full_access_refused_when_disabled(tmp_path):
    ctl = Controller(full_access_enabled=False)
    dash, fake, _, _ = make_dash(tmp_path, controller=ctl)
    httpd = serve(dash)
    port = httpd.server_address[1]
    try:
        st, d = J(req(port, "POST", "/api/launch", headers=bearer(),
                      body={"tool": "claude", "path": str(tmp_path),
                            "full_access": True}))
        assert st == 403 and "完全权限" in d["error"]
        st, d = J(req(port, "GET", "/api/agents", headers=bearer()))
        assert d["full_access_allowed"] is False
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_launch_then_session_discovered(local, tmp_path):
    port, dash, fake, t, croot = local
    proj = tmp_path / "proj"
    proj.mkdir()
    st, d = J(req(port, "GET", "/api/agents", headers=bearer()))
    assert d["enabled"] and {a["tool"] for a in d["agents"]} == {
        "claude", "codex", "kimi"}
    st, d = J(req(port, "POST", "/api/launch", headers=bearer(),
                  body={"tool": "claude", "path": str(proj),
                        "full_access": True, "prompt": "-hi $(id)"}))
    assert st == 200, d
    lid = d["launch"]["id"]
    new = [c for c in fake.calls if c[1] == "new-session"][0]
    assert new[new.index("-c") + 1] == os.path.realpath(str(proj))
    assert shlex.split(new[-1]) == ["/usr/bin/claude",
                                    "--dangerously-skip-permissions",
                                    "--", "-hi $(id)"]
    st, d = J(req(port, "GET", "/api/launches/" + lid, headers=bearer()))
    assert d["launch"]["status"] == "starting"
    # a session in ANOTHER dir, and one that predates the launch: ignored
    write_claude_session(croot, str(tmp_path), "other-dir-1", WALL + 1000)
    write_claude_session(croot, str(proj), "too-old-1", WALL - 60_000)
    st, d = J(req(port, "GET", "/api/launches/" + lid, headers=bearer()))
    assert d["launch"]["status"] == "starting"
    write_claude_session(croot, str(proj), "new-sess-1", WALL + 1500)
    st, d = J(req(port, "GET", "/api/hosts/local/launches/" + lid,
                  headers=bearer()))
    assert d["launch"]["status"] == "ready"
    assert d["launch"]["session_id"] == "new-sess-1"
    assert d["launch"]["host"] == "local"
    st, d = J(req(port, "GET", "/api/sessions", headers=bearer()))
    s = [x for x in d["sessions"] if x["id"] == "new-sess-1"][0]
    assert s["project_path"] == os.path.realpath(str(proj))
    # a second launch in the same dir does not claim the same session
    st, d = J(req(port, "POST", "/api/launch", headers=bearer(),
                  body={"tool": "claude", "path": str(proj)}))
    lid2 = d["launch"]["id"]
    st, d = J(req(port, "GET", "/api/launches/" + lid2, headers=bearer()))
    assert d["launch"]["status"] == "starting"


def test_launch_timeout_and_dead_tmux(local, tmp_path):
    port, dash, fake, t, croot = local
    st, d = J(req(port, "POST", "/api/launch", headers=bearer(),
                  body={"tool": "kimi", "path": str(tmp_path)}))
    lid = d["launch"]["id"]
    t[0] += 1000          # way past the timeout
    st, d = J(req(port, "GET", "/api/launches/" + lid, headers=bearer()))
    assert d["launch"]["status"] == "error" and "超时" in d["launch"]["error"]
    st, d = J(req(port, "POST", "/api/launch", headers=bearer(),
                  body={"tool": "kimi", "path": str(tmp_path)}))
    lid = d["launch"]["id"]
    fake.alive = False
    st, d = J(req(port, "GET", "/api/launches/" + lid, headers=bearer()))
    assert d["launch"]["status"] == "error" and "已结束" in d["launch"]["error"]


def test_attention_pauses_timeout_and_answer_api(local, tmp_path):
    port, dash, fake, t, croot = local
    st, d = J(req(port, "POST", "/api/launch", headers=bearer(),
                  body={"tool": "kimi", "path": str(tmp_path)}))
    lid = d["launch"]["id"]
    st, d = J(req(port, "POST", f"/api/launches/{lid}/answer",
                  headers=bearer(), body={"choice": "accept"}))
    assert st == 409                      # no dialog yet
    dash.launcher._set(lid, attention={"kind": "trust", "text": "Trust?"})
    t[0] += 1000
    st, d = J(req(port, "GET", "/api/launches/" + lid, headers=bearer()))
    assert d["launch"]["status"] == "starting"     # waiting on the user
    assert d["launch"]["attention"]["kind"] == "trust"
    st, d = J(req(port, "POST", f"/api/launches/{lid}/answer",
                  headers=bearer(), body={"choice": "nope"}))
    assert st == 400
    st, d = J(req(port, "POST", f"/api/launches/{lid}/answer",
                  headers=bearer(), body={"choice": "accept"}))
    assert st == 200 and d["launch"]["attention"] is None
    assert fake.sent()[-1][-1] == "Enter"
    st, d = J(req(port, "GET", "/api/launches/" + lid, headers=bearer()))
    assert d["launch"]["status"] == "starting"   # timeout restarted


# --------------------------------------------------------------------- hub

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
def hub(tmp_path):
    rdash, rfake, rt, rcroot = make_dash(tmp_path, tag="remote")
    rhttpd = serve(rdash, token=REMOTE_TOKEN)
    rport = rhttpd.server_address[1]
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
        return RemoteHost(entry, str(state_dir), runner=runner,
                          popen_factory=lambda argv, **kw: FakeTunnel(argv),
                          free_port=lambda: rport, sleeper=lambda s: None,
                          app_version=VER)

    h = Hub(str(state_dir / "hosts.json"), str(state_dir),
            mk_remote=mk_remote)
    h.add_host({"name": "gpu1", "alias": "gpu1"})
    r = h.get("gpu1")
    assert r._connect_flow() is True, r.error
    dash, fake, t, croot = make_dash(tmp_path, hub=h, tag="hub")
    httpd = serve(dash)

    def poll():
        status, payload = r.proxy("GET", "/api/sessions")
        r.cached_sessions = payload["sessions"]
        r.cached_projects = payload["projects"]
    poll()
    yield httpd.server_address[1], dash, rdash, rfake, fake, poll
    httpd.shutdown()
    httpd.server_close()
    rhttpd.shutdown()
    rhttpd.server_close()


def test_remote_project_and_launch_proxy(hub, tmp_path):
    port, dash, rdash, rfake, fake, poll = hub
    target = tmp_path / "remote-proj"
    st, d = J(req(port, "POST", "/api/hosts/gpu1/projects", headers=bearer(),
                  body={"path": str(target), "create": True, "name": "RP"}))
    assert st == 200 and d["project"]["host"] == "gpu1"
    assert target.is_dir()
    # stored on the REMOTE, not on the hub
    assert rdash.projects.get(os.path.realpath(str(target)))["name"] == "RP"
    assert dash.projects.list() == []
    poll()
    st, d = J(req(port, "GET", "/api/sessions", headers=bearer()))
    rp = [p for p in d["projects"] if p["host"] == "gpu1" and p["saved"]]
    assert [p["name"] for p in rp] == ["RP"]
    assert all(s.get("project_path") for s in d["sessions"]
               if s["host"] == "gpu1" and s.get("cwd"))
    st, d = J(req(port, "GET", "/api/hosts/gpu1/agents", headers=bearer()))
    assert st == 200 and d["enabled"] is True
    st, d = J(req(port, "POST", "/api/hosts/gpu1/launch", headers=bearer(),
                  body={"tool": "codex", "path": str(target),
                        "prompt": "go"}))
    assert st == 200 and d["launch"]["host"] == "gpu1"
    lid = d["launch"]["id"]
    assert [c for c in rfake.calls if c[1] == "new-session"]   # remote ran it
    assert fake.calls == []                                   # hub did not
    st, d = J(req(port, "GET", f"/api/hosts/gpu1/launches/{lid}",
                  headers=bearer()))
    assert d["launch"]["status"] == "starting" and \
        d["launch"]["host"] == "gpu1"
    st, d = J(req(port, "POST", f"/api/hosts/gpu1/launches/{lid}/answer",
                  headers=bearer(), body={"choice": "accept"}))
    assert st == 409
    st, d = J(req(port, "GET", "/api/hosts/gpu1/launches/zz",
                  headers=bearer()))
    assert st == 404
    # the remote token never shows up in hub responses
    _, _, raw = req(port, "GET", "/api/sessions", headers=bearer())
    assert REMOTE_TOKEN.encode() not in raw


def test_hub_no_launch_blocks_remote_launch(hub, tmp_path):
    port, dash, rdash, rfake, fake, poll = hub
    dash.launcher = None
    st, d = J(req(port, "POST", "/api/hosts/gpu1/launch", headers=bearer(),
                  body={"tool": "kimi", "path": str(tmp_path)}))
    assert st == 403 and "--no-launch" in d["error"]
    st, d = J(req(port, "GET", "/api/hosts/gpu1/agents", headers=bearer()))
    assert d["enabled"] is False
    assert rfake.calls == []
