"""Remote host connections for hub mode.

One RemoteHost per SSH dev machine: bootstrap (check python, deploy the
package, start/reuse a nohup'd remote agent bound to 127.0.0.1, read its
token, open a local -L tunnel), then a background poller caching the
remote /api/sessions every 3 s.  The remote token is held in memory only
-- never logged, never returned by any hub API.

All subprocess/HTTP/time calls are injectable (runner, popen_factory,
http, clock, sleeper, free_port) so tests need no real ssh.

The remote agent is started with nohup so it survives tunnel drops and
keeps serving the next connect; the hub only stops it on "remove host".
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
import shlex
import subprocess
import tarfile
import threading
import time
import urllib.request
from collections import deque

SSH_OPTS = [
    "-o", "BatchMode=yes",
    "-o", "ConnectTimeout=10",
    "-o", "ServerAliveInterval=15",
    "-o", "ServerAliveCountMax=3",
    "-o", "StrictHostKeyChecking=accept-new",
    "-o", "ControlMaster=auto",
    "-o", "ControlPersist=120",
]

CHECK_CMD = ('command -v python3 && python3 -c '
             '"import sys;print(sys.version_info[:2])" '
             '&& (cat ~/.sessionboard/app/VERSION 2>/dev/null || true)')

AGENT_STATUS_CMD = (
    "if [ -f ~/.sessionboard/agent/agent.pid ] && "
    "kill -0 $(cat ~/.sessionboard/agent/agent.pid) 2>/dev/null && "
    "[ -f ~/.sessionboard/agent/agent.port ]; then "
    "echo ALIVE; cat ~/.sessionboard/agent/agent.port; "
    "cat ~/.sessionboard/agent/agent.version 2>/dev/null; "
    "else echo DEAD; fi")

AGENT_STOP_CMD = (
    "if [ -f ~/.sessionboard/agent/agent.pid ]; then "
    "kill $(cat ~/.sessionboard/agent/agent.pid) 2>/dev/null; "
    "rm -f ~/.sessionboard/agent/agent.pid; fi; "
    # drop the old port file too, or the start poll reads the previous
    # agent's port before the new agent writes its own (found live)
    "rm -f ~/.sessionboard/agent/agent.port")

POLL_INTERVAL_S = 3.0
POLL_MAX_FAILS = 3
BACKOFF_BASE_S = 2.0
BACKOFF_CAP_S = 60.0


def compute_app_version(pkg_dir=None):
    """sha256 over the sorted package files (first 12 hex chars)."""
    pkg_dir = pkg_dir or os.path.dirname(os.path.abspath(__file__))
    h = hashlib.sha256()
    files = []
    for dirpath, dirnames, filenames in os.walk(pkg_dir):
        dirnames[:] = [d for d in dirnames if d != "__pycache__"]
        for name in filenames:
            if name.endswith((".py", ".html", ".css", ".js")):
                files.append(os.path.join(dirpath, name))
    for path in sorted(files):
        with open(path, "rb") as f:
            h.update(os.path.relpath(path, pkg_dir).encode())
            h.update(b"\0")
            h.update(f.read())
            h.update(b"\0")
    return h.hexdigest()[:12]


def build_tar_bytes(pkg_dir=None):
    """In-memory tar.gz of the package, excluding __pycache__."""
    pkg_dir = pkg_dir or os.path.dirname(os.path.abspath(__file__))
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for name in sorted(os.listdir(pkg_dir)):
            if name == "__pycache__":
                continue
            tar.add(os.path.join(pkg_dir, name),
                    arcname=os.path.join("sessionboard", name),
                    recursive=True,
                    filter=lambda ti: None
                    if "__pycache__" in ti.name else ti)
    return buf.getvalue()


def deploy_cmd(version):
    v = shlex.quote(version)
    return ("rm -rf ~/.sessionboard/app.new && "
            "mkdir -p ~/.sessionboard/app.new && "
            "tar -xzf - -C ~/.sessionboard/app.new && "
            f"printf %s {v} > ~/.sessionboard/app.new/VERSION && "
            "rm -rf ~/.sessionboard/app && "
            "mv ~/.sessionboard/app.new ~/.sessionboard/app")


def agent_start_cmd(version, read_only, no_full_access):
    flags = ""
    if read_only:
        flags += " --no-send"
    if no_full_access:
        flags += " --no-full-access"
    v = shlex.quote(version)
    # NB: "mkdir && cd && nohup x &" would background the whole && list
    # in a subshell that still holds ssh's stdout, so ssh never returns
    # (found live).  cd first, then background only the nohup command.
    return (AGENT_STOP_CMD + "; "
            "mkdir -p ~/.sessionboard/agent && "
            "cd ~/.sessionboard/app || exit 1; "
            "nohup python3 -m sessionboard --host 127.0.0.1 --port 0 "
            "--port-file ~/.sessionboard/agent/agent.port "
            "--state-file ~/.sessionboard/agent/state.json "
            "--token-file ~/.sessionboard/agent/token "
            f"--no-summary{flags} "
            "< /dev/null > ~/.sessionboard/agent/agent.log 2>&1 & "
            "echo $! > ~/.sessionboard/agent/agent.pid; "
            f"printf %s {v} > ~/.sessionboard/agent/agent.version")


def build_ssh_argv(entry, ssh_bin="ssh", state_dir="~/.sessionboard",
                   extra=(), remote_cmd=None, mux=True):
    """Pure argv builder (no shell).  Destination is the ssh alias, or the
    hostname with optional -l user.  Host names never appear inside
    remote_cmd (we build those ourselves).

    mux=False builds a standalone connection (ControlMaster=no,
    ControlPath=none).  The long-lived "-N -L" tunnel needs this: a
    multiplexed "-N" client hands the forward to the master and exits at
    once (rc 0), so the hub could not watch the tunnel process."""
    if mux:
        argv = [ssh_bin, *SSH_OPTS,
                "-o", f"ControlPath={state_dir}/ssh/cm-%C"]
    else:
        opts = []
        it = iter(SSH_OPTS)
        for flag, val in zip(it, it):
            if not val.startswith(("ControlMaster=", "ControlPersist=")):
                opts += [flag, val]
        argv = [ssh_bin, *opts, "-o", "ControlMaster=no",
                "-o", "ControlPath=none"]
    argv.extend(extra)
    if entry.get("port"):
        argv += ["-p", str(entry["port"])]
    if entry.get("jump"):
        argv += ["-J", entry["jump"]]
    if entry.get("user"):
        argv += ["-l", entry["user"]]
    argv.append(entry.get("alias") or entry.get("hostname"))
    if remote_cmd:
        argv.append(remote_cmd)
    return argv


def _last_line(text):
    for line in reversed((text or "").strip().splitlines()):
        line = line.strip()
        if line:
            return line
    return ""


def map_ssh_error(stderr, entry):
    """Map common ssh failures to Chinese messages."""
    text = stderr or ""
    dest = entry.get("alias") or entry.get("hostname") or "?"
    port = entry.get("port") or 22
    if "Permission denied" in text:
        return "认证失败：需要密钥或 ssh-agent（不支持密码登录，BatchMode=yes）"
    if "Could not resolve hostname" in text:
        return f"找不到主机 {dest}"
    if "Connection refused" in text or "timed out" in text.lower():
        # an ssh-config alias carries its real HostName/Port in ~/.ssh/config,
        # so prefer what ssh itself reports over the entry's (default) port
        m = re.search(r"connect to host (\S+) port (\d+)", text)
        if m and m.group(1) == dest:
            return f"连不上 {dest}:{m.group(2)}（拒绝连接/超时）"
        if m:
            return f"连不上 {dest}（{m.group(1)}:{m.group(2)}，拒绝连接/超时）"
        return f"连不上 {dest}:{port}（拒绝连接/超时）"
    if "Connection closed by" in text or "kex_exchange_identification" in text:
        return f"连接被关闭：{dest} 上没有可用的 ssh 服务（或被网络/代理拦截）"
    if "Host key verification failed" in text:
        return "主机密钥校验失败（~/.ssh/known_hosts 不匹配）"
    line = _last_line(text)
    line = "".join(c for c in line if c >= " " or c == "\t")
    return line[:200] or "连接失败"


class RemoteError(Exception):
    pass


def _default_runner(argv, input_bytes=None, timeout=20):
    """Run one ssh command; stdout/stderr decoded to text (the bootstrap
    parsers and the error mapper work on str).  Found live: returning
    bytes broke the python3 check against a real sshd."""
    res = subprocess.run(argv, input=input_bytes, capture_output=True,
                         timeout=timeout)
    return subprocess.CompletedProcess(
        argv, res.returncode,
        (res.stdout or b"").decode("utf-8", "replace"),
        (res.stderr or b"").decode("utf-8", "replace"))


def _default_http(method, url, token=None, body=None, timeout=10):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    if token:
        req.add_header("Authorization", "Bearer " + token)
    if data is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as res:
            raw = res.read()
            return res.status, json.loads(raw.decode("utf-8", "replace"))
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read().decode("utf-8", "replace"))
        except Exception:
            return e.code, {}


def _default_free_port():
    import socket
    s = socket.socket()
    try:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]
    finally:
        s.close()


class RemoteHost:
    def __init__(self, entry, state_dir, ssh_bin="ssh",
                 runner=None, popen_factory=None, http=None, clock=None,
                 sleeper=None, free_port=None, app_version=None):
        self.entry = entry
        self.name = entry["name"]
        self.label = entry.get("alias") or entry.get("hostname") \
            or entry["name"]
        self.state_dir = state_dir
        self.ssh_bin = ssh_bin
        self._runner = runner or _default_runner
        self._popen = popen_factory or subprocess.Popen
        self._http = http or _default_http
        self._clock = clock or time.monotonic
        self._sleep = sleeper or time.sleep
        self._free_port = free_port or _default_free_port
        self._version = app_version or compute_app_version()

        self.state = "disconnected"     # disconnected|connecting|connected|error
        self.phase = None
        self.error = None
        self.connected_at = None
        self.session_count = 0
        self.cached_sessions = []
        self.cached_projects = []
        self._token = None              # memory only
        self._remote_port = None
        self._local_port = None
        self._tunnel = None
        self._stderr_ring = deque(maxlen=20)
        self._fails = 0
        self._stop = threading.Event()
        self._thread = None
        self._lock = threading.Lock()

    # ------------------------------------------------------------- helpers

    def _argv(self, extra=(), remote_cmd=None, mux=True):
        return build_ssh_argv(self.entry, self.ssh_bin, self.state_dir,
                              extra=extra, remote_cmd=remote_cmd, mux=mux)

    def _ensure_control_dir(self):
        # ssh does not create the ControlPath directory itself
        d = os.path.join(os.path.expanduser(self.state_dir), "ssh")
        try:
            os.makedirs(d, mode=0o700, exist_ok=True)
        except OSError:
            pass

    def _run(self, remote_cmd, input_bytes=None, timeout=20):
        self._ensure_control_dir()
        res = self._runner(self._argv(remote_cmd=remote_cmd),
                           input_bytes=input_bytes, timeout=timeout)
        return res

    def _fail(self, msg):
        with self._lock:
            self.state = "error"
            self.error = msg
            self.phase = None

    def info(self):
        with self._lock:
            return {"name": self.name, "label": self.label,
                    "state": self.state, "phase": self.phase,
                    "error": self.error,
                    "read_only": bool(self.entry.get("read_only")),
                    "no_full_access": bool(self.entry.get("no_full_access")),
                    "connected_at": self.connected_at,
                    "session_count": self.session_count}

    # ------------------------------------------------------------ bootstrap

    def _phase_check(self):
        res = self._run(CHECK_CMD)
        if res.returncode == 255:          # ssh itself failed
            raise RemoteError(map_ssh_error(res.stderr, self.entry))
        if res.returncode != 0:
            raise RemoteError("远端没有 python3 (>=3.8)")
        lines = res.stdout.splitlines()
        ver_tuple = None
        remote_version = None
        for line in lines:
            line = line.strip()
            if line.startswith("(") and "," in line:
                try:
                    ver_tuple = tuple(
                        int(p.strip()) for p in line.strip("()").split(","))
                except ValueError:
                    pass
            elif line and not line.startswith("/") and remote_version is None:
                remote_version = line
        if ver_tuple is None or ver_tuple < (3, 8):
            raise RemoteError("远端没有 python3 (>=3.8)")
        return remote_version

    def _phase_deploy(self):
        tar_bytes = build_tar_bytes()
        res = self._run(deploy_cmd(self._version), input_bytes=tar_bytes,
                        timeout=120)
        if res.returncode != 0:
            raise RemoteError(map_ssh_error(res.stderr, self.entry))

    def _phase_agent(self):
        res = self._run(AGENT_STATUS_CMD)
        lines = [l.strip() for l in res.stdout.splitlines() if l.strip()]
        if res.returncode == 0 and lines and lines[0] == "ALIVE" \
                and len(lines) >= 3 and lines[2] == self._version:
            try:
                return int(lines[1])          # reuse running agent
            except ValueError:
                pass
        res = self._run(agent_start_cmd(
            self._version, bool(self.entry.get("read_only")),
            bool(self.entry.get("no_full_access"))), timeout=30)
        if res.returncode != 0:
            raise RemoteError(map_ssh_error(res.stderr, self.entry))
        deadline = self._clock() + 10
        while self._clock() < deadline:
            res = self._run("cat ~/.sessionboard/agent/agent.port",
                            timeout=10)
            port_s = res.stdout.strip()
            if res.returncode == 0 and port_s.isdigit():
                return int(port_s)
            self._sleep(0.5)
        raise RemoteError("远端 agent 启动超时（见 ~/.sessionboard/agent/agent.log）")

    def _phase_token(self):
        res = self._run("cat ~/.sessionboard/agent/token", timeout=15)
        token = res.stdout.strip()
        if res.returncode != 0 or not token:
            raise RemoteError("读取远端令牌失败")
        return token

    def _phase_tunnel(self):
        lp = self._free_port()
        self._ensure_control_dir()
        extra = ["-N", "-o", "ExitOnForwardFailure=yes",
                 "-L", f"127.0.0.1:{lp}:127.0.0.1:{self._remote_port}"]
        proc = self._popen(self._argv(extra=extra, mux=False),
                           stdin=subprocess.DEVNULL,
                           stderr=subprocess.PIPE)
        self._tunnel = proc
        self._local_port = lp
        self._stderr_ring.clear()
        stderr = getattr(proc, "stderr", None)
        if stderr is not None:
            def drain():
                try:
                    for line in iter(stderr.readline, b""):
                        self._stderr_ring.append(
                            line.decode("utf-8", "replace").rstrip())
                except (OSError, ValueError):
                    pass
            threading.Thread(target=drain, daemon=True).start()
        deadline = self._clock() + 10
        while self._clock() < deadline:
            if proc.poll() is not None:
                err = map_ssh_error("\n".join(self._stderr_ring), self.entry)
                raise RemoteError(err)
            try:
                status, _ = self._http(
                    "GET", f"http://127.0.0.1:{lp}/healthz", timeout=1)
                if status == 200:
                    return
            except Exception:
                pass
            self._sleep(0.3)
        raise RemoteError("隧道建立超时")

    def _connect_flow(self):
        with self._lock:
            self.state = "connecting"
            self.error = None
        try:
            remote_version = self._set_phase("检查远端", self._phase_check)
            if remote_version != self._version:
                self._set_phase("部署")
                self._phase_deploy()
            self._remote_port = self._set_phase("启动远端 agent",
                                                self._phase_agent)
            self._token = self._set_phase("读取令牌", self._phase_token)
            self._set_phase("建立隧道", self._phase_tunnel)
        except RemoteError as e:
            self._teardown_tunnel()
            self._fail(str(e))
            return False
        except Exception:
            self._teardown_tunnel()
            self._fail("连接失败")
            return False
        with self._lock:
            self.state = "connected"
            self.phase = None
            self.error = None
            self.connected_at = int(time.time() * 1000)
            self._fails = 0
        return True

    def _set_phase(self, name, fn=None):
        with self._lock:
            self.phase = name
        if fn is not None:
            return fn()

    # ------------------------------------------------------------ lifecycle

    def connect(self, background=True):
        # A fresh Event per connection: an older loop that is still asleep
        # in its backoff keeps its own (set) event and exits when it wakes,
        # instead of resuming alongside the new loop.
        self._stop.set()
        self._stop = threading.Event()
        if background:
            self._thread = threading.Thread(target=self._run_forever,
                                            args=(self._stop,),
                                            daemon=True,
                                            name=f"sb-remote-{self.name}")
            self._thread.start()
            return
        if self._connect_flow():
            self._poll_loop(self._stop)

    def disconnect(self):
        self._stop.set()
        self._teardown_tunnel()
        with self._lock:
            self.state = "disconnected"
            self.phase = None
            self.session_count = 0
            self.cached_sessions = []
            self.cached_projects = []

    def reconnect(self):
        self._stop.set()
        self._teardown_tunnel()
        self.connect(background=True)

    def remove(self):
        """Disconnect and best-effort stop the remote agent."""
        self.disconnect()
        try:
            self._run(AGENT_STOP_CMD, timeout=15)
        except Exception:
            pass

    def _teardown_tunnel(self):
        proc = self._tunnel
        self._tunnel = None
        if proc is not None:
            try:
                proc.terminate()
            except Exception:
                pass

    # --------------------------------------------------------------- poller

    def _backoff(self):
        self._fails += 1
        exp = min(2 ** (self._fails - 1), 2 ** 10)
        return min(BACKOFF_BASE_S * exp, BACKOFF_CAP_S)

    def _run_forever(self, stop=None):
        stop = stop or self._stop
        while not stop.is_set():
            if not self._connect_flow():
                # connect failed: wait with backoff, then retry
                self._sleep(self._backoff())
                continue
            self._poll_loop(stop)
            if not stop.is_set():
                # dropped: reconnect with backoff
                self._sleep(self._backoff())

    def _poll_loop(self, stop=None):
        stop = stop or self._stop
        fails = 0
        while not stop.is_set():
            if self._tunnel is None or self._tunnel.poll() is not None:
                break
            try:
                status, payload = self.proxy("GET", "/api/sessions")
                if status == 200 and isinstance(payload, dict):
                    with self._lock:
                        self.cached_sessions = payload.get("sessions") or []
                        self.cached_projects = payload.get("projects") or []
                        self.session_count = len(self.cached_sessions)
                    fails = 0
                else:
                    fails += 1
            except Exception:
                fails += 1
            if fails >= POLL_MAX_FAILS:
                break
            self._sleep(POLL_INTERVAL_S)
        if not stop.is_set():
            self._teardown_tunnel()
            with self._lock:
                if self.state == "connected":
                    self.state = "error"
                    self.error = "隧道断开或远端无响应"
                    self.cached_sessions = []
                    self.cached_projects = []
                    self.session_count = 0

    # ---------------------------------------------------------------- proxy

    def proxy(self, method, path, body=None, timeout=10):
        """Forward one API call through the tunnel with the remote token.
        Returns (status, json)."""
        if self._local_port is None or self._token is None:
            raise RemoteError("未连接")
        return self._http(method,
                          f"http://127.0.0.1:{self._local_port}{path}",
                          token=self._token, body=body, timeout=timeout)


class Hub:
    """Owns all RemoteHost connections + the host store."""

    def __init__(self, store_path, state_dir, ssh_bin="ssh",
                 ssh_config="~/.ssh/config", enabled=True,
                 mk_remote=None):
        from .hosts import HostStore
        self.store = HostStore(store_path)
        self.state_dir = state_dir
        self.ssh_bin = ssh_bin
        self.ssh_config = ssh_config
        self.enabled = enabled
        self._mk_remote = mk_remote or (
            lambda entry: RemoteHost(entry, state_dir, ssh_bin=ssh_bin))
        self._remotes = {}
        self._lock = threading.Lock()

    def _remote(self, entry):
        with self._lock:
            r = self._remotes.get(entry["name"])
            if r is None:
                r = self._mk_remote(entry)
                self._remotes[entry["name"]] = r
            return r

    def get(self, name):
        with self._lock:
            return self._remotes.get(name)

    def auto_connect(self):
        if not self.enabled:
            return
        for entry in self.store.list():
            if entry.get("enabled", True):
                self._remote(entry).connect(background=True)

    def add_host(self, data):
        from .hosts import validate_entry
        entry, err = validate_entry(data)
        if err:
            return None, err
        err = self.store.add(entry)
        if err:
            return None, err
        self._remote(entry).connect(background=True)
        return entry, None

    def remove_host(self, name):
        r = self.get(name)
        if r is not None:
            r.remove()
        self.store.remove(name)
        with self._lock:
            self._remotes.pop(name, None)

    def action(self, name, action):
        r = self.get(name)
        entry = self.store.get(name)
        if r is None and entry is not None:
            r = self._remote(entry)
        if r is None:
            return "未知主机"
        if action == "connect":
            r.connect(background=True)
        elif action == "disconnect":
            r.disconnect()
        elif action == "reconnect":
            r.reconnect()
        else:
            return "未知操作"
        return None

    def hosts_info(self):
        infos = []
        for entry in self.store.list():
            r = self._remote(entry)
            infos.append(r.info())
        return infos

    def merged_sessions(self):
        """Cached sessions from every connected host, tagged with host."""
        out = []
        for entry in self.store.list():
            r = self.get(entry["name"])
            if r is None or r.state != "connected":
                continue
            for s in r.cached_sessions:
                d = dict(s)
                d["host"] = entry["name"]
                out.append(d)
        return out

    def merged_projects(self):
        """Each connected host's own project list, tagged with host."""
        out = []
        for entry in self.store.list():
            r = self.get(entry["name"])
            if r is None or r.state != "connected":
                continue
            for pr in getattr(r, "cached_projects", None) or []:
                if not isinstance(pr, dict) or \
                        pr.get("host", "local") != "local":
                    continue
                d = dict(pr)
                d["host"] = entry["name"]
                out.append(d)
        return out

    def suggestions(self):
        from .hosts import parse_ssh_config
        out = []
        for e in parse_ssh_config(self.ssh_config):
            out.append({"alias": e["alias"], "hostname": e.get("hostname"),
                        "user": e.get("user"), "port": e.get("port")})
        return out
