"""HTTP server: JSON API + single static page, token auth, stdlib only.

Auth
----
Every request (page, static, API) requires the token, accepted as:
  * cookie  sb_token (HttpOnly, SameSite=Strict, Path=/)
  * header  Authorization: Bearer <token>
  * query   ?token=<token> -- on success the server sets the cookie and
    302-redirects to the same URL without the token param.
Comparison uses hmac.compare_digest.  Failures: /api/* gets
401 {"error":"unauthorized"}; browser page requests (Accept: text/html)
get a small 401 HTML page (no redirect loops).  --no-auth disables all of
this (with a loud startup warning).  State-changing POSTs additionally
reject a foreign Origin header (host mismatch).

Access logs never include the query string, so tokens are not logged.
"""

from __future__ import annotations

import hmac
import json
import os
import queue
import re
import secrets
import threading
import time
from http import cookies
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs, urlencode, urlunparse

from . import classify as classify_mod
from . import events as events_mod
from . import liveness as liveness_mod
from . import slash as slash_mod
from . import summarizer as summarizer_mod
from . import worktree as worktree_mod
from .control import ControlError
from .launcher import LaunchError, LAUNCH_TIMEOUT_S
from .projects import ProjectMapper, build_projects, validate_path
from .parsers import claude, codex, kimi

STATIC_CONTENT_TYPES = {
    ".css": "text/css; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".svg": "image/svg+xml",
    ".html": "text/html; charset=utf-8",
}
SAFE_STATIC_RE = re.compile(r"^[A-Za-z0-9._-]+\.(css|js|svg|html)$")

PARSERS = {"claude": claude, "codex": codex, "kimi": kimi}

ACTIVE_STATES = ("running", "waiting", "idle", "done_unread")

MAX_PROMPT_CHARS = 8000

LAUNCH_ID_RE = re.compile(r"^[0-9a-f]{8}$")

STATIC_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                          "static")

UNAUTHORIZED_PAGE = """<!doctype html><html><head><meta charset="utf-8">
<title>sessionboard - token required</title>
<style>body{background:#0f1115;color:#dfe3ea;font-family:system-ui,sans-serif;
display:flex;align-items:center;justify-content:center;height:100vh;margin:0}
.box{max-width:34em;padding:2em;border:1px solid #2a2f3a;border-radius:10px}
code{background:#1c212b;padding:.1em .4em;border-radius:4px}</style></head>
<body><div class="box"><h2>sessionboard</h2>
<p>This dashboard is protected by an access token.</p>
<p>Open the URL printed at server startup, which looks like:<br>
<code>http://&lt;host&gt;:&lt;port&gt;/?token=...</code></p>
<p>The token lives in <code>~/.sessionboard/token</code> on the machine
running sessionboard.</p></div></body></html>"""


def load_or_create_token(path: str) -> str:
    """Read the token file, creating it (0600, dir 0700) on first start."""
    path = os.path.expanduser(path)
    try:
        with open(path, "r", encoding="utf-8") as f:
            token = f.read().strip()
        if token:
            return token
    except OSError:
        pass
    d = os.path.dirname(path)
    if d:
        os.makedirs(d, mode=0o700, exist_ok=True)
        try:
            os.chmod(d, 0o700)
        except OSError:
            pass
    token = secrets.token_urlsafe(24)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(token + "\n")
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    return token


class Dashboard:
    """Scans session roots, caches summaries, applies liveness + state."""

    def __init__(self, roots: dict, store, liveness=None, now_fn=None,
                 unread_hours=24.0, summarizer=None, controller=None,
                 hub=None, projects=None, launcher=None, pid_in_pane=None,
                 launch_timeout_s=LAUNCH_TIMEOUT_S):
        self.roots = roots            # tool -> root dir
        self.store = store
        self.liveness = liveness      # Liveness or None (heuristic mode)
        self.now_fn = now_fn or (lambda: int(time.time() * 1000))
        self.unread_hours = float(unread_hours)
        self.summarizer = summarizer  # Summarizer (possibly disabled)
        self.controller = controller  # Controller (possibly disabled) or None
        self.hub = hub                # Hub (multi-host) or None
        self.projects = projects      # ProjectStore or None
        self.mapper = ProjectMapper(projects)
        self.launcher = launcher      # Launcher or None (= --no-launch)
        self._pid_in_pane = pid_in_pane
        self.launch_timeout_s = float(launch_timeout_s)
        self._cache = {}              # path -> (mtime, size, Session)
        self._full_cache = {}         # path -> (mtime, size, Session+turns)
        self._lock = threading.Lock()
        self.events = events_mod.EventBroker(self.scan)

    def notify_change(self):
        if self.events is not None:
            self.events.notify()

    @property
    def liveness_mode(self) -> str:
        if self.liveness is not None and self.liveness.enabled:
            return "ps"
        return "heuristic"

    @staticmethod
    def _stat_target(tool, path):
        if tool == "kimi":
            wire = os.path.join(path, "agents", "main", "wire.jsonl")
            return wire if os.path.isfile(wire) else path
        return path

    def _summary(self, tool, path):
        target = self._stat_target(tool, path)
        try:
            st = os.stat(target)
        except OSError:
            return None
        key = path
        with self._lock:
            hit = self._cache.get(key)
            if hit and hit[0] == st.st_mtime_ns and hit[1] == st.st_size:
                return hit[2]
        try:
            session = PARSERS[tool].parse_summary(path)
        except Exception:
            return None  # never let one bad log kill the board
        with self._lock:
            self._cache[key] = (st.st_mtime_ns, st.st_size, session)
        return session

    def _summaries(self):
        """All session summaries across all roots (cached)."""
        sessions = []
        for tool, root in self.roots.items():
            parser = PARSERS.get(tool)
            if parser is None:
                continue
            for path in parser.discover(root) or []:
                s = self._summary(tool, path)
                if s is not None:
                    sessions.append(s)
        return sessions

    def _full(self, tool, path):
        """parse_full with the same (path, mtime, size) cache as summaries,
        so the poll path can count steps cheaply for active sessions."""
        target = self._stat_target(tool, path)
        try:
            st = os.stat(target)
        except OSError:
            return None
        with self._lock:
            hit = self._full_cache.get(path)
            if hit and hit[0] == st.st_mtime_ns and hit[1] == st.st_size:
                return hit[2]
        try:
            session = PARSERS[tool].parse_full(path)
        except Exception:
            return None
        with self._lock:
            self._full_cache[path] = (st.st_mtime_ns, st.st_size, session)
        return session

    def _full_for_session(self, tool, session_id):
        parser = PARSERS.get(tool)
        if parser is None:
            return None
        for path in parser.discover(self.roots.get(tool, "")) or []:
            s = self._summary(tool, path)
            if s is not None and s.id == session_id:
                return self._full(tool, path)
        return None

    def _ai_summary(self, s, state):
        """Attach/refresh the AI summary for an active session.  Cheap:
        enqueues (never blocks) and returns the cached view."""
        sm = self.summarizer
        if sm is None or not sm.enabled or state not in ACTIVE_STATES:
            return None
        full = self._full_for_session(s.tool, s.id)
        if full is None:
            return sm.view(s.tool, s.id)
        step_key = summarizer_mod.step_key_for(s.tool, s.id, full.turns)
        excerpt = summarizer_mod.build_excerpt(s.first_prompt, full.turns,
                                               last_n=sm.last_n, state=state)
        sm.consider(s.tool, s.id, step_key, excerpt)
        return sm.view(s.tool, s.id, step_key)

    def _ai_summary_remote(self, host, s):
        """AI summary for a remote session: generated ON THE HUB (the key
        never leaves it).  The remote full session is fetched lazily in
        the summarizer worker thread, never in the poll path."""
        sm = self.summarizer
        if sm is None or not sm.enabled or self.hub is None or \
                s.get("state") not in ACTIVE_STATES:
            return None
        tool_key = f"{host}:{s.get('tool')}"
        step_key = (f"{tool_key}:{s.get('id')}:{s.get('updated_at')}-"
                    f"{s.get('last_event_kind')}")

        def excerpt_fn():
            status, d = self.proxy(host, "GET",
                                   f"/api/sessions/{s.get('tool')}/"
                                   f"{s.get('id')}", timeout=20)
            if status != 200:
                raise RuntimeError("remote fetch failed")
            return summarizer_mod.build_excerpt(
                s.get("first_prompt"), d.get("turns") or [],
                last_n=sm.last_n)

        sm.consider(tool_key, s.get("id"), step_key, excerpt_fn)
        return sm.view(tool_key, s.get("id"), step_key)

    # -- hub (multi-host) ---------------------------------------------------

    def hosts_info(self):
        ctl = self.controller
        local = {"name": "local", "label": "本机", "state": "connected",
                 "phase": None, "error": None,
                 "read_only": not bool(ctl and not ctl.disabled),
                 "no_full_access": not bool(ctl and ctl.full_access_enabled),
                 "connected_at": None,
                 "session_count": len(self._summaries())}
        hosts = [local]
        if self.hub is not None:
            hosts.extend(self.hub.hosts_info())
        return {"hosts": hosts}

    def ssh_suggestions(self):
        if self.hub is None:
            return {"hosts": []}
        return {"hosts": self.hub.suggestions()}

    def add_host(self, data):
        if self.hub is None or not self.hub.enabled:
            return 404, {"error": "多主机模式已禁用 (--no-hosts)"}
        if not isinstance(data, dict):
            return 400, {"error": "请求格式错误"}
        entry, err = self.hub.add_host(data)
        if err:
            return 400, {"error": err}
        return 200, {"ok": True, "host": entry}

    def host_action(self, name, action):
        if self.hub is None:
            return 404, {"error": "多主机模式已禁用 (--no-hosts)"}
        if action == "remove":
            self.hub.remove_host(name)
            return 200, {"ok": True}
        if action in ("connect", "disconnect", "reconnect"):
            err = self.hub.action(name, action)
            if err:
                return 404, {"error": err}
            return 200, {"ok": True}
        return 404, {"error": "未知操作"}

    def proxy(self, host, method, path, body=None, timeout=10):
        """Forward a request to a connected remote host."""
        if self.hub is None:
            return 404, {"error": "多主机模式已禁用 (--no-hosts)"}
        r = self.hub.get(host)
        if r is None:
            return 404, {"error": f"未知主机 {host}"}
        if r.state != "connected":
            return 503, {"error": f"主机 {host} 未连接（{r.state}）"}
        try:
            return r.proxy(method, path, body=body, timeout=timeout)
        except Exception:
            return 502, {"error": "远端请求失败"}

    def host_session_get(self, host, tool, sid):
        if host == "local":
            d = self.full(tool, sid)
            if d is None:
                return 404, {"error": "not found"}
            self.store.mark_seen(tool, sid, self.now_fn())
            self.notify_change()
            return 200, d
        return self.proxy(host, "GET", f"/api/sessions/{tool}/{sid}",
                          timeout=15)

    def host_session_pane(self, host, tool, sid):
        if host == "local":
            return self.pane_snapshot(tool, sid)
        return self.proxy(host, "GET", f"/api/sessions/{tool}/{sid}/pane",
                          timeout=10)

    def host_session_post(self, host, tool, sid, action, body):
        body = body if isinstance(body, dict) else {}
        if host == "local":
            if action == "seen":
                self.store.mark_seen(tool, sid, self.now_fn())
                self.notify_change()
                return 200, {"ok": True}
            if action == "collapse":
                self.store.set_collapsed(tool, sid,
                                         bool(body.get("value", True)))
                self.notify_change()
                return 200, {"ok": True}
            if action == "pin":
                self.store.set_pinned(tool, sid,
                                      bool(body.get("value", True)))
                self.notify_change()
                return 200, {"ok": True}
            if action == "meta":
                res = self.set_meta(tool, sid, body)
                if res[0] == 200:
                    self.notify_change()
                return res
            if action == "send":
                prompt = body.get("prompt")
                res = self.send(tool, sid,
                                prompt if isinstance(prompt, str) else "")
                if res[0] == 200:
                    self.notify_change()
                return res
            if action == "interrupt":
                key = body.get("key") if isinstance(body.get("key"), str) \
                    else "ctrl_c"
                res = self.interrupt(tool, sid, key=key)
                if res[0] == 200:
                    self.notify_change()
                return res
            if action == "stop":
                res = self.stop(tool, sid)
                if res[0] == 200:
                    self.notify_change()
                return res
            if action == "approve":
                choice = body.get("choice")
                res = self.approve(tool, sid,
                                   choice if isinstance(choice, str) else "")
                if res[0] == 200:
                    self.notify_change()
                return res
            return 404, {"error": "not found"}
        timeout = 20 if action in ("send", "approve", "interrupt", "stop") \
            else 10
        res = self.proxy(host, "POST",
                         f"/api/sessions/{tool}/{sid}/{action}",
                         body=body, timeout=timeout)
        if res[0] == 200:
            self.notify_change()
        return res

    def host_settings(self, host, body):
        body = body if isinstance(body, dict) else {}
        if host == "local":
            tool = body.get("tool")
            return self.set_full_access(
                tool if isinstance(tool, str) else "",
                bool(body.get("enabled")))
        return self.proxy(host, "POST", "/api/settings/full-access",
                          body=body)


    # -- projects & launching new sessions -----------------------------------

    def _write_block_reason(self):
        ctl = self.controller
        if ctl is None or ctl.disabled:
            return "只读模式 (--no-send)"
        return None

    def launch_settings(self):
        """Local launch availability (remote hosts report their own via
        /api/hosts/<h>/agents)."""
        reason = self._write_block_reason()
        if reason is None and self.launcher is None:
            reason = "新建 session 已禁用 (--no-launch)"
        if reason is None and not self.launcher.enabled:
            reason = self.launcher.disabled_reason
        return {"enabled": reason is None, "reason": reason,
                "projects_enabled": self._write_block_reason() is None,
                # applies to every host (a hub refuses remote launches too)
                "hub_block": self._hub_launch_block()}

    def create_project(self, host, body):
        body = body if isinstance(body, dict) else {}
        reason = self._write_block_reason()
        if reason:
            return 403, {"error": reason}
        if host != "local":
            status, d = self.proxy(host, "POST", "/api/projects",
                                   body={"path": body.get("path"),
                                         "create": bool(body.get("create")),
                                         "name": body.get("name")},
                                   timeout=15)
            if status == 200 and isinstance(d, dict) and \
                    isinstance(d.get("project"), dict):
                d["project"]["host"] = host
            return status, d
        if self.projects is None:
            return 404, {"error": "projects 未启用"}
        path, err = validate_path(body.get("path"),
                                  create=bool(body.get("create")))
        if err:
            return 400, {"error": err}
        entry = self.projects.add(path, body.get("name") if isinstance(
            body.get("name"), str) else None, now_ms=self.now_fn())
        entry["host"] = "local"
        self.notify_change()
        return 200, {"ok": True, "project": entry}

    def remove_project(self, host, body):
        body = body if isinstance(body, dict) else {}
        reason = self._write_block_reason()
        if reason:
            return 403, {"error": reason}
        if host != "local":
            res = self.proxy(host, "POST", "/api/projects/remove",
                             body={"path": body.get("path")})
            if res[0] == 200:
                self.notify_change()
            return res
        path = body.get("path")
        if self.projects is None or not isinstance(path, str) or \
                not self.projects.remove(path):
            return 404, {"error": "没有这个已保存的 project"}
        self.notify_change()
        return 200, {"ok": True}

    def agents(self, host):
        if host != "local":
            hub_block = self._hub_launch_block()
            status, d = self.proxy(host, "GET", "/api/agents")
            if status == 200 and isinstance(d, dict) and hub_block:
                d = dict(d, enabled=False, reason=hub_block)
            return status, d
        if self.launcher is None:
            return 200, {"enabled": False,
                         "reason": self.launch_settings()["reason"],
                         "tmux": None, "full_access_allowed": False,
                         "agents": []}
        info = self.launcher.agents_info()
        block = self._write_block_reason()
        if block:
            info.update(enabled=False, reason=block)
        ctl = self.controller
        info["full_access_allowed"] = bool(
            info["full_access_allowed"] and ctl and ctl.full_access_enabled
            and not ctl.disabled)
        info["full_access_default"] = {
            t: bool(info["full_access_allowed"] and
                    self.store.is_full_access(t)) for t in PARSERS}
        return 200, info

    def _hub_launch_block(self):
        reason = self._write_block_reason()
        if reason:
            return reason
        if self.launcher is None:
            return "新建 session 已禁用 (--no-launch)"
        return None

    def launch(self, host, body):
        body = body if isinstance(body, dict) else {}
        block = self._hub_launch_block()
        if block:
            return 403, {"error": block}
        tool = body.get("tool")
        prompt = body.get("prompt")
        prompt = prompt.strip() if isinstance(prompt, str) else ""
        if len(prompt) > MAX_PROMPT_CHARS:
            return 400, {"error": f"消息太长（最多 {MAX_PROMPT_CHARS} 字符）"}
        if tool not in PARSERS:
            return 400, {"error": f"未知 agent：{tool}"}
        fa = bool(body.get("full_access"))
        wt = bool(body.get("worktree"))
        branch = body.get("branch") if isinstance(body.get("branch"), str) \
            else None
        title = body.get("title") if isinstance(body.get("title"), str) \
            else None
        if host != "local":
            status, d = self.proxy(host, "POST", "/api/launch",
                                   body={"tool": tool,
                                         "path": body.get("path"),
                                         "full_access": fa,
                                         "prompt": prompt,
                                         "worktree": wt,
                                         "branch": branch,
                                         "title": title}, timeout=25)
            if isinstance(d, dict) and status == 200 and \
                    isinstance(d.get("launch"), dict):
                d["launch"]["host"] = host
            if status == 200:
                self.notify_change()
            return status, d
        if not self.launcher.enabled:
            return 403, {"error": self.launcher.disabled_reason}
        ctl = self.controller
        if fa and not (ctl and ctl.full_access_enabled):
            return 403, {"error": "完全权限已禁用 (--no-full-access)"}
        path, err = validate_path(body.get("path"), create=False)
        if err:
            return 400, {"error": err}
        try:
            rec = self.launcher.launch(tool, path, full_access=fa,
                                       prompt=prompt, worktree=wt,
                                       branch=branch, title=title)
        except LaunchError as e:
            return 409, {"error": str(e)}
        except Exception:
            return 500, {"error": "启动失败"}
        rec["host"] = "local"
        self.notify_change()
        return 200, {"ok": True, "launch": rec}

    def launch_get(self, host, lid):
        if not isinstance(lid, str) or not LAUNCH_ID_RE.match(lid):
            return 404, {"error": "not found"}
        if host != "local":
            status, d = self.proxy(host, "GET", f"/api/launches/{lid}")
            if isinstance(d, dict) and isinstance(d.get("launch"), dict):
                d["launch"]["host"] = host
            return status, d
        if self.launcher is None:
            return 404, {"error": "not found"}
        rec = self.launcher.get(lid)
        if rec is None:
            return 404, {"error": "not found"}
        if rec["status"] == "starting":
            self._match_launch(rec)
            rec = self.launcher.get(lid)
        out = self.launcher.public(rec)
        out["host"] = "local"
        return 200, {"launch": out}

    def launch_answer(self, host, lid, body):
        body = body if isinstance(body, dict) else {}
        if not isinstance(lid, str) or not LAUNCH_ID_RE.match(lid):
            return 404, {"error": "not found"}
        block = self._hub_launch_block()
        if block:
            return 403, {"error": block}
        choice = body.get("choice")
        if choice not in ("accept", "reject"):
            return 400, {"error": "choice 必须是 accept 或 reject"}
        if host != "local":
            return self.proxy(host, "POST", f"/api/launches/{lid}/answer",
                              body={"choice": choice})
        if self.launcher is None or self.launcher.get(lid) is None:
            return 404, {"error": "not found"}
        try:
            rec = self.launcher.answer(lid, choice)
        except LaunchError as e:
            return 409, {"error": str(e)}
        rec["host"] = "local"
        return 200, {"ok": True, "launch": rec}

    def _match_launch(self, rec):
        """Find the session a launch produced: same tool, same (real) cwd,
        started after the launch (5 s slack), not claimed by another
        launch; prefer the one whose live process runs in the launch's
        tmux pane."""
        lid = rec["id"]
        claimed = self.launcher.claimed_ids(exclude=lid)
        cands = []
        sessions = self._summaries()
        for s in sessions:
            if s.tool != rec["tool"] or (s.tool, s.id) in claimed:
                continue
            if not s.cwd or os.path.realpath(
                    os.path.expanduser(s.cwd)) != rec["cwd"]:
                continue
            if (s.started_at or 0) < rec["started_at"] - 5000:
                continue
            cands.append(s)
        chosen = None
        if cands:
            if rec.get("pane_pid") and self._pid_in_pane:
                alive_map = self._alive_map(sessions) or {}
                for s in cands:
                    proc = alive_map.get((s.tool, s.id))
                    if proc and self._pid_in_pane(proc.pid,
                                                  rec["pane_pid"]):
                        chosen = s
                        break
            if chosen is None:
                chosen = min(cands, key=lambda s: s.started_at or 0)
        if chosen is not None:
            self.launcher._set(lid, status="ready", session_id=chosen.id)
            if rec.get("title"):
                self.store.set_meta(chosen.tool, chosen.id,
                                    title=rec.get("title"))
            self.store.set_launch_meta(
                chosen.tool, chosen.id,
                tmux=rec.get("tmux"),
                pane=rec.get("pane"),
                worktree_branch=rec.get("worktree_branch"),
                parent_project=rec.get("project_path") if rec.get("worktree")
                else None)
            self.notify_change()
            return
        if rec.get("attention") is not None:
            return          # waiting on the user (start-up dialog)
        if self.launcher.elapsed(rec) > self.launch_timeout_s:
            self.launcher._set(
                lid, status="error",
                error=("等待会话日志超时：agent 已在 tmux 会话 "
                       f"{rec['tmux']} 中运行，但还没有写出会话日志"
                       "（没有首条消息时，部分 agent 要等你发出第一条消息"
                       f"才创建日志）。可用 {rec['attach']} 查看"))
        elif not self.launcher.tmux_alive(rec):
            self.launcher._set(
                lid, status="error",
                error=(f"tmux 会话 {rec['tmux']} 已结束：agent 启动后退出了。"
                       "请在终端里手动运行该 agent 查看原因"
                       "（未登录 / 配置错误等）"))

    def _control_view(self, s, d, alive_map, capture_approval=False):
        """The 'control' object for the detail endpoint."""
        if self.controller is None:
            return {"enabled": False, "channel": "disabled",
                    "can_send": False, "reason": "只读模式 (--no-send)",
                    "mode": None, "pane": None,
                    "can_interrupt": False, "can_stop": False,
                    "can_approve": False, "approval_text": None}
        proc = alive_map.get((s.tool, s.id)) if alive_map else None
        return self.controller.status(
            s.tool, s.id, state=d["state"],
            last_event_kind=s.last_event_kind,
            alive=None if alive_map is None else proc is not None,
            pid=proc.pid if proc else None, cwd=s.cwd,
            capture_approval=capture_approval,
            updated_at=s.updated_at)

    def _find_session(self, tool, session_id):
        parser = PARSERS.get(tool)
        if parser is None:
            return None
        for path in parser.discover(self.roots.get(tool, "")) or []:
            s = self._summary(tool, path)
            if s is not None and s.id == session_id:
                return s
        return None

    def set_meta(self, tool, session_id, body):
        """POST /meta: update title / note / tags for a session."""
        if tool not in PARSERS:
            return 404, {"error": "not found"}
        if not isinstance(body, dict):
            return 400, {"error": "请求格式错误"}
        title = body.get("title") if "title" in body else None
        note = body.get("note") if "note" in body else None
        tags = body.get("tags") if "tags" in body else None
        meta = self.store.set_meta(tool, session_id, title=title,
                                   note=note, tags=tags)
        return 200, {"ok": True, "meta": meta}

    def interrupt(self, tool, session_id, key="ctrl_c"):
        """POST /interrupt: send Ctrl-C/Esc to tmux or terminate resume."""
        if self.controller is None or self.controller.disabled:
            return 403, {"error": "只读模式 (--no-send)"}
        s = self._find_session(tool, session_id)
        if s is None:
            return 404, {"error": "not found"}
        alive_map = self._alive_map(self._summaries())
        d = self._decorate(s, alive_map, self.now_fn())
        cv = self._control_view(s, d, alive_map)
        try:
            res = self.controller.interrupt(tool, session_id, cv, key=key)
        except ControlError as e:
            return 409, {"error": str(e)}
        except Exception:
            return 500, {"error": "中断失败"}
        return 200, {"ok": True, **res}

    def stop(self, tool, session_id):
        """POST /stop: close tmux pane or terminate resume subprocess."""
        if self.controller is None or self.controller.disabled:
            return 403, {"error": "只读模式 (--no-send)"}
        s = self._find_session(tool, session_id)
        if s is None:
            return 404, {"error": "not found"}
        alive_map = self._alive_map(self._summaries())
        d = self._decorate(s, alive_map, self.now_fn())
        cv = self._control_view(s, d, alive_map)
        try:
            res = self.controller.stop(tool, session_id, cv)
        except ControlError as e:
            return 409, {"error": str(e)}
        except Exception:
            return 500, {"error": "停止失败"}
        return 200, {"ok": True, **res}

    def approve(self, tool, session_id, choice):
        """POST /approve: answer pending approval prompt via tmux."""
        if self.controller is None or self.controller.disabled:
            return 403, {"error": "只读模式 (--no-send)"}
        if choice not in ("accept", "reject", "y", "n"):
            return 400, {"error": "choice 必须是 accept / reject / y / n"}
        s = self._find_session(tool, session_id)
        if s is None:
            return 404, {"error": "not found"}
        alive_map = self._alive_map(self._summaries())
        d = self._decorate(s, alive_map, self.now_fn())
        cv = self._control_view(s, d, alive_map)
        try:
            res = self.controller.approve(tool, session_id, choice, cv)
        except ControlError as e:
            return 409, {"error": str(e)}
        except Exception:
            return 500, {"error": "审批发送失败"}
        return 200, {"ok": True, **res}

    def pane_snapshot(self, tool, session_id):
        """GET /pane: capture tail text of a live tmux pane."""
        if self.controller is None:
            return 404, {"error": "不可用"}
        s = self._find_session(tool, session_id)
        if s is None:
            return 404, {"error": "not found"}
        alive_map = self._alive_map(self._summaries())
        d = self._decorate(s, alive_map, self.now_fn())
        cv = self._control_view(s, d, alive_map)
        pane = cv.get("pane")
        if not pane:
            return 404, {"error": "该会话没有关联的 tmux 窗格"}
        text = self.controller.capture_pane(pane, max_lines=40, max_chars=3600)
        if text is None:
            return 409, {"error": "无法读取 tmux 窗格内容"}
        return 200, {"pane": pane, "text": text}

    def send(self, tool, session_id, prompt):
        """POST /send entry point.  Returns (http_status, payload)."""
        if self.controller is None or self.controller.disabled:
            return 403, {"error": "只读模式 (--no-send)"}
        prompt = (prompt or "").strip()
        if not prompt:
            return 400, {"error": "空消息"}
        if len(prompt) > MAX_PROMPT_CHARS:
            return 400, {"error": f"消息太长（最多 {MAX_PROMPT_CHARS} 字符）"}
        parser = PARSERS.get(tool)
        if parser is None:
            return 404, {"error": "not found"}
        for path in parser.discover(self.roots.get(tool, "")) or []:
            s = self._summary(tool, path)
            if s is None or s.id != session_id:
                continue
            alive_map = self._alive_map(self._summaries())
            d = self._decorate(s, alive_map, self.now_fn())
            cv = self._control_view(s, d, alive_map)
            if not cv["can_send"]:
                return 409, {"error": cv.get("reason") or "现在不能发送"}
            # Slash commands are TUI controls: refuse known non-headless
            # commands on the headless resume channel.
            if cv["channel"] == "resume" and prompt.startswith("/"):
                cmd = slash_mod.find(tool, prompt.split()[0])
                if cmd is not None and not cmd["headless"]:
                    return 400, {"error": "该命令仅 tmux 会话可用"}
            try:
                res = self.controller.send(tool, session_id, prompt, cv,
                                           s.cwd)
            except ControlError as e:
                return 409, {"error": str(e)}
            except Exception:
                return 500, {"error": "发送失败"}
            return 200, {"ok": True, **res}
        return 404, {"error": "not found"}

    def _alive_map(self, sessions):
        """Map (tool, id) -> Proc for live sessions, or None in heuristic
        mode / on scanner failure."""
        if self.liveness_mode != "ps":
            return None
        try:
            return self.liveness.process_map(sessions)
        except Exception:
            return None  # fall back to heuristics on failure

    def _decorate(self, s, alive_map, now, git_cache=None):
        """Summary dict + store metadata + classified state + git info."""
        meta = self.store.get(s.tool, s.id)
        seen_at = meta.get("seen_at")
        collapsed = bool(meta.get("collapsed"))
        pinned = bool(meta.get("pinned"))
        if alive_map is None:
            alive = None
        else:
            alive = (s.tool, s.id) in alive_map
        state = classify_mod.classify(
            {"updated_at": s.updated_at,
             "last_event_kind": s.last_event_kind,
             "collapsed": collapsed},
            alive, seen_at, now,
            unread_window_ms=int(self.unread_hours * 3600_000))
        d = s.summary_dict()
        gi = None
        if s.cwd:
            if git_cache is not None and s.cwd in git_cache:
                gi = git_cache[s.cwd]
            else:
                gi = worktree_mod.git_info(s.cwd)
                if git_cache is not None:
                    git_cache[s.cwd] = gi
        d.update({
            "state": state, "alive": alive, "seen_at": seen_at,
            "collapsed": collapsed, "pinned": pinned,
            "title": meta.get("title") or "",
            "note": meta.get("note") or "",
            "tags": list(meta.get("tags") or []),
            "git_branch": (gi.get("branch") if gi and gi.get("is_git")
                           else meta.get("worktree_branch") or None),
            "is_worktree": bool(gi and gi.get("is_worktree")),
        })
        return d

    def scan(self):
        """All sessions with state applied, plus liveness mode and now."""
        sessions = self._summaries()
        alive_map = self._alive_map(sessions)
        now = self.now_fn()
        git_cache = {}
        out = []
        for s in sessions:
            d = self._decorate(s, alive_map, now, git_cache=git_cache)
            d["host"] = "local"
            d["project_path"] = self.mapper.root_for(s.cwd)
            d["ai_summary"] = self._ai_summary(s, d["state"])
            # For sessions actively waiting on a permission request, report
            # whether web approval is available (cheap: only checked for
            # permission_request sessions).
            if s.last_event_kind == "permission_request" and \
                    self.controller is not None and not self.controller.disabled:
                cv = self._control_view(s, d, alive_map, capture_approval=False)
                d["can_approve"] = bool(cv.get("can_approve"))
            else:
                d["can_approve"] = False
            out.append(d)
        projects = build_projects(out, self.projects, host="local")
        if self.hub is not None and self.hub.enabled:
            for rs in self.hub.merged_sessions():
                rs["ai_summary"] = self._ai_summary_remote(
                    rs.get("host"), rs)
                out.append(rs)
            projects.extend(self.hub.merged_projects())
        sm = self.summarizer
        ctl = self.controller
        send_enabled = bool(ctl and not ctl.disabled)
        fa_allowed = bool(send_enabled and ctl.full_access_enabled)
        fa = {t: bool(fa_allowed and self.store.is_full_access(t))
              for t in PARSERS}
        return {"liveness": self.liveness_mode, "now": now,
                "unread_hours": self.unread_hours,
                "summary": {"enabled": bool(sm and sm.enabled),
                            "model": sm.model if sm and sm.enabled else None},
                "control_settings": {"full_access": fa,
                                     "full_access_allowed": fa_allowed,
                                     "send_enabled": send_enabled},
                "hosts": self.hosts_info()["hosts"],
                "projects": projects,
                "launch_settings": self.launch_settings(),
                "sessions": out}

    def set_full_access(self, tool, enabled):
        """POST /api/settings/full-access.  Returns (http_status, payload)."""
        ctl = self.controller
        if ctl is None or ctl.disabled or not ctl.full_access_enabled:
            return 403, {"error": "完全权限开关已禁用 "
                                  "(--no-send / --no-full-access)"}
        if tool not in PARSERS:
            return 400, {"error": f"未知工具：{tool}"}
        self.store.set_full_access(tool, enabled)
        self.notify_change()
        return 200, {"ok": True,
                     "full_access": self.store.get_settings()
                     ["full_access"]}

    def full(self, tool, session_id):
        """Full workflow for one session (state included), or None."""
        parser = PARSERS.get(tool)
        if parser is None:
            return None
        for path in parser.discover(self.roots.get(tool, "")) or []:
            s = self._summary(tool, path)
            if s is None or s.id != session_id:
                continue
            try:
                full = self._full(tool, path)
            except Exception:
                return None
            if full is None:
                return None
            # Classify like scan() does, so the detail view can show the
            # same state pill.  Matching by cwd needs all sessions, not
            # just this one.
            alive_map = self._alive_map(self._summaries())
            d = self._decorate(full, alive_map, self.now_fn())
            d["project_path"] = self.mapper.root_for(full.cwd)
            d["turns"] = [t.to_dict() for t in full.turns]
            d["liveness"] = self.liveness_mode
            d["ai_summary"] = self._ai_summary(full, d["state"])
            d["control"] = self._control_view(
                full, d, alive_map, capture_approval=True)
            d["slash_commands"] = slash_mod.commands_for(tool)
            return d
        return None


def _swap(res):
    """(status, payload) -> (payload, status) for _send_json(*...)."""
    status, payload = res
    return payload, status


def make_handler(dashboard: Dashboard, token):
    """Build the request handler class.  token=None means --no-auth."""

    def extract_token(handler):
        auth = handler.headers.get("Authorization") or ""
        if auth.startswith("Bearer "):
            return auth[7:].strip(), None
        # An explicit ?token= wins over the cookie: browsers share cookies
        # across ports of one host, so a stale sb_token from another
        # sessionboard on the same host (or a rotated token) must not
        # block the fresh tokenized URL.
        qs = parse_qs(urlparse(handler.path).query)
        vals = qs.get("token")
        if vals:
            return vals[0], "query"
        cookie = handler.headers.get("Cookie")
        if cookie:
            jar = cookies.SimpleCookie()
            try:
                jar.load(cookie)
            except cookies.CookieError:
                jar = {}
            morsel = jar.get("sb_token")
            if morsel is not None:
                return morsel.value, None
        return None, None

    def token_ok(candidate):
        if token is None:
            return True
        if not candidate:
            return False
        return hmac.compare_digest(candidate.encode(), token.encode())

    def same_origin_ok(handler):
        origin = handler.headers.get("Origin")
        if not origin:
            return True
        host = handler.headers.get("Host") or ""
        return urlparse(origin).netloc == host

    class Handler(BaseHTTPRequestHandler):
        server_version = "sessionboard/0.1"
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *args):
            # Never log query strings: they may carry the access token.
            if args and isinstance(args[0], str):
                args = (args[0].split("?", 1)[0],) + tuple(args[1:])
            super().log_message(fmt, *args)

        # -- helpers -----------------------------------------------------

        def _send_json(self, obj, status=200, extra_headers=None):
            body = json.dumps(obj).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            for k, v in (extra_headers or []):
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def _send_html(self, text, status=200, extra_headers=None):
            body = text.encode()
            self.send_response(status)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            for k, v in (extra_headers or []):
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def _send_static(self, name):
            if not SAFE_STATIC_RE.match(name):
                self._send_json({"error": "not found"}, status=404)
                return
            ext = os.path.splitext(name)[1].lower()
            ctype = STATIC_CONTENT_TYPES.get(ext)
            if not ctype:
                self._send_json({"error": "not found"}, status=404)
                return
            fpath = os.path.join(STATIC_DIR, name)
            try:
                with open(fpath, "rb") as f:
                    body = f.read()
            except OSError:
                self._send_json({"error": "not found"}, status=404)
                return
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _send_sse(self):
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache, no-store")
            self.send_header("Connection", "close")
            self.send_header("X-Accel-Buffering", "no")
            self.end_headers()
            self.close_connection = True
            q, initial = dashboard.events.subscribe()
            try:
                if initial is not None:
                    self.wfile.write(events_mod.format_sse("board", initial))
                    self.wfile.flush()
                while True:
                    try:
                        chunk = q.get(timeout=20.0)
                    except queue.Empty:
                        chunk = b": ping\n\n"
                    if chunk is None:
                        break
                    self.wfile.write(chunk)
                    self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass
            finally:
                dashboard.events.unsubscribe(q)

        def _unauthorized(self):
            accept = self.headers.get("Accept") or ""
            if self.path.startswith("/api") or "text/html" not in accept:
                self._send_json({"error": "unauthorized"}, status=401)
            else:
                self._send_html(UNAUTHORIZED_PAGE, status=401)

        def _authorize(self):
            """True when the request may proceed; handles the ?token=
            redirect itself.  Returns False after responding on failure."""
            if token is None:
                return True
            candidate, source = extract_token(self)
            if not token_ok(candidate):
                self._unauthorized()
                return False
            if source == "query":
                # Valid token in the URL: set the cookie and redirect to
                # the same URL without the token param.
                parsed = urlparse(self.path)
                qs = parse_qs(parsed.query)
                qs.pop("token", None)
                clean_qs = urlencode(qs, doseq=True)
                target = urlunparse((parsed.scheme, parsed.netloc,
                                     parsed.path, parsed.params, clean_qs,
                                     parsed.fragment))
                jar = cookies.SimpleCookie()
                jar["sb_token"] = candidate
                jar["sb_token"]["path"] = "/"
                jar["sb_token"]["httponly"] = True
                jar["sb_token"]["samesite"] = "Strict"
                self.send_response(302)
                self.send_header("Location", target or "/")
                self.send_header("Set-Cookie",
                                 jar["sb_token"].OutputString())
                self.send_header("Content-Length", "0")
                self.end_headers()
                return False
            return True

        def _route(self):
            parsed = urlparse(self.path)
            parts = [p for p in parsed.path.split("/") if p]
            return parsed.path, parts

        def _session_ref(self, parts):
            # /api/sessions/<tool>/<id>[/action] -> (tool, id, action)
            if len(parts) >= 4 and parts[0] == "api" and parts[1] == "sessions":
                tool = parts[2]
                action = parts[4] if len(parts) >= 5 else None
                sid = parts[3]
                return tool, sid, action
            return None

        # -- verbs --------------------------------------------------------

        def do_GET(self):
            path, parts = self._route()
            # unauthenticated health probe for tunnel checks (no data)
            if path == "/healthz":
                self._send_json({"ok": True})
                return
            if not self._authorize():
                return
            if path == "/api/events":
                self._send_sse()
                return
            if len(parts) == 2 and parts[0] == "static":
                self._send_static(parts[1])
                return
            if path == "/api/hosts":
                self._send_json(dashboard.hosts_info())
                return
            if path == "/api/agents":
                self._send_json(*_swap(dashboard.agents("local")))
                return
            if len(parts) == 3 and parts[:2] == ["api", "launches"]:
                self._send_json(*_swap(dashboard.launch_get("local",
                                                            parts[2])))
                return
            if path == "/api/projects":
                self._send_json({"projects": [
                    p for p in dashboard.scan()["projects"]
                    if p.get("host") == "local"]})
                return
            if len(parts) == 4 and parts[:2] == ["api", "hosts"] and \
                    parts[3] == "agents":
                self._send_json(*_swap(dashboard.agents(parts[2])))
                return
            if len(parts) == 5 and parts[:2] == ["api", "hosts"] and \
                    parts[3] == "launches":
                self._send_json(*_swap(dashboard.launch_get(parts[2],
                                                            parts[4])))
                return
            if path == "/api/ssh-config-hosts":
                self._send_json(dashboard.ssh_suggestions())
                return
            if len(parts) == 6 and parts[:2] == ["api", "hosts"] and \
                    parts[3] == "sessions":
                status, payload = dashboard.host_session_get(
                    parts[2], parts[4], parts[5])
                self._send_json(payload, status=status)
                return
            if len(parts) == 7 and parts[:2] == ["api", "hosts"] and \
                    parts[3] == "sessions" and parts[6] == "pane":
                status, payload = dashboard.host_session_pane(
                    parts[2], parts[4], parts[5])
                self._send_json(payload, status=status)
                return
            if path == "/" or path == "/index.html":
                try:
                    with open(os.path.join(STATIC_DIR, "index.html"),
                              encoding="utf-8") as f:
                        self._send_html(f.read())
                except OSError:
                    self._send_html("<h1>index.html missing</h1>", 500)
                return
            if path == "/api/sessions":
                self._send_json(dashboard.scan())
                return
            ref = self._session_ref(parts)
            if ref and ref[2] == "pane":
                status, payload = dashboard.pane_snapshot(ref[0], ref[1])
                self._send_json(payload, status=status)
                return
            if ref and ref[2] is None:
                tool, sid, _ = ref
                d = dashboard.full(tool, sid)
                if d is None:
                    self._send_json({"error": "not found"}, status=404)
                    return
                # Opening a workflow marks the session seen.
                dashboard.store.mark_seen(tool, sid, dashboard.now_fn())
                dashboard.notify_change()
                self._send_json(d)
                return
            self._send_json({"error": "not found"}, status=404)

        def do_POST(self):
            # Always consume the body first (even before auth) so HTTP/1.1
            # keep-alive does not mistake it for the next request line.
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                length = 0
            raw = self.rfile.read(length) if length else b""
            if not self._authorize():
                return
            if not same_origin_ok(self):
                self._send_json({"error": "forbidden origin"}, status=403)
                return
            path, parts = self._route()

            def _body():
                if not raw:
                    return {}
                try:
                    data = json.loads(raw.decode("utf-8", "replace"))
                    return data if isinstance(data, dict) else {}
                except (json.JSONDecodeError, UnicodeDecodeError):
                    return {}

            if path == "/api/hosts":
                status, payload = dashboard.add_host(_body())
                self._send_json(payload, status=status)
                return
            if path == "/api/projects":
                self._send_json(*_swap(dashboard.create_project(
                    "local", _body())))
                return
            if path == "/api/projects/remove":
                self._send_json(*_swap(dashboard.remove_project(
                    "local", _body())))
                return
            if path == "/api/launch":
                self._send_json(*_swap(dashboard.launch("local", _body())))
                return
            if len(parts) == 4 and parts[:2] == ["api", "launches"] and \
                    parts[3] == "answer":
                self._send_json(*_swap(dashboard.launch_answer(
                    "local", parts[2], _body())))
                return
            if len(parts) == 6 and parts[:2] == ["api", "hosts"] and \
                    parts[3] == "launches" and parts[5] == "answer":
                self._send_json(*_swap(dashboard.launch_answer(
                    parts[2], parts[4], _body())))
                return
            if len(parts) == 4 and parts[:2] == ["api", "hosts"] and \
                    parts[3] in ("projects", "launch"):
                fn = dashboard.create_project if parts[3] == "projects" \
                    else dashboard.launch
                self._send_json(*_swap(fn(parts[2], _body())))
                return
            if len(parts) == 5 and parts[:2] == ["api", "hosts"] and \
                    parts[3] == "projects" and parts[4] == "remove":
                self._send_json(*_swap(dashboard.remove_project(
                    parts[2], _body())))
                return
            if len(parts) == 4 and parts[:2] == ["api", "hosts"] and \
                    parts[3] in ("connect", "disconnect", "reconnect",
                                 "remove"):
                status, payload = dashboard.host_action(parts[2], parts[3])
                self._send_json(payload, status=status)
                return
            if len(parts) == 5 and parts[:2] == ["api", "hosts"] and \
                    parts[3] == "settings" and parts[4] == "full-access":
                status, payload = dashboard.host_settings(parts[2],
                                                          _body())
                self._send_json(payload, status=status)
                return
            if len(parts) == 7 and parts[:2] == ["api", "hosts"] and \
                    parts[3] == "sessions":
                status, payload = dashboard.host_session_post(
                    parts[2], parts[4], parts[5], parts[6], _body())
                self._send_json(payload, status=status)
                return
            if path == "/api/settings/full-access":
                try:
                    body = json.loads(raw.decode("utf-8", "replace")) \
                        if raw else {}
                except (json.JSONDecodeError, UnicodeDecodeError):
                    body = {}
                tool = body.get("tool") if isinstance(body, dict) else None
                enabled = bool(body.get("enabled")) \
                    if isinstance(body, dict) else False
                status, payload = dashboard.set_full_access(
                    tool if isinstance(tool, str) else "", enabled)
                self._send_json(payload, status=status)
                return
            ref = self._session_ref(parts)
            if not ref or ref[2] not in (
                    "seen", "collapse", "pin", "send", "meta",
                    "interrupt", "stop", "approve"):
                self._send_json({"error": "not found"}, status=404)
                return
            tool, sid, action = ref
            body = _body()
            status, payload = dashboard.host_session_post(
                "local", tool, sid, action, body)
            self._send_json(payload, status=status)

    return Handler


def build_server(host, port, dashboard, token):
    handler = make_handler(dashboard, token)
    httpd = ThreadingHTTPServer((host, port), handler)
    httpd.daemon_threads = True
    orig_close = httpd.server_close

    def _close():
        try:
            if getattr(dashboard, "events", None) is not None:
                dashboard.events.close()
        finally:
            orig_close()

    httpd.server_close = _close
    return httpd
