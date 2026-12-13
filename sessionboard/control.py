"""Chat-style control: deliver a user prompt to a running/exited session.

Channels (decided per session in status()):
  tmux   -- the CLI process is alive AND lives in a tmux pane: we type the
            text into the pane (`tmux send-keys -t <pane> -l -- <text>`
            then a separate Enter).  Identical to typing in the terminal;
            permissions are whatever the terminal session has.
  resume -- the process is gone: relaunch the CLI headlessly so it resumes
            the session and writes to the same log file:
              claude: [claude, -p, --resume, <id>, *args, --, <prompt>]
              codex:  [codex, exec, *args, resume, <id>, --, <prompt>]
              kimi:   [kimi, -S, <id>, --prompt=<prompt>, *args]
            Detached (start_new_session, stdin DEVNULL), cwd = the
            session's workDir (must exist), output to
            <state_dir>/sends/<tool>-<id>-<ts>.log.
  none   -- process alive but not in tmux: cannot deliver.

Multi-line prompts: newlines are collapsed into spaces for the tmux
channel (TUIs treat Enter as submit; a literal newline would submit each
line separately).  The resume channel passes the prompt as ONE argv
element, verbatim -- no shell is ever involved (no shell=True), so
quotes/$(...)/backticks/; are inert.

Conservative permission defaults per tool (overridable with
--resume-*-args):
  claude: --permission-mode default
  codex:  (none) -- codex exec defaults to a read-only sandbox
  kimi:   (none) -- NOTE: kimi -p auto-approves tool calls.

Claude caveat: `claude -p --resume` may write the reply to a NEW session
file/id; the UI notes that the answer may appear as a new card.

Everything subprocess/proc-related is injectable for tests: runner,
popen, tmux_lister, ppid_of, which, clock.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import time

MODE_TMUX = ("tmux：与在终端里输入相同；tmux 会话的权限模式在启动时"
             "已决定，开关不影响")
MODE_CLAUDE = "claude -p --resume（--permission-mode default，保守默认）"
MODE_CODEX = "codex exec 默认：只读沙箱，不执行需批准的操作"
MODE_KIMI = "kimi -p 始终自动批准所有工具调用（官方行为，无法关闭）"
MODE_CLAUDE_FA = ("claude -p --resume（--dangerously-skip-permissions，"
                  "跳过所有权限确认）")
MODE_CODEX_FA = ("codex exec resume（--dangerously-bypass-approvals-and-"
                 "sandbox，跳过批准和沙箱）")

# Conservative defaults per tool (used when no custom --resume-*-args).
# Codex: no extra args -- `codex exec` defaults to a read-only sandbox.
CONSERVATIVE_ARGS = {"claude": ["--permission-mode", "default"],
                     "codex": [],
                     "kimi": []}
# Full-access flags per tool (used INSTEAD of the conservative defaults
# when the persisted toggle is on; custom --resume-*-args still apply and
# are appended).  Kimi: -p is always full access, so there is no flag.
BYPASS_ARGS = {"claude": ["--dangerously-skip-permissions"],
               "codex": ["--dangerously-bypass-approvals-and-sandbox"],
               "kimi": []}

MAX_PPID_WALK = 64


class ControlError(Exception):
    """Refusal/failure with a user-facing, secret-free message."""


def _default_runner(argv):
    return subprocess.run(argv, capture_output=True, text=True, timeout=15)


def _default_tmux_lister():
    res = subprocess.run(
        ["tmux", "list-panes", "-a", "-F", "#{pane_pid} #{pane_id}"],
        capture_output=True, text=True, timeout=10)
    panes = []
    for line in res.stdout.splitlines():
        parts = line.split()
        if len(parts) == 2:
            try:
                panes.append((int(parts[0]), parts[1]))
            except ValueError:
                continue
    return panes


_ppid_source = None


def _default_ppid_of(pid):
    """Parent pid: /proc on Linux, ps map on macOS (shared ProcessSource)."""
    global _ppid_source
    if _ppid_source is None:
        from .liveness import default_source
        _ppid_source = default_source()
    return _ppid_source.ppid_of(pid)


class Controller:
    def __init__(self, disabled=False, bins=None, resume_args=None,
                 state_dir=None, which=None, runner=None, popen=None,
                 tmux_lister=None, ppid_of=None, clock=None,
                 sleeper=None, enter_delay=0.5,
                 in_flight_ttl=15.0, full_access_getter=None,
                 full_access_enabled=True):
        self.disabled = disabled
        self.bins = dict(bins or {})
        # custom --resume-*-args overrides; tools not listed here fall
        # back to CONSERVATIVE_ARGS
        self.resume_args = {t: list(a) for t, a in (resume_args or {}).items()}
        self.full_access_enabled = full_access_enabled
        self._fa_getter = full_access_getter or (lambda tool: False)
        self.state_dir = state_dir or os.path.expanduser("~/.sessionboard")
        self._which = which or shutil.which
        self._runner = runner or _default_runner
        self._popen = popen or subprocess.Popen
        self._tmux_lister = tmux_lister or _default_tmux_lister
        self._ppid_of = ppid_of or _default_ppid_of
        self._clock = clock or time.monotonic
        self._sleep = sleeper or time.sleep
        self._enter_delay = float(enter_delay)
        self._ttl = float(in_flight_ttl)
        self._inflight = {}     # key -> ("tmux", deadline) | ("resume", proc)

    # ------------------------------------------------------------- helpers

    @staticmethod
    def _key(tool, session_id):
        return f"{tool}:{session_id}"

    def _log_send(self, tool, session_id, channel, prompt_len):
        short = session_id.replace("session_", "")[:8]
        # never log the prompt text (and never the auth token)
        print(f"send: tool={tool} id={short} channel={channel} "
              f"prompt_len={prompt_len}", flush=True)

    def _resolve_bin(self, tool):
        b = self.bins.get(tool) or tool
        if os.sep in b:
            return b if os.path.isfile(b) else None
        # shared lookup: $PATH, then ~/.kimi-code/bin, ~/.local/bin,
        # /opt/homebrew/bin, ... (minimal-PATH ssh / macOS launches)
        from .launcher import resolve_bin
        return resolve_bin(tool, b, which=self._which)

    def pid_in_pane(self, pid, pane_pid):
        """True if pid is pane_pid or one of its descendants."""
        cur = pid
        for _ in range(MAX_PPID_WALK):
            if cur == pane_pid:
                return True
            parent = self._ppid_of(cur)
            if not parent or parent == cur:
                return False
            cur = parent
        return False

    def _pane_for_pid(self, pid):
        """tmux pane id owning this process, found by walking parent pids
        and matching against pane pids.  None if not inside tmux."""
        try:
            panes = dict(self._tmux_lister())
        except Exception:
            return None
        if not panes:
            return None
        cur = pid
        for _ in range(MAX_PPID_WALK):
            if cur in panes:
                return panes[cur]
            parent = self._ppid_of(cur)
            if not parent or parent == cur:
                return None
            cur = parent
        return None

    def _in_flight(self, key, state=None, last_event_kind=None,
                   updated_at=None):
        entry = self._inflight.get(key)
        if entry is None:
            return False
        kind = entry[0]
        payload = entry[1]
        if kind == "tmux":
            sent_ts = entry[2] if len(entry) >= 3 else None
            # If the session log has already advanced past the send time
            # and settled on an explicit assistant_turn_end, unlock right
            # away instead of waiting out the full 15s tmux TTL.
            if sent_ts is not None and updated_at is not None and \
                    updated_at > sent_ts and state == "waiting" and \
                    last_event_kind == "assistant_turn_end":
                self._inflight.pop(key, None)
                return False
            if self._clock() < payload:
                return True
        else:  # resume subprocess
            if payload.poll() is None:
                return True
        self._inflight.pop(key, None)
        return False

    def full_access_setting(self, tool):
        """The persisted toggle (False when --no-full-access)."""
        return bool(self.full_access_enabled and self._fa_getter(tool))

    def _effective_args(self, tool):
        """Resume args, honouring the full-access toggle: when on, the
        bypass flag replaces the conservative defaults; custom
        --resume-*-args always apply (appended)."""
        custom = self.resume_args.get(tool)
        if self.full_access_setting(tool):
            return BYPASS_ARGS.get(tool, []) + list(custom or [])
        if custom is not None:
            return list(custom)
        return list(CONSERVATIVE_ARGS.get(tool, []))

    def _resume_mode(self, tool):
        if tool == "claude":
            return MODE_CLAUDE_FA if self.full_access_setting(tool) \
                else MODE_CLAUDE
        if tool == "codex":
            return MODE_CODEX_FA if self.full_access_setting(tool) \
                else MODE_CODEX
        return MODE_KIMI

    # --------------------------------------------------------------- status

    def status(self, tool, session_id, state, last_event_kind, alive,
               pid=None, cwd=None, capture_approval=False, updated_at=None):
        """Control view for one session (see API docs for the shape)."""
        base = {"enabled": not self.disabled, "channel": "none",
                "can_send": False, "reason": None, "mode": None,
                "pane": None,
                "can_interrupt": False, "can_stop": False,
                "can_approve": False, "approval_text": None,
                "full_access": False,
                "full_access_setting": self.full_access_setting(tool)}
        if self.disabled:
            base.update(channel="disabled", reason="只读模式 (--no-send)")
            return base
        # 1) decide the channel (so the UI can show the mode even while
        #    sending is temporarily blocked)
        channel_reason = None
        if alive is None:
            channel_reason = "无法检测进程（--no-ps），请在终端里回复"
        elif alive:
            pane = self._pane_for_pid(pid) if pid else None
            if pane:
                base.update(channel="tmux", mode=MODE_TMUX, pane=pane)
            else:
                channel_reason = "请在终端里回复，或改用 tmux 启动"
        else:
            # process exited -> headless resume
            base["channel"] = "resume"
            base["mode"] = self._resume_mode(tool)
            # kimi -p is inherently full access; the toggle changes nothing
            base["full_access"] = True if tool == "kimi" else \
                base["full_access_setting"]
            if self._resolve_bin(tool) is None:
                channel_reason = f"找不到 {tool} 命令"

        # 2) lifecycle capabilities (interrupt / stop / web approval)
        key = self._key(tool, session_id)
        in_flight = self._in_flight(
            key, state=state, last_event_kind=last_event_kind,
            updated_at=updated_at)
        entry = self._inflight.get(key)
        resume_running = bool(entry and entry[0] == "resume")
        if base["channel"] == "tmux" and base["pane"]:
            base["can_interrupt"] = True
            base["can_stop"] = True
            if last_event_kind == "permission_request":
                base["can_approve"] = True
                if capture_approval:
                    base["approval_text"] = self.capture_pane(
                        base["pane"], max_lines=22, max_chars=1400)
        elif resume_running:
            base["can_interrupt"] = True
            base["can_stop"] = True

        # 3) gating for prompt send, most specific first
        if in_flight:
            base["reason"] = "上一条还在处理中"
        elif last_event_kind == "permission_request":
            base["reason"] = (
                "agent 在等你批准操作，可直接在下方审批或在终端里处理"
                if base["can_approve"]
                else "agent 在等你批准操作，请在终端里处理")
        elif state == "running":
            base["reason"] = "agent 正在运行，等它停下再发"
        elif channel_reason:
            base["reason"] = channel_reason
        else:
            base["can_send"] = base["channel"] in ("tmux", "resume")
        return base

    # ------------------------------------------------- pane / lifecycle

    def capture_pane(self, pane, max_lines=30, max_chars=2400):
        """Return cleaned tail text from a tmux pane, or None on error."""
        if not pane:
            return None
        try:
            r = self._runner(["tmux", "capture-pane", "-p", "-t", pane])
        except Exception:
            return None
        if getattr(r, "returncode", 1) != 0:
            return None
        raw = getattr(r, "stdout", "") or ""
        lines = [ln.rstrip() for ln in raw.splitlines()]
        while lines and not lines[-1].strip():
            lines.pop()
        while lines and not lines[0].strip():
            lines.pop(0)
        tail = lines[-max_lines:] if max_lines else lines
        text = "\n".join(tail)
        if max_chars and len(text) > max_chars:
            text = text[-max_chars:]
        return text

    def interrupt(self, tool, session_id, cv, key="ctrl_c"):
        """Send Ctrl-C / Escape to a live tmux pane, or terminate an
        in-flight headless resume subprocess."""
        if self.disabled:
            raise ControlError("只读模式 (--no-send)")
        k = self._key(tool, session_id)
        entry = self._inflight.get(k)
        if entry and entry[0] == "resume" and entry[1].poll() is None:
            try:
                entry[1].terminate()
            except OSError as e:
                raise ControlError(f"中断失败：{e.strerror or e}")
            self._inflight.pop(k, None)
            print(f"interrupt: tool={tool} id={session_id[:8]} "
                  f"channel=resume", flush=True)
            return {"channel": "resume", "action": "interrupt"}
        if cv.get("channel") == "tmux" and cv.get("pane"):
            tmux_key = "Escape" if key == "esc" else "C-c"
            r = self._runner(["tmux", "send-keys", "-t", cv["pane"],
                              tmux_key])
            if getattr(r, "returncode", 1) != 0:
                raise ControlError("tmux 发送中断信号失败")
            self._inflight.pop(k, None)
            print(f"interrupt: tool={tool} id={session_id[:8]} "
                  f"channel=tmux key={tmux_key}", flush=True)
            return {"channel": "tmux", "pane": cv["pane"], "key": tmux_key}
        raise ControlError("当前会话不支持远程中断（非 tmux 存活会话）")

    def stop(self, tool, session_id, cv):
        """Close the tmux pane or terminate the in-flight resume process."""
        if self.disabled:
            raise ControlError("只读模式 (--no-send)")
        k = self._key(tool, session_id)
        entry = self._inflight.get(k)
        if entry and entry[0] == "resume" and entry[1].poll() is None:
            try:
                entry[1].terminate()
            except OSError as e:
                raise ControlError(f"停止失败：{e.strerror or e}")
            self._inflight.pop(k, None)
            print(f"stop: tool={tool} id={session_id[:8]} channel=resume",
                  flush=True)
            return {"channel": "resume", "action": "stop"}
        if cv.get("channel") == "tmux" and cv.get("pane"):
            r = self._runner(["tmux", "kill-pane", "-t", cv["pane"]])
            if getattr(r, "returncode", 1) != 0:
                raise ControlError("关闭 tmux 窗格失败")
            self._inflight.pop(k, None)
            print(f"stop: tool={tool} id={session_id[:8]} "
                  f"channel=tmux pane={cv['pane']}", flush=True)
            return {"channel": "tmux", "pane": cv["pane"], "action": "stop"}
        raise ControlError("当前会话不在 tmux 中运行，无法远程停止")

    def approve(self, tool, session_id, choice, cv):
        """Answer a pending approval / permission prompt in a tmux pane.
        choice:
          accept -> Enter (select highlighted default / allow once)
          reject -> Escape (cancel / deny)
          y      -> literal 'y' + Enter
          n      -> literal 'n' + Enter
        """
        if self.disabled:
            raise ControlError("只读模式 (--no-send)")
        if choice not in ("accept", "reject", "y", "n"):
            raise ControlError("未知审批选项（支持 accept / reject / y / n）")
        if cv.get("channel") != "tmux" or not cv.get("pane"):
            raise ControlError("仅 tmux 会话支持网页审批")
        pane = cv["pane"]
        if choice in ("y", "n"):
            r1 = self._runner(["tmux", "send-keys", "-t", pane, "-l", "--",
                               choice])
            r2 = None
            if getattr(r1, "returncode", 1) == 0:
                if self._enter_delay > 0:
                    self._sleep(min(self._enter_delay, 0.2))
                r2 = self._runner(["tmux", "send-keys", "-t", pane, "Enter"])
            if getattr(r1, "returncode", 1) != 0 or \
                    getattr(r2, "returncode", 1) != 0:
                raise ControlError("tmux 发送审批失败")
        else:
            tmux_key = "Enter" if choice == "accept" else "Escape"
            r = self._runner(["tmux", "send-keys", "-t", pane, tmux_key])
            if getattr(r, "returncode", 1) != 0:
                raise ControlError("tmux 发送审批失败")
        # Brief guard (3s) so rapid double-clicks don't send twice.
        self._inflight[self._key(tool, session_id)] = (
            "tmux", self._clock() + min(self._ttl, 3.0))
        print(f"approve: tool={tool} id={session_id[:8]} choice={choice}",
              flush=True)
        return {"channel": "tmux", "pane": pane, "choice": choice}

    # ----------------------------------------------------------------- send

    def send(self, tool, session_id, prompt, cv, cwd):
        """Deliver prompt via the channel in cv (from status()).
        Returns a result dict; raises ControlError on failure."""
        key = self._key(tool, session_id)
        if self._in_flight(key):
            raise ControlError("上一条还在处理中")
        if cv.get("can_send") is False:      # status() said no
            raise ControlError(cv.get("reason") or "当前不能发送")
        channel = cv.get("channel")
        if channel == "tmux":
            return self._send_tmux(tool, session_id, prompt, cv)
        if channel == "resume":
            return self._send_resume(tool, session_id, prompt, cwd)
        raise ControlError(cv.get("reason") or "当前不能发送")

    def _send_tmux(self, tool, session_id, prompt, cv):
        pane = cv.get("pane")
        if not pane:
            raise ControlError("找不到对应的 tmux 窗格")
        # collapse newlines: in a TUI, Enter submits
        text = " ".join(prompt.split())
        if not text:
            raise ControlError("空消息")
        r1 = self._runner(["tmux", "send-keys", "-t", pane, "-l", "--", text])
        r2 = None
        if getattr(r1, "returncode", 0) == 0:
            # Verified live with kimi 2.10.0: an Enter sent in the same
            # burst as the text is swallowed by the TUI's paste handling and
            # the prompt just sits in the input box; a short pause before
            # the separate Enter makes it submit.
            if self._enter_delay > 0:
                self._sleep(self._enter_delay)
            r2 = self._runner(["tmux", "send-keys", "-t", pane, "Enter"])
        if getattr(r1, "returncode", 1) != 0 or \
                getattr(r2, "returncode", 1) != 0:
            raise ControlError("tmux 发送失败")
        self._inflight[self._key(tool, session_id)] = (
            "tmux", self._clock() + self._ttl, int(time.time() * 1000))
        self._log_send(tool, session_id, "tmux", len(prompt))
        return {"channel": "tmux", "pane": pane}

    def _resume_argv(self, tool, session_id, prompt):
        binary = self._resolve_bin(tool)
        if binary is None:
            raise ControlError(f"找不到 {tool} 命令")
        args = self._effective_args(tool)
        if tool == "claude":
            # "--" ends option parsing so a prompt starting with "-" stays a prompt
            return [binary, "-p", "--resume", session_id, *args, "--", prompt]
        if tool == "codex":
            return [binary, "exec", *args, "resume", session_id, "--", prompt]
        # --prompt=<text> keeps a leading "-" in the prompt from being parsed
        # as a flag (verified live with kimi 2.10.0)
        return [binary, "-S", session_id, "--prompt=" + prompt, *args]

    def _send_resume(self, tool, session_id, prompt, cwd):
        argv = self._resume_argv(tool, session_id, prompt)
        if not cwd or not os.path.isdir(cwd):
            raise ControlError(f"工作目录不存在：{cwd or '?'}")
        sends_dir = os.path.join(self.state_dir, "sends")
        os.makedirs(sends_dir, mode=0o700, exist_ok=True)
        short = session_id.replace("session_", "")[:8]
        log_path = os.path.join(
            sends_dir, f"{tool}-{short}-{int(time.time())}.log")
        logf = open(log_path, "ab")
        try:
            proc = self._popen(argv, stdin=subprocess.DEVNULL, stdout=logf,
                               stderr=subprocess.STDOUT, cwd=cwd,
                               start_new_session=True)
        except OSError as e:
            raise ControlError(f"启动失败：{e.strerror or e.errno}")
        finally:
            logf.close()    # child holds its own dup of the fd
        self._inflight[self._key(tool, session_id)] = ("resume", proc)
        self._log_send(tool, session_id, "resume", len(prompt))
        out = {"channel": "resume", "log": log_path}
        if tool == "claude":
            out["note"] = "claude --resume 可能以新会话卡片出现"
        return out
