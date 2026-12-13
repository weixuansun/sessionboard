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
import secrets
import threading
import time
from http import cookies
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs, urlencode, urlunparse

from . import classify as classify_mod
from . import liveness as liveness_mod
from . import slash as slash_mod
from . import summarizer as summarizer_mod
from .control import ControlError
from .parsers import claude, codex, kimi

PARSERS = {"claude": claude, "codex": codex, "kimi": kimi}

ACTIVE_STATES = ("running", "waiting", "idle", "done_unread")

MAX_PROMPT_CHARS = 8000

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
                 unread_hours=24.0, summarizer=None, controller=None):
        self.roots = roots            # tool -> root dir
        self.store = store
        self.liveness = liveness      # Liveness or None (heuristic mode)
        self.now_fn = now_fn or (lambda: int(time.time() * 1000))
        self.unread_hours = float(unread_hours)
        self.summarizer = summarizer  # Summarizer (possibly disabled)
        self.controller = controller  # Controller (possibly disabled) or None
        self._cache = {}              # path -> (mtime, size, Session)
        self._full_cache = {}         # path -> (mtime, size, Session+turns)
        self._lock = threading.Lock()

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

    def _control_view(self, s, d, alive_map):
        """The 'control' object for the detail endpoint."""
        if self.controller is None:
            return {"enabled": False, "channel": "disabled",
                    "can_send": False, "reason": "只读模式 (--no-send)",
                    "mode": None, "pane": None}
        proc = alive_map.get((s.tool, s.id)) if alive_map else None
        return self.controller.status(
            s.tool, s.id, state=d["state"],
            last_event_kind=s.last_event_kind,
            alive=None if alive_map is None else proc is not None,
            pid=proc.pid if proc else None, cwd=s.cwd)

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

    def _decorate(self, s, alive_map, now):
        """Summary dict + store metadata + classified state."""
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
        d.update({"state": state, "alive": alive, "seen_at": seen_at,
                  "collapsed": collapsed, "pinned": pinned})
        return d

    def scan(self):
        """All sessions with state applied, plus liveness mode and now."""
        sessions = self._summaries()
        alive_map = self._alive_map(sessions)
        now = self.now_fn()
        out = []
        for s in sessions:
            d = self._decorate(s, alive_map, now)
            d["ai_summary"] = self._ai_summary(s, d["state"])
            out.append(d)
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
            d["turns"] = [t.to_dict() for t in full.turns]
            d["liveness"] = self.liveness_mode
            d["ai_summary"] = self._ai_summary(full, d["state"])
            d["control"] = self._control_view(full, d, alive_map)
            d["slash_commands"] = slash_mod.commands_for(tool)
            return d
        return None


def make_handler(dashboard: Dashboard, token):
    """Build the request handler class.  token=None means --no-auth."""

    def extract_token(handler):
        auth = handler.headers.get("Authorization") or ""
        if auth.startswith("Bearer "):
            return auth[7:].strip(), None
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
        qs = parse_qs(urlparse(handler.path).query)
        vals = qs.get("token")
        if vals:
            return vals[0], "query"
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
            if not self._authorize():
                return
            path, parts = self._route()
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
            if ref and ref[2] is None:
                tool, sid, _ = ref
                d = dashboard.full(tool, sid)
                if d is None:
                    self._send_json({"error": "not found"}, status=404)
                    return
                # Opening a workflow marks the session seen.
                dashboard.store.mark_seen(tool, sid, dashboard.now_fn())
                self._send_json(d)
                return
            self._send_json({"error": "not found"}, status=404)

        def do_POST(self):
            if not self._authorize():
                return
            # Always consume the body first so HTTP/1.1 keep-alive does not
            # mistake it for the next request line.
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                length = 0
            raw = self.rfile.read(length) if length else b""
            if not same_origin_ok(self):
                self._send_json({"error": "forbidden origin"}, status=403)
                return
            path, parts = self._route()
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
            if not ref or ref[2] not in ("seen", "collapse", "pin", "send"):
                self._send_json({"error": "not found"}, status=404)
                return
            tool, sid, action = ref
            value = True
            body = {}
            if raw:
                try:
                    body = json.loads(raw.decode("utf-8", "replace"))
                    value = bool(body.get("value", True))
                except (json.JSONDecodeError, UnicodeDecodeError):
                    body = {}
            if action == "send":
                prompt = body.get("prompt") if isinstance(body, dict) else ""
                status, payload = dashboard.send(tool, sid,
                                                 prompt if isinstance(
                                                     prompt, str) else "")
                self._send_json(payload, status=status)
                return
            if action == "seen":
                dashboard.store.mark_seen(tool, sid, dashboard.now_fn())
            elif action == "collapse":
                dashboard.store.set_collapsed(tool, sid, value)
            elif action == "pin":
                dashboard.store.set_pinned(tool, sid, value)
            self._send_json({"ok": True})

    return Handler


def build_server(host, port, dashboard, token):
    handler = make_handler(dashboard, token)
    httpd = ThreadingHTTPServer((host, port), handler)
    httpd.daemon_threads = True
    return httpd
