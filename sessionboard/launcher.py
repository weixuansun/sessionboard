"""Launch new agent sessions in detached tmux sessions.

    tmux new-session -d -s sb-<tool>-<hex> -c <project dir> -x 200 -y 50 \
        -P -F '#{pane_pid} #{pane_id}' -- '<shlex-joined agent argv>'

tmux runs the command string through the user's shell, so it is built
with shlex.join() from an argv list: the project path, flags and prompt
can never inject shell syntax.  The tmux call itself is an argv list (no
shell=True anywhere).

Agent commands (interactive TUIs, so the dashboard's tmux chat channel
works for them right away):
  claude: claude [--dangerously-skip-permissions] [-- <first prompt>]
  codex:  codex  [--dangerously-bypass-approvals-and-sandbox] [-- <prompt>]
  kimi:   kimi   [--auto]          (first prompt typed via tmux once the
                                    TUI is ready -- kimi has no
                                    interactive initial-prompt argument)

claude/codex take the first prompt as their documented positional
[PROMPT] argument ("--" keeps a prompt starting with "-" from being
parsed as a flag).  For kimi, full access maps to --auto ("Never Ask"
mode, kimi --help); the headless resume channel keeps using kimi -p,
which always auto-approves.

Everything process-related is injectable for tests (runner, which,
clock, sleeper, spawn_thread).
"""

from __future__ import annotations

import os
import re
import secrets
import shlex
import shutil
import subprocess
import threading
import time

from . import worktree as worktree_mod

TOOLS = ("claude", "codex", "kimi")
TOOL_LABELS = {"claude": "Claude Code", "codex": "Codex", "kimi": "Kimi Code"}
LAUNCH_FA_ARGS = {"claude": ["--dangerously-skip-permissions"],
                  "codex": ["--dangerously-bypass-approvals-and-sandbox"],
                  "kimi": ["--auto"]}
POSITIONAL_PROMPT = {"claude": True, "codex": True, "kimi": False}

# Extra places to look for agent CLIs: a remote agent started over a
# non-login ssh shell, or a GUI-started process on macOS, often has a
# minimal PATH.
EXTRA_BIN_DIRS = ("~/.local/bin", "~/.npm-global/bin", "~/.bun/bin",
                  "~/.cargo/bin", "/opt/homebrew/bin", "/usr/local/bin")
TOOL_EXTRA = {"kimi": ("~/.kimi-code/bin",), "claude": ("~/.claude/local",)}

LAUNCH_TIMEOUT_S = 90.0
READY_MAX_S = 45.0
WATCH_AFTER_READY_S = 20.0

# Start-up dialogs the agent shows in a directory it has not seen before
# ("Trust this project?" in kimi 2.10; claude/codex ask a similar
# folder-trust question).  The launcher never answers them itself: it
# surfaces the dialog to the UI ("attention") and the user decides
# (POST /api/launches/<id>/answer -> Enter = first option, Esc = cancel).
TRUST_RE = re.compile(
    r"(trust this (project|folder|directory)|trust the (files|contents)|"
    r"do you trust|allow codex to work in this folder)", re.I)
# The TUI is ready for input once its status bar is drawn.
READY_MARKERS = {"kimi": ("context:",)}


def resolve_bin(tool, configured=None, which=None, isfile=None):
    """Absolute path of the agent binary, or None."""
    which = which or shutil.which
    isfile = isfile or (lambda p: os.path.isfile(p) and os.access(p, os.X_OK))
    b = configured or tool
    if os.sep in b:
        b = os.path.expanduser(b)
        return b if isfile(b) else None
    found = which(b)
    if found:
        return found
    for d in TOOL_EXTRA.get(tool, ()) + EXTRA_BIN_DIRS:
        cand = os.path.join(os.path.expanduser(d), b)
        if isfile(cand):
            return cand
    return None


def agent_argv(tool, binary, full_access, prompt):
    argv = [binary]
    if full_access:
        argv += LAUNCH_FA_ARGS[tool]
    if prompt and POSITIONAL_PROMPT[tool]:
        argv += ["--", prompt]
    return argv


def tmux_argv(tmux_bin, name, cwd, cmd_argv):
    return [tmux_bin, "new-session", "-d", "-s", name, "-c", cwd,
            "-x", "200", "-y", "50", "-P", "-F", "#{pane_pid} #{pane_id}",
            "--", shlex.join(cmd_argv)]


class LaunchError(Exception):
    """User-facing, secret-free launch failure."""


def _default_runner(argv, timeout=15):
    return subprocess.run(argv, capture_output=True, text=True,
                          timeout=timeout)


class Launcher:
    def __init__(self, disabled_reason=None, bins=None, which=None,
                 runner=None, clock=None, sleeper=None, spawn_thread=None,
                 full_access_enabled=True, ready_max_s=READY_MAX_S,
                 enter_delay=0.5, wall_clock=None, state_dir=None):
        self.disabled_reason = disabled_reason  # None = enabled
        self.bins = dict(bins or {})
        self.full_access_enabled = full_access_enabled
        self.state_dir = state_dir or os.path.expanduser("~/.sessionboard")
        self._which = which or shutil.which
        self._run = runner or _default_runner
        self._clock = clock or time.monotonic
        self._wall = wall_clock or (lambda: int(time.time() * 1000))
        self._sleep = sleeper or time.sleep
        self._spawn = spawn_thread or (
            lambda fn: threading.Thread(target=fn, daemon=True).start())
        self._ready_max = float(ready_max_s)
        self._enter_delay = float(enter_delay)
        self._lock = threading.Lock()
        self.launches = {}          # id -> dict

    @property
    def enabled(self):
        return self.disabled_reason is None

    def tmux_bin(self):
        return resolve_bin("tmux", "tmux", which=self._which)

    def bin_for(self, tool):
        return resolve_bin(tool, self.bins.get(tool), which=self._which)

    def agents_info(self):
        tmux = self.tmux_bin()
        agents = []
        for t in TOOLS:
            b = self.bin_for(t)
            reason = None
            if b is None:
                reason = f"找不到 {self.bins.get(t) or t} 命令（PATH / --{t}-bin）"
            agents.append({"tool": t, "label": TOOL_LABELS[t],
                           "available": b is not None, "bin": b,
                           "reason": reason,
                           "full_access_flag": " ".join(LAUNCH_FA_ARGS[t]),
                           "prompt_via": "argv" if POSITIONAL_PROMPT[t]
                           else "tmux"})
        reason = self.disabled_reason
        if reason is None and tmux is None:
            reason = "找不到 tmux：新建 session 需要 tmux（brew/apt install tmux）"
        return {"enabled": reason is None, "reason": reason,
                "tmux": tmux, "full_access_allowed": self.full_access_enabled,
                "agents": agents}

    # ---------------------------------------------------------------- launch

    def launch(self, tool, cwd, full_access=False, prompt="",
               worktree=False, branch=None, title=None):
        """Start the agent; returns the launch record (dict copy)."""
        if self.disabled_reason:
            raise LaunchError(self.disabled_reason)
        if tool not in TOOLS:
            raise LaunchError(f"未知 agent：{tool}")
        if full_access and not self.full_access_enabled:
            raise LaunchError("完全权限已禁用 (--no-full-access)")
        tmux = self.tmux_bin()
        if tmux is None:
            raise LaunchError("找不到 tmux：新建 session 需要 tmux")
        binary = self.bin_for(tool)
        if binary is None:
            raise LaunchError(f"找不到 {tool} 命令")
        if not os.path.isdir(cwd):
            raise LaunchError(f"目录不存在：{cwd}")
        prompt = (prompt or "").strip()
        project_path = os.path.realpath(cwd)
        launch_cwd = project_path
        wt_branch = None
        if worktree:
            try:
                wt = worktree_mod.create_worktree(
                    project_path, tool=tool, branch=branch,
                    base_dir=worktree_mod.default_worktrees_root(
                        self.state_dir),
                    runner=self._run, which=self._which)
            except worktree_mod.WorktreeError as e:
                raise LaunchError(str(e))
            launch_cwd = wt["path"]
            wt_branch = wt["branch"]
        lid = secrets.token_hex(4)
        name = f"sb-{tool}-{lid[:6]}"
        cmd = agent_argv(tool, binary, full_access, prompt)
        argv = tmux_argv(tmux, name, launch_cwd, cmd)
        started = self._wall()
        try:
            res = self._run(argv)
        except (OSError, subprocess.SubprocessError):
            raise LaunchError("tmux 启动失败")
        if getattr(res, "returncode", 1) != 0:
            err = (getattr(res, "stderr", "") or "").strip().splitlines()
            raise LaunchError("tmux 启动失败" + (f"：{err[-1][:200]}"
                                               if err else ""))
        pane_pid, pane_id = None, None
        parts = (getattr(res, "stdout", "") or "").split()
        if len(parts) >= 2:
            try:
                pane_pid = int(parts[0])
            except ValueError:
                pane_pid = None
            pane_id = parts[1]
        rec = {"id": lid, "tool": tool, "cwd": launch_cwd,
               "project_path": project_path,
               "worktree": bool(worktree), "worktree_branch": wt_branch,
               "title": (" ".join(str(title).split())[:80]
                         if isinstance(title, str) and title.strip()
                         else None),
               "tmux": name,
               "pane_pid": pane_pid, "pane": pane_id or name,
               "full_access": bool(full_access), "started_at": started,
               "t0": self._clock(), "t_wait": self._clock(),
               "status": "starting", "attention": None,
               "prompt_pending": bool(prompt and not POSITIONAL_PROMPT[tool]),
               "prompt_sent": bool(prompt and POSITIONAL_PROMPT[tool]),
               "session_id": None, "error": None,
               "attach": f"tmux attach -t {name}"}
        with self._lock:
            self._gc()
            self.launches[lid] = rec
        print(f"launch: tool={tool} tmux={name} full_access="
              f"{bool(full_access)} prompt_len={len(prompt)}", flush=True)
        self._spawn(lambda: self._watch(lid, tool, tmux, rec["pane"],
                                        prompt if rec["prompt_pending"]
                                        else ""))
        return self.public(rec)

    def _capture(self, tmux, pane):
        try:
            r = self._run([tmux, "capture-pane", "-p", "-t", pane], timeout=5)
        except (OSError, subprocess.SubprocessError):
            return None
        if getattr(r, "returncode", 1) != 0:
            return None
        return r.stdout or ""

    @staticmethod
    def _dialog_excerpt(snap):
        lines = [ln.strip(" \u2502\u2500\u256d\u256e\u2570\u256f")
                 for ln in snap.splitlines()]
        lines = [ln.strip() for ln in lines if ln.strip()]
        return "\n".join(lines[:12])[:600]

    def _watch(self, lid, tool, tmux, pane, prompt):
        """Watch the new pane for a start-up trust dialog (surfaced to the
        UI, never auto-answered) and, for agents without an initial-prompt
        argument, type the first prompt once the TUI is ready."""
        t0 = self._clock()
        last, stable = None, 0
        ready_at = None
        pending = bool(prompt)
        markers = READY_MARKERS.get(tool)
        while True:
            rec = self.get(lid)
            if rec is None:
                return
            if rec.get("attention") is None:
                waited = self._clock() - rec.get("t_wait", t0)
                if pending and waited > self._ready_max:
                    self._set(lid, prompt_pending=False,
                              error="TUI 一直没有就绪，首条消息未发送")
                    return
                if not pending and ready_at is not None and \
                        self._clock() - ready_at > WATCH_AFTER_READY_S:
                    return
                if self._clock() - t0 > LAUNCH_TIMEOUT_S * 3:
                    return
            snap = self._capture(tmux, pane)
            if snap is None:
                if pending:
                    self._set(lid, prompt_pending=False,
                              error="tmux 会话已结束（agent 启动后退出），"
                                    "首条消息未发送")
                return
            if TRUST_RE.search(snap):
                if rec.get("attention") is None:
                    self._set(lid, attention={
                        "kind": "trust",
                        "text": self._dialog_excerpt(snap)})
                self._sleep(0.5)
                continue
            if rec.get("attention") is not None:
                self._set(lid, attention=None, t_wait=self._clock())
            if snap.strip() and snap == last:
                stable += 1
            else:
                stable = 0
            last = snap
            if markers:
                ready = any(m in snap for m in markers)
            else:
                ready = stable >= 3 and self._clock() - t0 >= 2.0
            if ready and ready_at is None:
                ready_at = self._clock()
            if pending and ready:
                self._sleep(1.0)
                again = self._capture(tmux, pane)
                if again is None or TRUST_RE.search(again):
                    continue
                self._type(lid, tmux, pane, prompt)
                pending = False
                continue
            self._sleep(0.5)

    def _type(self, lid, tmux, pane, prompt):
        text = " ".join(prompt.split())
        r1 = self._run([tmux, "send-keys", "-t", pane, "-l", "--", text])
        ok = getattr(r1, "returncode", 1) == 0
        if ok:
            self._sleep(self._enter_delay)
            r2 = self._run([tmux, "send-keys", "-t", pane, "Enter"])
            ok = getattr(r2, "returncode", 1) == 0
        if ok:
            self._set(lid, prompt_pending=False, prompt_sent=True)
        else:
            self._set(lid, prompt_pending=False,
                      error="首条消息发送失败（tmux send-keys）")

    def answer(self, lid, choice):
        """User's answer to a start-up dialog: accept = Enter (the
        highlighted first option, e.g. "Trust and continue"), reject =
        Escape.  Raises LaunchError."""
        rec = self.get(lid)
        if rec is None:
            raise LaunchError("not found")
        if rec.get("attention") is None:
            raise LaunchError("当前没有需要回答的对话框")
        if choice not in ("accept", "reject"):
            raise LaunchError("未知选项")
        tmux = self.tmux_bin()
        if tmux is None:
            raise LaunchError("找不到 tmux")
        key = "Enter" if choice == "accept" else "Escape"
        r = self._run([tmux, "send-keys", "-t", rec["pane"], key])
        if getattr(r, "returncode", 1) != 0:
            raise LaunchError("tmux 发送失败")
        self._set(lid, attention=None, t_wait=self._clock(),
                  answered=choice)
        print(f"launch: tmux={rec['tmux']} dialog answer={choice}",
              flush=True)
        return self.public(self.get(lid))

    def _set(self, lid, **kw):
        with self._lock:
            rec = self.launches.get(lid)
            if rec is not None:
                rec.update(kw)

    def _gc(self):
        now = self._clock()
        for k in [k for k, r in self.launches.items()
                  if now - r["t0"] > 3600]:
            self.launches.pop(k, None)

    @staticmethod
    def public(rec):
        return {k: rec.get(k) for k in
                ("id", "tool", "cwd", "project_path", "worktree",
                 "worktree_branch", "title", "tmux", "pane", "full_access",
                 "started_at", "status", "prompt_pending", "prompt_sent",
                 "session_id", "error", "attach", "attention")}

    def get(self, lid):
        with self._lock:
            rec = self.launches.get(lid)
            return dict(rec) if rec else None

    def claimed_ids(self, exclude=None):
        with self._lock:
            return {(r["tool"], r["session_id"]) for k, r in
                    self.launches.items()
                    if r.get("session_id") and k != exclude}

    def tmux_alive(self, rec):
        tmux = self.tmux_bin()
        if tmux is None:
            return False
        try:
            r = self._run([tmux, "has-session", "-t", "=" + rec["tmux"]],
                          timeout=5)
        except (OSError, subprocess.SubprocessError):
            return True     # unknown: don't fail the launch on a hiccup
        return getattr(r, "returncode", 1) == 0

    def elapsed(self, rec):
        """Seconds waited for the session log, counted from launch or
        from the last dialog answer (time spent on a dialog is free)."""
        return self._clock() - rec.get("t_wait", rec["t0"])
