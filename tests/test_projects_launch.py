import json
import os
import shlex

import pytest

from sessionboard.launcher import (Launcher, LaunchError, agent_argv,
                                   resolve_bin, tmux_argv)
from sessionboard.projects import (ProjectMapper, ProjectStore,
                                   build_projects, validate_path)

BT = chr(96)


class R:
    def __init__(self, returncode=0, stdout="", stderr=""):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


# ------------------------------------------------------------ validate_path

def test_validate_rejects_bad_input(tmp_path):
    f = tmp_path / "file.txt"
    f.write_text("x")
    cases = [(None, "请填写"), ("", "请填写"), ("   ", "请填写"),
             ("relative/dir", "绝对路径"), ("/tmp/a\x00b", "非法字符"),
             ("/tmp/a\nb", "非法字符"), (str(tmp_path) + "/../etc", ".."),
             ("/", "根目录"), (str(f), "不是目录"),
             ("/x" * 600, "太长")]
    for path, msg in cases:
        real, err = validate_path(path)
        assert real is None and msg in err, (path, err)


def test_validate_missing_needs_create(tmp_path):
    target = tmp_path / "a" / "b"
    real, err = validate_path(str(target))
    assert real is None and "不存在" in err
    assert not target.exists()
    real, err = validate_path(str(target), create=True)
    assert err is None and real == os.path.realpath(str(target))
    assert target.is_dir()


def test_validate_expands_home_and_realpath(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / "proj").mkdir()
    os.symlink(tmp_path / "proj", tmp_path / "link")
    real, err = validate_path("~/link")
    assert err is None and real == os.path.realpath(str(tmp_path / "proj"))


def test_validate_mkdir_failure_is_reported(tmp_path):
    def boom(path, mode=0o777, exist_ok=False):
        raise PermissionError(13, "Permission denied")
    real, err = validate_path(str(tmp_path / "nope"), create=True,
                              mkdirs=boom)
    assert real is None and "创建目录失败" in err


# ------------------------------------------------------------- ProjectStore

def test_project_store_persists(tmp_path):
    path = tmp_path / "projects.json"
    st = ProjectStore(str(path))
    e = st.add("/srv/app", "  My   App ", now_ms=5)
    assert e == {"name": "My App", "path": "/srv/app", "host": "local",
                 "created_at": 5}
    st.add("/srv/other")
    st2 = ProjectStore(str(path))
    assert [p["name"] for p in st2.list()] == ["My App", "other"]
    st2.add("/srv/app", "Renamed")
    assert ProjectStore(str(path)).get("/srv/app")["name"] == "Renamed"
    assert st2.remove("/srv/other") is True
    assert st2.remove("/srv/other") is False
    assert [p["path"] for p in ProjectStore(str(path)).list()] == ["/srv/app"]


def test_project_store_tolerates_corrupt_file(tmp_path):
    path = tmp_path / "projects.json"
    path.write_text("{not json")
    assert ProjectStore(str(path)).list() == []
    path.write_text(json.dumps({"projects": [{"path": "relative"}, 3,
                                             {"path": "/ok"}]}))
    assert [p["path"] for p in ProjectStore(str(path)).list()] == ["/ok"]


# ------------------------------------------------------------ ProjectMapper

def test_mapper_saved_project_wins_longest_prefix(tmp_path):
    st = ProjectStore(str(tmp_path / "p.json"))
    base = os.path.realpath(str(tmp_path))
    (tmp_path / "repo" / "sub" / "deep").mkdir(parents=True)
    st.add(base + "/repo")
    st.add(base + "/repo/sub")
    m = ProjectMapper(st, home="/nonexistent-home")
    assert m.root_for(base + "/repo/sub/deep") == base + "/repo/sub"
    assert m.root_for(base + "/repo") == base + "/repo"
    assert m.root_for(base + "/repository") != base + "/repo"


def test_mapper_git_toplevel_and_fallback(tmp_path):
    base = os.path.realpath(str(tmp_path))
    (tmp_path / "g" / ".git").mkdir(parents=True)
    (tmp_path / "g" / "src" / "pkg").mkdir(parents=True)
    (tmp_path / "plain" / "x").mkdir(parents=True)
    m = ProjectMapper(None, home="/nonexistent-home")
    assert m.root_for(base + "/g/src/pkg") == base + "/g"
    assert m.root_for(base + "/plain/x") == base + "/plain/x"
    # missing dirs (logs from elsewhere) map to the normalised cwd
    assert m.root_for("/home/demo/proj/") == "/home/demo/proj"
    assert m.root_for("") is None and m.root_for(None) is None
    assert m.root_for("relative") is None


def test_mapper_never_uses_home_as_git_root(tmp_path):
    home = tmp_path / "home"
    (home / ".git").mkdir(parents=True)
    (home / "work").mkdir()
    m = ProjectMapper(None, home=str(home))
    w = os.path.realpath(str(home / "work"))
    assert m.root_for(w) == w


def test_build_projects_counts_and_saved(tmp_path):
    st = ProjectStore(str(tmp_path / "p.json"))
    st.add("/srv/empty", "Empty", now_ms=1)
    sessions = [
        {"project_path": "/srv/a", "state": "running", "updated_at": 10},
        {"project_path": "/srv/a", "state": "history", "updated_at": 5},
        {"project_path": "/srv/a", "state": "history", "pinned": True,
         "updated_at": 7},
        {"project_path": None, "state": "waiting", "updated_at": 99},
    ]
    out = build_projects(sessions, st, exists=lambda p: p == "/srv/a")
    by = {p["path"]: p for p in out}
    assert set(by) == {"/srv/a", "/srv/empty"}
    assert by["/srv/a"]["session_count"] == 3
    assert by["/srv/a"]["active_count"] == 2
    assert by["/srv/a"]["saved"] is False and by["/srv/a"]["name"] == "a"
    assert by["/srv/empty"]["saved"] is True
    assert by["/srv/empty"]["exists"] is False
    assert out[0]["path"] == "/srv/a"      # most recent first


# ----------------------------------------------------------------- commands

def test_agent_argv_per_tool():
    assert agent_argv("claude", "/b/claude", False, "") == ["/b/claude"]
    assert agent_argv("claude", "/b/claude", True, "-fix it") == [
        "/b/claude", "--dangerously-skip-permissions", "--", "-fix it"]
    assert agent_argv("codex", "/b/codex", True, "go") == [
        "/b/codex", "--dangerously-bypass-approvals-and-sandbox", "--", "go"]
    assert agent_argv("codex", "/b/codex", False, "go") == [
        "/b/codex", "--", "go"]
    # kimi: no interactive prompt argument; full access = --auto
    assert agent_argv("kimi", "/b/kimi", True, "hi") == ["/b/kimi", "--auto"]
    assert agent_argv("kimi", "/b/kimi", False, "hi") == ["/b/kimi"]


def test_tmux_argv_is_injection_safe():
    evil = "x'; rm -rf / #$(whoami)" + BT + "id" + BT + "\nnext"
    cmd = agent_argv("claude", "/b/claude", False, evil)
    argv = tmux_argv("/usr/bin/tmux", "sb-claude-abc", "/p a/b'c", cmd)
    assert argv[:8] == ["/usr/bin/tmux", "new-session", "-d", "-s",
                        "sb-claude-abc", "-c", "/p a/b'c", "-x"]
    assert argv[-2] == "--"
    # the shell string tmux runs parses back to exactly the argv list
    assert shlex.split(argv[-1]) == cmd


def test_resolve_bin_configured_path_and_extra_dirs(tmp_path, monkeypatch):
    b = tmp_path / "mykimi"
    b.write_text("#!/bin/sh\n")
    b.chmod(0o755)
    assert resolve_bin("kimi", str(b), which=lambda x: None) == str(b)
    assert resolve_bin("kimi", str(tmp_path / "missing"),
                       which=lambda x: None) is None
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / ".local" / "bin").mkdir(parents=True)
    c = tmp_path / ".local" / "bin" / "claude"
    c.write_text("#!/bin/sh\n")
    c.chmod(0o755)
    assert resolve_bin("claude", "claude", which=lambda x: None) == str(c)
    assert resolve_bin("claude", "claude",
                       which=lambda x: "/usr/bin/claude") == "/usr/bin/claude"


# ----------------------------------------------------------------- Launcher

class FakeTmux:
    """Records tmux calls; capture-pane returns a scripted screen."""

    def __init__(self, screens=None, new_rc=0):
        self.calls = []
        self.screens = screens or (lambda n: "Welcome\ncontext: 0%")
        self.captures = 0
        self.new_rc = new_rc
        self.alive = True
        self.hook = None

    def __call__(self, argv, timeout=15):
        self.calls.append(list(argv))
        sub = argv[1]
        if sub == "new-session":
            if self.new_rc:
                return R(1, "", "duplicate session: x\n")
            return R(0, "4242 %7\n")
        if sub == "capture-pane":
            self.captures += 1
            if self.hook:
                self.hook(self.captures)
            if not self.alive:
                return R(1, "", "no such pane")
            return R(0, self.screens(self.captures))
        if sub == "has-session":
            return R(0 if self.alive else 1)
        return R(0)

    def sent(self):
        return [c for c in self.calls if c[1] == "send-keys"]


def mk_launcher(fake, **kw):
    t = [0.0]
    lau = Launcher(bins={}, which=lambda b: "/usr/bin/" + b, runner=fake,
                   clock=lambda: t[0],
                   sleeper=lambda s: t.__setitem__(0, t[0] + s),
                   spawn_thread=lambda fn: None, wall_clock=lambda: 1000,
                   **kw)
    return lau, t


def test_launch_builds_tmux_command(tmp_path):
    fake = FakeTmux()
    lau, _ = mk_launcher(fake)
    rec = lau.launch("claude", str(tmp_path), full_access=True,
                     prompt="  hello world  ")
    new = fake.calls[0]
    assert new[0] == "/usr/bin/tmux" and new[1] == "new-session"
    assert new[new.index("-c") + 1] == str(tmp_path)
    assert new[new.index("-s") + 1] == rec["tmux"]
    assert rec["tmux"].startswith("sb-claude-")
    assert shlex.split(new[-1]) == ["/usr/bin/claude",
                                    "--dangerously-skip-permissions",
                                    "--", "hello world"]
    assert rec["pane"] == "%7" and rec["status"] == "starting"
    assert rec["prompt_sent"] is True and rec["prompt_pending"] is False
    assert lau.get(rec["id"])["pane_pid"] == 4242
    assert rec["attach"] == "tmux attach -t " + rec["tmux"]


def test_launch_refusals(tmp_path):
    fake = FakeTmux()
    lau, _ = mk_launcher(fake)
    with pytest.raises(LaunchError, match="未知"):
        lau.launch("bash", str(tmp_path))
    with pytest.raises(LaunchError, match="不存在"):
        lau.launch("kimi", str(tmp_path / "missing"))
    lau2, _ = mk_launcher(fake, full_access_enabled=False)
    with pytest.raises(LaunchError, match="完全权限"):
        lau2.launch("kimi", str(tmp_path), full_access=True)
    lau3, _ = mk_launcher(fake, disabled_reason="只读模式 (--no-send)")
    with pytest.raises(LaunchError, match="只读"):
        lau3.launch("kimi", str(tmp_path))
    lau4 = Launcher(which=lambda b: None if b == "tmux" else "/x/" + b,
                    runner=fake)
    with pytest.raises(LaunchError, match="tmux"):
        lau4.launch("kimi", str(tmp_path))
    assert lau4.agents_info()["enabled"] is False
    assert "tmux" in lau4.agents_info()["reason"]
    lau5 = Launcher(which=lambda b: "/usr/bin/tmux" if b == "tmux" else None,
                    runner=fake, bins={"claude": "claude-nope",
                                       "codex": "codex-nope",
                                       "kimi": "kimi-nope"})
    with pytest.raises(LaunchError, match="找不到 kimi"):
        lau5.launch("kimi", str(tmp_path))
    info = lau5.agents_info()
    assert info["enabled"] is True
    assert all(not a["available"] and a["reason"] for a in info["agents"])
    bad = FakeTmux(new_rc=1)
    lau6, _ = mk_launcher(bad)
    with pytest.raises(LaunchError, match="duplicate session"):
        lau6.launch("kimi", str(tmp_path))
    assert not [c for c in fake.calls if c[1] == "new-session"]


def test_kimi_prompt_typed_after_ready_marker(tmp_path):
    screens = lambda n: "" if n < 3 else (
        "loading" if n < 6 else "Welcome\n> \ncontext: 0% (0/1M)")
    fake = FakeTmux(screens)
    lau, _ = mk_launcher(fake)
    rec = lau.launch("kimi", str(tmp_path), prompt="line one\nline two")
    assert rec["prompt_pending"] is True
    assert shlex.split(fake.calls[0][-1]) == ["/usr/bin/kimi"]
    lau._watch(rec["id"], "kimi", "/usr/bin/tmux", rec["pane"],
               "line one\nline two")
    sent = fake.sent()
    assert sent[0] == ["/usr/bin/tmux", "send-keys", "-t", "%7", "-l", "--",
                       "line one line two"]
    assert sent[1] == ["/usr/bin/tmux", "send-keys", "-t", "%7", "Enter"]
    # typed only after the ready marker was on screen
    assert fake.captures >= 6
    got = lau.get(rec["id"])
    assert got["prompt_sent"] is True and got["prompt_pending"] is False


def test_trust_dialog_is_surfaced_not_auto_answered(tmp_path):
    state = {"trusted": False}
    trust = ("Trust this project?\n/srv/x\n> Trust and continue\n  Exit")
    fake = FakeTmux(lambda n: "Welcome\ncontext: 0%" if state["trusted"]
                    else trust)
    lau, _ = mk_launcher(fake)
    rec = lau.launch("kimi", str(tmp_path), prompt="hi")
    lid = rec["id"]
    seen = {}

    def hook(n):
        r = lau.get(lid)
        if n == 5:
            # the watcher has surfaced the dialog and typed nothing
            seen["attention"] = r["attention"]
            seen["sent_before"] = list(fake.sent())
            lau.answer(lid, "accept")
            state["trusted"] = True
    fake.hook = hook
    lau._watch(lid, "kimi", "/usr/bin/tmux", rec["pane"], "hi")
    assert seen["attention"]["kind"] == "trust"
    assert "Trust this project?" in seen["attention"]["text"]
    assert seen["sent_before"] == []
    sent = fake.sent()
    assert sent[0][-1] == "Enter" and "-l" not in sent[0]   # the answer
    assert sent[1][-3:] == ["-l", "--", "hi"]                 # the prompt
    got = lau.get(lid)
    assert got["attention"] is None and got["prompt_sent"] is True


def test_answer_reject_sends_escape_and_validates(tmp_path):
    fake = FakeTmux(lambda n: "Do you trust the files in this folder?")
    lau, _ = mk_launcher(fake)
    rec = lau.launch("claude", str(tmp_path))
    with pytest.raises(LaunchError, match="没有需要回答"):
        lau.answer(rec["id"], "accept")
    lau._set(rec["id"], attention={"kind": "trust", "text": "x"})
    with pytest.raises(LaunchError, match="未知选项"):
        lau.answer(rec["id"], "maybe")
    out = lau.answer(rec["id"], "reject")
    assert fake.sent()[-1] == ["/usr/bin/tmux", "send-keys", "-t", "%7",
                               "Escape"]
    assert out["attention"] is None
    with pytest.raises(LaunchError):
        lau.answer("deadbeef", "accept")


def test_watch_reports_dead_pane(tmp_path):
    fake = FakeTmux()
    fake.alive = False
    lau, _ = mk_launcher(fake)
    rec = lau.launch("kimi", str(tmp_path), prompt="hi")
    lau._watch(rec["id"], "kimi", "/usr/bin/tmux", rec["pane"], "hi")
    got = lau.get(rec["id"])
    assert got["prompt_pending"] is False and "已结束" in got["error"]
    assert fake.sent() == []
