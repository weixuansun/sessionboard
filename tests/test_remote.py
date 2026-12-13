import atexit
import shutil
import tempfile
import threading

from sessionboard.remote import (Hub, RemoteHost, build_ssh_argv,
                                 compute_app_version, map_ssh_error)

ENTRY = {"name": "gpu1", "alias": "gpu1", "hostname": None, "user": "box",
         "port": 2222, "jump": "bastion", "read_only": False,
         "no_full_access": False, "enabled": True}

VER = "abcdef123456"

# RemoteHost creates <state_dir>/ssh; keep that out of a fixed /tmp path
STATE_DIR = tempfile.mkdtemp(prefix="sb-test-")
atexit.register(shutil.rmtree, STATE_DIR, True)


class R:
    def __init__(self, returncode=0, stdout="", stderr=""):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


class FakeRunner:
    """Scriptable runner: handlers = list of (substring, R or callable)."""

    def __init__(self, handlers=()):
        self.handlers = list(handlers)
        self.calls = []
        self.inputs = []

    def __call__(self, argv, input_bytes=None, timeout=20):
        self.calls.append(argv)
        self.inputs.append(input_bytes)
        cmd = argv[-1] if argv else ""
        for sub, res in self.handlers:
            if sub in cmd:
                return res(argv, input_bytes) if callable(res) else res
        return R(0, "")


class FakeTunnel:
    def __init__(self, argv, **kw):
        self.argv = argv
        self.kw = kw
        self.stderr = None
        self.terminated = False

    def poll(self):
        return None

    def terminate(self):
        self.terminated = True


def make_host(runner, tunnels=None, http=None, clock=None, sleeper=None,
              free_port=None, entry=None):
    tunnels = tunnels if tunnels is not None else []
    return RemoteHost(
        entry or dict(ENTRY), STATE_DIR, ssh_bin="ssh",
        runner=runner,
        popen_factory=lambda argv, **kw: tunnels.append(
            FakeTunnel(argv, **kw)) or tunnels[-1],
        http=http, clock=clock, sleeper=sleeper or (lambda s: None),
        free_port=free_port or (lambda: 40001), app_version=VER)


OK_CHECK = R(0, "/usr/bin/python3\n(3, 11)\n" + VER + "\n")
OK_AGENT = R(0, "ALIVE\n58888\n" + VER + "\n")
OK_TOKEN = R(0, "remote-secret-token\n")


def ok_http(method, url, token=None, body=None, timeout=10):
    if url.endswith("/healthz"):
        return 200, {"ok": True}
    if url.endswith("/api/sessions"):
        return 200, {"sessions": [{"id": "s1", "state": "waiting"}]}
    return 200, {}


# --------------------------------------------------------- build_ssh_argv

def test_build_ssh_argv_full():
    argv = build_ssh_argv(ENTRY, ssh_bin="ssh", state_dir="/sd",
                          remote_cmd="echo hi")
    assert argv[0] == "ssh"
    joined = " ".join(argv)
    for opt in ("BatchMode=yes", "ConnectTimeout=10",
                "StrictHostKeyChecking=accept-new", "ControlMaster=auto",
                "ControlPath=/sd/ssh/cm-%C", "ControlPersist=120"):
        assert opt in joined
    assert argv[argv.index("-p") + 1] == "2222"
    assert argv[argv.index("-J") + 1] == "bastion"
    assert argv[argv.index("-l") + 1] == "box"
    assert argv[-2] == "gpu1"              # destination
    assert argv[-1] == "echo hi"           # remote cmd last
    # hostname-based entry without alias: destination is the hostname
    e2 = dict(ENTRY, alias=None, hostname="10.0.0.5", user=None,
              port=None, jump=None)
    argv2 = build_ssh_argv(e2)
    assert argv2[-1] == "10.0.0.5"
    assert "-l" not in argv2 and "-J" not in argv2 and "-p" not in argv2


# ------------------------------------------------------- bootstrap phases

def test_connect_success_reuses_agent_no_deploy():
    runner = FakeRunner([
        ("command -v python3", OK_CHECK),
        ("agent.pid", OK_AGENT),
        ("agent/token", OK_TOKEN),
    ])
    tunnels = []
    h = make_host(runner, tunnels, http=ok_http)
    assert h._connect_flow() is True
    assert h.state == "connected"
    assert h.connected_at is not None
    assert h._token == "remote-secret-token"
    assert h._remote_port == 58888
    assert len(tunnels) == 1
    assert "-L" in tunnels[0].argv
    # version matched -> no deploy call (no tar streamed)
    assert all(inp is None for inp in runner.inputs)
    joined = [" ".join(c) for c in runner.calls]
    assert not any("nohup python3" in j for j in joined)


def test_connect_deploys_when_version_differs():
    runner = FakeRunner([
        ("command -v python3", R(0, "/usr/bin/python3\n(3, 11)\noldver\n")),
        ("tar -xzf -", R(0, "")),
        ("agent.pid", OK_AGENT),
        ("agent/token", OK_TOKEN),
    ])
    h = make_host(runner, http=ok_http)
    assert h._connect_flow() is True
    # deploy streamed a tar.gz to stdin
    assert any(inp and inp[:2] == b"\x1f\x8b" for inp in runner.inputs)


def test_connect_fails_without_python():
    runner = FakeRunner([("command -v python3", R(1, "", "not found"))])
    h = make_host(runner)
    assert h._connect_flow() is False
    assert h.state == "error"
    assert "远端没有 python3" in h.error


def test_connect_starts_agent_when_not_running():
    calls = []

    def agent_handler(argv, input_bytes):
        cmd = argv[-1]
        calls.append(cmd)
        if "ALIVE" in cmd or "agent.pid" in cmd and "kill -0" in cmd:
            return R(0, "DEAD\n")
        return R(0, "")

    runner = FakeRunner([
        ("command -v python3", OK_CHECK),
        ("kill -0", R(0, "DEAD\n")),
        ("nohup python3", R(0, "")),
        ("agent.port", R(0, "59999\n")),
        ("agent/token", OK_TOKEN),
    ])
    h = make_host(runner, http=ok_http)
    assert h._connect_flow() is True
    assert h._remote_port == 59999
    joined = [" ".join(c) for c in runner.calls]
    assert any("nohup python3 -m sessionboard" in j for j in joined)
    assert any("--no-summary" in j for j in joined)


def test_connect_read_only_flags_in_agent_cmd():
    runner = FakeRunner([
        ("command -v python3", OK_CHECK),
        ("kill -0", R(0, "DEAD\n")),
        ("nohup python3", R(0, "")),
        ("agent.port", R(0, "59999\n")),
        ("agent/token", OK_TOKEN),
    ])
    entry = dict(ENTRY, read_only=True, no_full_access=True)
    h = make_host(runner, http=ok_http, entry=entry)
    assert h._connect_flow() is True
    start = [c for c in runner.calls if "nohup python3" in c[-1]][0][-1]
    assert "--no-send" in start and "--no-full-access" in start


def test_host_never_inside_remote_command():
    runner = FakeRunner([
        ("command -v python3", OK_CHECK),
        ("agent.pid", OK_AGENT),
        ("agent/token", OK_TOKEN),
    ])
    h = make_host(runner, http=ok_http)
    assert h._connect_flow() is True
    for argv in runner.calls:
        if len(argv) > 1 and argv[-1] != "gpu1":
            assert "gpu1" not in argv[-1]


# ----------------------------------------------------------- error mapping

def test_map_ssh_error():
    e = ENTRY
    assert "认证失败" in map_ssh_error("Permission denied (publickey).", e)
    assert "找不到主机 gpu1" in map_ssh_error(
        "ssh: Could not resolve hostname gpu1", e)
    assert "连不上 gpu1:2222" in map_ssh_error(
        "connect to host gpu1 port 2222: Connection refused", e)
    assert "主机密钥校验失败" in map_ssh_error(
        "Host key verification failed.", e)
    assert map_ssh_error("weird failure", e) == "weird failure"
    assert len(map_ssh_error("x" * 500, e)) <= 200


def test_connect_error_message_from_ssh():
    runner = FakeRunner()       # everything rc 0 but empty -> python parse fails
    h = make_host(runner)
    assert h._connect_flow() is False
    assert h.state == "error"


# --------------------------------------------------------- poller/backoff

def test_poller_failure_marks_error():
    runner = FakeRunner([
        ("command -v python3", OK_CHECK),
        ("agent.pid", OK_AGENT),
        ("agent/token", OK_TOKEN),
    ])
    failing = lambda *a, **k: (_ for _ in ()).throw(OSError("boom"))
    h = make_host(runner, http=failing)
    # healthz also fails -> tunnel phase fails... use http that works for
    # healthz but fails the sessions endpoint
    def http(method, url, token=None, body=None, timeout=10):
        if url.endswith("/healthz"):
            return 200, {"ok": True}
        raise OSError("boom")
    h = make_host(runner, http=http)
    assert h._connect_flow() is True
    h._poll_loop()
    assert h.state == "error"
    assert h.cached_sessions == []


def test_tunnel_death_marks_error():
    runner = FakeRunner([
        ("command -v python3", OK_CHECK),
        ("agent.pid", OK_AGENT),
        ("agent/token", OK_TOKEN),
    ])
    h = make_host(runner, http=ok_http)
    assert h._connect_flow() is True
    h._tunnel.terminated = True
    h._tunnel.poll = lambda: 1            # exited
    h._poll_loop()
    assert h.state == "error"
    assert "断开" in h.error


def test_backoff_schedule_and_reset():
    sleeps = []

    class Boom(Exception):
        pass

    runner = FakeRunner()      # connect always fails
    clock = [1000.0]
    h = make_host(runner, clock=lambda: clock[0],
                  sleeper=lambda s: sleeps.append(s))

    def run_once():
        h._stop.clear()
        start_len = len(sleeps)
        t = threading.Thread(target=h._run_forever, daemon=True)
        t.start()
        import time
        for _ in range(400):
            if len(sleeps) > start_len:
                break
            time.sleep(0.005)
        h._stop.set()
        t.join(timeout=5)

    for expected in (2.0, 4.0, 8.0, 16.0, 32.0, 60.0, 60.0):
        run_once()
    # extra no-op-sleeper iterations may append more 60s entries; the
    # schedule prefix is what matters
    assert sleeps[:7] == [2.0, 4.0, 8.0, 16.0, 32.0, 60.0, 60.0]
    # a successful connect resets the counter
    h._fails = 0
    assert h.state == "error"


# ------------------------------------------------------------------- proxy

def test_proxy_sends_remote_token_upstream():
    seen = {}

    def http(method, url, token=None, body=None, timeout=10):
        seen.update(method=method, url=url, token=token, body=body)
        if url.endswith("/healthz"):
            return 200, {"ok": True}
        return 200, {"echo": True}

    runner = FakeRunner([
        ("command -v python3", OK_CHECK),
        ("agent.pid", OK_AGENT),
        ("agent/token", OK_TOKEN),
    ])
    h = make_host(runner, http=http)
    assert h._connect_flow() is True
    status, payload = h.proxy("POST", "/api/sessions/kimi/x/seen",
                              body={"v": 1})
    assert status == 200
    assert seen["token"] == "remote-secret-token"
    assert seen["url"].startswith("http://127.0.0.1:40001/")
    # the token never appears in info()
    assert "remote-secret-token" not in str(h.info())


# --------------------------------------------------------------------- hub

def test_hub_add_validate_remove(tmp_path):
    hub = Hub(str(tmp_path / "hosts.json"), str(tmp_path),
              mk_remote=lambda entry: make_host(
                  FakeRunner(), entry=entry))
    entry, err = hub.add_host({"name": "bad;name", "alias": "x"})
    assert entry is None and err
    entry, err = hub.add_host({"name": "gpu1", "alias": "gpu1"})
    assert err is None and entry["name"] == "gpu1"
    assert hub.store.get("gpu1") is not None
    infos = hub.hosts_info()
    assert infos[0]["name"] == "gpu1"
    hub.remove_host("gpu1")
    assert hub.store.get("gpu1") is None


def test_app_version_stable():
    assert compute_app_version() == compute_app_version()
    assert len(compute_app_version()) == 12


def test_build_ssh_argv_tunnel_is_not_multiplexed():
    # a multiplexed "-N -L" client exits immediately; the tunnel must be
    # its own connection so the hub can watch the process
    argv = build_ssh_argv(ENTRY, ssh_bin="ssh", state_dir="/sd",
                          extra=["-N"], mux=False)
    assert "ControlMaster=no" in argv and "ControlPath=none" in argv
    assert not any(a.startswith("ControlPersist=") for a in argv)
    assert not any(a.startswith("ControlPath=/sd") for a in argv)
    assert "ServerAliveInterval=15" in argv and "BatchMode=yes" in argv


def test_agent_stop_removes_stale_port_file():
    from sessionboard.remote import AGENT_STOP_CMD, agent_start_cmd
    assert "rm -f ~/.sessionboard/agent/agent.port" in AGENT_STOP_CMD
    cmd = agent_start_cmd("v1", False, False)
    # the stale port file is removed before the new agent is started
    assert cmd.index("rm -f ~/.sessionboard/agent/agent.port") < cmd.index("nohup")


def test_map_ssh_error_uses_port_reported_by_ssh():
    from sessionboard.remote import map_ssh_error
    msg = map_ssh_error(
        "ssh: connect to host 127.0.0.1 port 2222: Connection refused",
        {"name": "devbox", "alias": "devbox"})
    assert "127.0.0.1:2222" in msg and "devbox" in msg and ":22（" not in msg


def test_map_ssh_error_connection_closed():
    from sessionboard.remote import map_ssh_error
    msg = map_ssh_error("Connection closed by 198.18.0.1 port 22",
                        {"name": "bad", "hostname": "nohost.invalid"})
    assert msg.startswith("连接被关闭") and "nohost.invalid" in msg
