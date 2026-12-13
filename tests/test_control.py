import os
import subprocess

import pytest

from sessionboard.control import (Controller, ControlError, MODE_KIMI,
                                  MODE_TMUX)

EVIL = 'fix "quotes" $(rm -rf /) ; `whoami` && echo hi\nsecond line'


class R:
    def __init__(self, returncode=0, stdout=""):
        self.returncode = returncode
        self.stdout = stdout


class FakeProc:
    def __init__(self, argv=None, **kw):
        self.argv = argv
        self.kw = kw
        self._alive = True

    def poll(self):
        return None if self._alive else 0


@pytest.fixture()
def mk(tmp_path):
    """Controller factory with fakes recording every call."""
    state = {}

    def factory(**kw):
        runs = []
        popens = []
        kw.setdefault("bins", {"claude": "claude", "codex": "codex",
                               "kimi": "kimi"})
        kw.setdefault("resume_args",
                      {"claude": ["--permission-mode", "default"],
                       "codex": ["--sandbox", "workspace-write"],
                       "kimi": []})
        kw.setdefault("state_dir", str(tmp_path))
        kw.setdefault("which", lambda name: f"/usr/bin/{name}")
        kw.setdefault("runner",
                      lambda argv: runs.append(argv) or R(0))
        kw.setdefault("popen",
                      lambda argv, **k: popens.append((argv, k))
                      or FakeProc(argv, **k))
        kw.setdefault("tmux_lister", lambda: [])
        kw.setdefault("ppid_of", lambda pid: None)
        kw.setdefault("clock", lambda: state.get("t", 1000.0))
        c = Controller(**kw)
        c._test_runs = runs
        c._test_popens = popens
        return c
    return factory, state


# ------------------------------------------------------------ gating rules

def test_gating_running_refused(mk):
    c, _ = mk
    ctl = c()
    st = ctl.status("kimi", "s1", state="running",
                    last_event_kind="tool_call", alive=True, pid=10)
    assert st["can_send"] is False
    assert "正在运行" in st["reason"]


def test_gating_permission_request_refused(mk):
    c, _ = mk
    ctl = c()
    st = ctl.status("codex", "s1", state="waiting",
                    last_event_kind="permission_request", alive=True, pid=10)
    assert st["can_send"] is False
    assert "批准" in st["reason"]


def test_gating_allowed_states(mk):
    c, _ = mk
    ctl = c()
    for state in ("waiting", "idle", "done_unread", "history"):
        st = ctl.status("kimi", "s1", state=state,
                        last_event_kind="assistant_turn_end", alive=False)
        assert st["can_send"] is True, state
        assert st["channel"] == "resume"


def test_disabled_channel(mk):
    c, _ = mk
    ctl = c(disabled=True)
    st = ctl.status("kimi", "s1", state="waiting",
                    last_event_kind="assistant_turn_end", alive=False)
    assert st["channel"] == "disabled"
    assert st["can_send"] is False
    assert "只读模式" in st["reason"]


def test_liveness_unknown_no_send(mk):
    c, _ = mk
    ctl = c()
    st = ctl.status("kimi", "s1", state="waiting",
                    last_event_kind="assistant_turn_end", alive=None)
    assert st["can_send"] is False
    assert "--no-ps" in st["reason"]


# ------------------------------------------------------ channel selection

def test_channel_tmux_when_alive_in_pane(mk):
    c, _ = mk
    # agent pid 100 -> parent 50 -> pane shell pid 10
    ctl = c(tmux_lister=lambda: [(10, "%3")],
            ppid_of=lambda pid: {100: 50, 50: 10, 10: 1}.get(pid))
    st = ctl.status("kimi", "s1", state="waiting",
                    last_event_kind="assistant_turn_end", alive=True, pid=100)
    assert st["channel"] == "tmux"
    assert st["can_send"] is True
    assert st["pane"] == "%3"
    assert st["mode"] == MODE_TMUX


def test_channel_none_when_alive_outside_tmux(mk):
    c, _ = mk
    ctl = c(tmux_lister=lambda: [(10, "%3")],
            ppid_of=lambda pid: {100: 50, 50: 1}.get(pid))
    st = ctl.status("kimi", "s1", state="waiting",
                    last_event_kind="assistant_turn_end", alive=True, pid=100)
    assert st["channel"] == "none"
    assert st["can_send"] is False
    assert "tmux" in st["reason"]


def test_channel_resume_when_dead(mk):
    c, _ = mk
    ctl = c()
    st = ctl.status("claude", "s1", state="done_unread",
                    last_event_kind="assistant_turn_end", alive=False)
    assert st["channel"] == "resume"
    assert st["can_send"] is True
    assert "claude" in st["mode"]


def test_binary_missing(mk):
    c, _ = mk
    ctl = c(bins={"kimi": "/nonexistent/kimi-xyz"})
    st = ctl.status("kimi", "s1", state="waiting",
                    last_event_kind="assistant_turn_end", alive=False)
    assert st["channel"] == "resume"
    assert st["can_send"] is False
    assert "找不到 kimi 命令" in st["reason"]
    with pytest.raises(ControlError):
        ctl._resume_argv("kimi", "s1", "hi")


# ------------------------------------------------------------- tmux send

def test_tmux_send_argv_and_newline_collapse(mk):
    c, _ = mk
    ctl = c(tmux_lister=lambda: [(10, "%3")],
            ppid_of=lambda pid: {100: 10}.get(pid))
    st = ctl.status("kimi", "s1", state="waiting",
                    last_event_kind="assistant_turn_end", alive=True, pid=100)
    res = ctl.send("kimi", "s1", EVIL, st, "/tmp")
    assert res["channel"] == "tmux"
    runs = ctl._test_runs
    assert runs[0][:6] == ["tmux", "send-keys", "-t", "%3", "-l", "--"]
    text = runs[0][6]
    assert "\n" not in text                      # newlines collapsed
    assert '$(rm -rf /)' in text                 # inert, passed literally
    assert "`whoami`" in text
    assert runs[1] == ["tmux", "send-keys", "-t", "%3", "Enter"]
    # one in-flight: a second send is refused
    with pytest.raises(ControlError):
        ctl.send("kimi", "s1", "again", st, "/tmp")


def test_tmux_inflight_expires(mk):
    c, state = mk
    ctl = c(tmux_lister=lambda: [(10, "%3")],
            ppid_of=lambda pid: {100: 10}.get(pid),
            in_flight_ttl=60.0)
    st = ctl.status("kimi", "s1", state="waiting",
                    last_event_kind="assistant_turn_end", alive=True, pid=100)
    ctl.send("kimi", "s1", "hi", st, "/tmp")
    assert ctl.status("kimi", "s1", state="waiting",
                      last_event_kind="assistant_turn_end",
                      alive=True, pid=100)["can_send"] is False
    state["t"] = 1061.0     # past the ttl
    st2 = ctl.status("kimi", "s1", state="waiting",
                     last_event_kind="assistant_turn_end",
                     alive=True, pid=100)
    assert st2["can_send"] is True


def test_tmux_failure_raises(mk):
    c, _ = mk
    ctl = c(runner=lambda argv: R(1),
            tmux_lister=lambda: [(10, "%3")],
            ppid_of=lambda pid: {100: 10}.get(pid))
    st = ctl.status("kimi", "s1", state="waiting",
                    last_event_kind="assistant_turn_end", alive=True, pid=100)
    with pytest.raises(ControlError):
        ctl.send("kimi", "s1", "hi", st, "/tmp")


# ----------------------------------------------------------- resume send

def test_resume_argv_all_tools(mk, tmp_path):
    c, _ = mk
    ctl = c()
    cwd = str(tmp_path)
    st = {"channel": "resume", "pane": None}
    ctl.send("claude", "cid-1", EVIL, st, cwd)
    ctl.send("codex", "xid-2", EVIL, st, cwd)
    ctl.send("kimi", "session_k-3", EVIL, st, cwd)
    claude_argv = ctl._test_popens[0][0]
    codex_argv = ctl._test_popens[1][0]
    kimi_argv = ctl._test_popens[2][0]
    assert claude_argv[:4] == ["/usr/bin/claude", "-p", "--resume", "cid-1"]
    assert claude_argv[4:6] == ["--permission-mode", "default"]
    assert claude_argv[-1] == EVIL             # verbatim single argv element
    assert codex_argv[:2] == ["/usr/bin/codex", "exec"]
    assert codex_argv[2:4] == ["--sandbox", "workspace-write"]
    assert codex_argv[4:] == ["resume", "xid-2", "--", EVIL]
    assert claude_argv[-2:] == ["--", EVIL]
    assert kimi_argv == ["/usr/bin/kimi", "-S", "session_k-3", "--prompt=" + EVIL]
    # no shell, detached, cwd, stdin devnull
    for argv, kw in ctl._test_popens:
        assert isinstance(argv, list)
        assert kw["start_new_session"] is True
        assert kw["stdin"] == subprocess.DEVNULL
        assert kw["cwd"] == cwd
    assert ctl._test_popens[2][1]["start_new_session"] is True
    # mode string mentions auto-approval for kimi
    st_k = ctl.status("kimi", "other", state="done_unread",
                      last_event_kind="assistant_turn_end", alive=False)
    assert st_k["mode"] == MODE_KIMI


def test_resume_claude_note(mk, tmp_path):
    c, _ = mk
    ctl = c()
    res = ctl.send("claude", "cid-1", "hi",
                   {"channel": "resume"}, str(tmp_path))
    assert res["channel"] == "resume"
    assert "新会话" in res.get("note", "")


def test_resume_custom_args(mk, tmp_path):
    c, _ = mk
    ctl = c(resume_args={"claude": ["--dangerously-skip-permissions"],
                         "codex": [], "kimi": ["--verbose"]})
    ctl.send("claude", "c1", "hi", {"channel": "resume"}, str(tmp_path))
    ctl.send("kimi", "k1", "hi", {"channel": "resume"}, str(tmp_path))
    assert "--dangerously-skip-permissions" in ctl._test_popens[0][0]
    assert ctl._test_popens[1][0][-1] == "--verbose"


def test_resume_missing_cwd_refused(mk):
    c, _ = mk
    ctl = c()
    with pytest.raises(ControlError):
        ctl.send("kimi", "s1", "hi", {"channel": "resume"},
                 "/nonexistent/dir-xyz")


def test_resume_inflight_while_process_alive(mk, tmp_path):
    c, _ = mk
    ctl = c()
    ctl.send("kimi", "s1", "hi", {"channel": "resume"}, str(tmp_path))
    st = ctl.status("kimi", "s1", state="waiting",
                    last_event_kind="assistant_turn_end", alive=False)
    assert st["can_send"] is False
    assert "上一条" in st["reason"]
    # process exits -> allowed again
    ctl._test_popens[0][0]  # argv
    proc = ctl._inflight["kimi:s1"][1]
    proc._alive = False
    st = ctl.status("kimi", "s1", state="done_unread",
                    last_event_kind="assistant_turn_end", alive=False)
    assert st["can_send"] is True


def test_send_log_file_created(mk, tmp_path):
    c, _ = mk
    ctl = c()
    res = ctl.send("kimi", "session_abc123", "hi", {"channel": "resume"},
                   str(tmp_path))
    assert os.path.isfile(res["log"])
    assert "kimi-abc123-" in os.path.basename(res["log"])


# ------------------------------------------------------------ full access

def fa_mk(mk, tools=(), custom=None, fa_enabled=True):
    c, _ = mk
    return c(resume_args=custom or {},
             full_access_getter=lambda t: t in tools,
             full_access_enabled=fa_enabled)


def test_full_access_claude_bypass_replaces_default(mk, tmp_path):
    ctl = fa_mk(mk, tools=("claude",))
    argv = ctl._resume_argv("claude", "c1", "hi")
    assert "--dangerously-skip-permissions" in argv
    assert "--permission-mode" not in argv          # replaces the default


def test_conservative_defaults_without_toggle(mk, tmp_path):
    ctl = fa_mk(mk, tools=())
    claude = ctl._resume_argv("claude", "c1", "hi")
    assert claude[4:6] == ["--permission-mode", "default"]
    codex = ctl._resume_argv("codex", "x1", "hi")
    assert codex == ["/usr/bin/codex", "exec", "resume", "x1", "--", "hi"]


def test_full_access_codex_bypass_before_resume(mk, tmp_path):
    ctl = fa_mk(mk, tools=("codex",))
    argv = ctl._resume_argv("codex", "x1", "hi")
    assert argv[:3] == ["/usr/bin/codex", "exec",
                        "--dangerously-bypass-approvals-and-sandbox"]
    assert argv[3:] == ["resume", "x1", "--", "hi"]


def test_full_access_keeps_custom_args(mk, tmp_path):
    ctl = fa_mk(mk, tools=("claude",), custom={"claude": ["--verbose"]})
    argv = ctl._resume_argv("claude", "c1", "hi")
    assert "--dangerously-skip-permissions" in argv
    assert argv[-3:] == ["--verbose", "--", "hi"]


def test_kimi_argv_unchanged_by_toggle(mk, tmp_path):
    off = fa_mk(mk, tools=())._resume_argv("kimi", "k1", "hi")
    on = fa_mk(mk, tools=("kimi",))._resume_argv("kimi", "k1", "hi")
    assert off == on == ["/usr/bin/kimi", "-S", "k1", "--prompt=hi"]


def test_tmux_channel_unaffected_by_toggle(mk, tmp_path):
    c, _ = mk
    ctl = c(full_access_getter=lambda t: True,
            tmux_lister=lambda: [(10, "%3")],
            ppid_of=lambda pid: {100: 10}.get(pid))
    st = ctl.status("claude", "c1", state="waiting",
                    last_event_kind="assistant_turn_end", alive=True, pid=100)
    assert st["channel"] == "tmux"
    assert st["mode"] == MODE_TMUX
    assert "开关不影响" in st["mode"]
    assert st["full_access"] is False          # unknown, fixed at launch
    assert st["full_access_setting"] is True


def test_control_full_access_fields(mk):
    # kimi resume: inherently full access
    ctl = fa_mk(mk, tools=())
    st = ctl.status("kimi", "k1", state="done_unread",
                    last_event_kind="assistant_turn_end", alive=False)
    assert st["full_access"] is True
    assert st["full_access_setting"] is False
    assert "始终自动批准" in st["mode"] and "无法关闭" in st["mode"]
    # claude with toggle on: effective + mode string
    ctl2 = fa_mk(mk, tools=("claude",))
    st2 = ctl2.status("claude", "c1", state="done_unread",
                      last_event_kind="assistant_turn_end", alive=False)
    assert st2["full_access"] is True
    assert st2["full_access_setting"] is True
    assert "--dangerously-skip-permissions" in st2["mode"]
    # claude with toggle off
    st3 = ctl.status("claude", "c1", state="done_unread",
                     last_event_kind="assistant_turn_end", alive=False)
    assert st3["full_access"] is False
    assert "--permission-mode default" in st3["mode"]


def test_no_full_access_flag_disables_setting(mk):
    ctl = fa_mk(mk, tools=("claude",), fa_enabled=False)
    assert ctl.full_access_setting("claude") is False
    argv = ctl._resume_argv("claude", "c1", "hi")
    assert "--dangerously-skip-permissions" not in argv
    assert "--permission-mode" in argv


def test_prompt_starting_with_dash_is_not_a_flag(tmp_path):
    from sessionboard.control import Controller
    ctl = Controller(which=lambda b: "/usr/bin/" + b, state_dir=str(tmp_path))
    c = ctl._resume_argv("claude", "c1", "--help")
    x = ctl._resume_argv("codex", "x1", "-rf")
    k = ctl._resume_argv("kimi", "k1", "-x")
    assert c[-2:] == ["--", "--help"]
    assert x[-2:] == ["--", "-rf"]
    assert k[-1] == "--prompt=-x"


def test_tmux_pauses_before_enter():
    from sessionboard.control import Controller
    calls = []
    class R:
        returncode = 0
    ctl = Controller(runner=lambda argv: calls.append(("run", argv)) or R(),
                     sleeper=lambda d: calls.append(("sleep", d)),
                     enter_delay=0.5)
    ctl.send("kimi", "s1", "hi", {"channel": "tmux", "pane": "%3"}, None)
    assert [c[0] for c in calls] == ["run", "sleep", "run"]
    assert calls[1][1] == 0.5
    assert calls[2][1] == ["tmux", "send-keys", "-t", "%3", "Enter"]


def test_blocked_status_still_reports_channel_and_mode():
    from sessionboard.control import Controller
    ctl = Controller(tmux_lister=lambda: [(100, "%7")],
                     ppid_of=lambda pid: {200: 100}.get(pid))
    st = ctl.status("kimi", "s1", "running", "tool_call", True, pid=200)
    assert st["channel"] == "tmux" and st["pane"] == "%7" and st["mode"]
    assert st["can_send"] is False
    assert st["reason"] == "agent 正在运行，等它停下再发"
    st = ctl.status("kimi", "s1", "waiting", "permission_request", True,
                    pid=200)
    assert st["can_send"] is False and "批准" in st["reason"]
    # and send() refuses a blocked status even if called directly
    import pytest
    from sessionboard.control import ControlError
    with pytest.raises(ControlError):
        ctl.send("kimi", "s1", "hi", st, None)
