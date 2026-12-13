"""sessionboard entry point.

    python3 -m sessionboard [--port 8765] [--host 127.0.0.1]
        [--claude-root DIR] [--codex-root DIR] [--kimi-root DIR]
        [--state-file FILE] [--token-file FILE] [--no-ps] [--no-auth]
        [--demo] [--now MS]

Roots can also be set via SESSIONBOARD_CLAUDE_ROOT / _CODEX_ROOT /
_KIMI_ROOT.  The token can be set via SESSIONBOARD_TOKEN.
"""

from __future__ import annotations

import argparse
import os
import shlex
import socket
import sys
import time

from .control import Controller
from .launcher import Launcher
from .liveness import Liveness
from .projects import ProjectStore
from .remote import Hub
from .server import Dashboard, build_server, load_or_create_token
from .store import StateStore
from .summarizer import Summarizer

DEFAULT_PORT = 8765


def primary_ips():
    """Non-loopback IPv4 addresses, via the UDP-connect trick (no traffic
    is actually sent).  Falls back to the hostname lookup."""
    ips = []
    for target in ("8.8.8.8", "192.168.1.1", "10.0.0.1"):
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect((target, 80))
            ip = s.getsockname()[0]
            if not ip.startswith("127.") and ip not in ips:
                ips.append(ip)
                break
        except OSError:
            pass
        finally:
            s.close()
    if not ips:
        try:
            ip = socket.gethostbyname(socket.gethostname())
            if not ip.startswith("127."):
                ips.append(ip)
        except OSError:
            pass
    return ips


def _write_port_file(path, port):
    with open(path, "w", encoding="utf-8") as f:
        f.write(str(port))


def demo_fixtures_dir():
    here = os.path.dirname(os.path.abspath(__file__))
    for base in (os.path.dirname(here), os.getcwd()):
        cand = os.path.join(base, "tests", "fixtures")
        if os.path.isdir(cand):
            return cand
    return None


def main(argv=None):
    p = argparse.ArgumentParser(
        prog="sessionboard",
        description="Web dashboard for coding-agent CLI sessions "
                    "(Claude Code, Codex, Kimi Code).")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=DEFAULT_PORT)
    p.add_argument("--claude-root",
                   default=os.environ.get("SESSIONBOARD_CLAUDE_ROOT",
                                          "~/.claude/projects"))
    p.add_argument("--codex-root",
                   default=os.environ.get("SESSIONBOARD_CODEX_ROOT",
                                          "~/.codex/sessions"))
    p.add_argument("--kimi-root",
                   default=os.environ.get("SESSIONBOARD_KIMI_ROOT",
                                          "~/.kimi-code"))
    p.add_argument("--state-file", default="~/.sessionboard/state.json")
    p.add_argument("--token-file", default="~/.sessionboard/token")
    p.add_argument("--no-ps", action="store_true",
                   help="disable process liveness; use mtime heuristics")
    p.add_argument("--no-auth", action="store_true",
                   help="disable token auth (NOT recommended)")
    p.add_argument("--demo", action="store_true",
                   help="serve the bundled fixture sessions (tests/fixtures)")
    p.add_argument("--now", type=int, default=None,
                   help="override 'now' (ms epoch) for state classification")
    p.add_argument("--unread-hours", type=float,
                   default=float(os.environ.get("SESSIONBOARD_UNREAD_HOURS",
                                                "24")),
                   help="dead sessions older than this go to history "
                        "instead of done_unread (default 24)")
    p.add_argument("--summary-model", default="deepseek-flash",
                   help="model for AI progress summaries "
                        "(default deepseek-flash)")
    p.add_argument("--summary-base-url", default="https://api.deepseek.com",
                   help="OpenAI-compatible base URL for summaries")
    p.add_argument("--summary-key-file", default=None,
                   help="file containing the API key (alternative to "
                        "DEEPSEEK_API_KEY)")
    p.add_argument("--no-summary", action="store_true",
                   help="disable AI progress summaries entirely")
    p.add_argument("--summary-concurrency", type=int, default=2,
                   help="max concurrent summary API calls (default 2)")
    p.add_argument("--summary-min-interval", type=float, default=60.0,
                   help="min seconds between summary calls per session "
                        "(default 60)")
    p.add_argument("--no-send", action="store_true",
                   help="read-only mode: disable chat control entirely")
    p.add_argument("--no-full-access", action="store_true",
                   help="disable the full-access toggle entirely")
    p.add_argument("--no-launch", action="store_true",
                   help="disable creating new agent sessions from the UI")
    p.add_argument("--resume-claude-args", default=None,
                   help="custom args for headless claude resume "
                        "(shlex-split; default: --permission-mode default)")
    p.add_argument("--resume-codex-args", default=None,
                   help="custom args for headless codex resume "
                        "(shlex-split; default: none = read-only sandbox)")
    p.add_argument("--resume-kimi-args", default=None,
                   help="custom args for headless kimi resume (shlex-split)")
    p.add_argument("--claude-bin", default="claude")
    p.add_argument("--codex-bin", default="codex")
    p.add_argument("--kimi-bin", default="kimi")
    p.add_argument("--port-file", default=None,
                   help="write the actually bound port to FILE after bind")
    p.add_argument("--no-hosts", action="store_true",
                   help="disable multi-host (hub) mode")
    p.add_argument("--ssh-bin", default="ssh")
    p.add_argument("--ssh-config", default="~/.ssh/config")
    args = p.parse_args(argv)

    if args.demo:
        fixtures = demo_fixtures_dir()
        if not fixtures:
            print("error: tests/fixtures not found for --demo",
                  file=sys.stderr)
            return 2
        roots = {"claude": os.path.join(fixtures, "claude"),
                 "codex": os.path.join(fixtures, "codex"),
                 "kimi": os.path.join(fixtures, "kimi")}
        args.no_ps = True  # fixture processes obviously do not exist
    else:
        roots = {"claude": args.claude_root, "codex": args.codex_root,
                 "kimi": args.kimi_root}

    store = StateStore(args.state_file)
    liveness = None if args.no_ps else Liveness()

    # AI progress summaries: opt-in by key presence; never print the key.
    summary_key = None
    if not args.no_summary:
        summary_key = os.environ.get("DEEPSEEK_API_KEY") or None
        if not summary_key and args.summary_key_file:
            try:
                with open(os.path.expanduser(args.summary_key_file),
                          encoding="utf-8") as f:
                    summary_key = f.read().strip() or None
            except OSError:
                print("warning: cannot read --summary-key-file "
                      f"{args.summary_key_file}; summaries disabled",
                      file=sys.stderr, flush=True)
    cache_path = os.path.join(os.path.dirname(store.path), "summaries.json")
    summarizer = Summarizer(
        api_key=summary_key, model=args.summary_model,
        base_url=args.summary_base_url, cache_path=cache_path,
        concurrency=args.summary_concurrency,
        min_interval_s=args.summary_min_interval)

    custom_args = {}
    for tool, raw in (("claude", args.resume_claude_args),
                      ("codex", args.resume_codex_args),
                      ("kimi", args.resume_kimi_args)):
        if raw is not None:
            custom_args[tool] = shlex.split(raw)
    controller = Controller(
        disabled=args.no_send,
        bins={"claude": args.claude_bin, "codex": args.codex_bin,
              "kimi": args.kimi_bin},
        resume_args=custom_args,
        state_dir=os.path.dirname(store.path),
        full_access_getter=store.is_full_access,
        full_access_enabled=not args.no_full_access)

    now_fn = None
    if args.now is not None:
        fixed = args.now
        now_fn = lambda: fixed
    hub = None
    if not args.no_hosts:
        state_dir = os.path.dirname(store.path)
        hub = Hub(os.path.join(state_dir, "hosts.json"), state_dir,
                  ssh_bin=args.ssh_bin, ssh_config=args.ssh_config)

    state_dir = os.path.dirname(store.path)
    projects = ProjectStore(os.path.join(state_dir, "projects.json"))
    launcher = None
    if not args.no_launch:
        launcher = Launcher(
            disabled_reason="只读模式 (--no-send)" if args.no_send else
            ("--demo 模式不能新建 session" if args.demo else None),
            bins={"claude": args.claude_bin, "codex": args.codex_bin,
                  "kimi": args.kimi_bin},
            full_access_enabled=not args.no_full_access,
            state_dir=state_dir)

    dashboard = Dashboard(roots, store, liveness=liveness, now_fn=now_fn,
                          unread_hours=args.unread_hours,
                          summarizer=summarizer, controller=controller,
                          hub=hub, projects=projects, launcher=launcher,
                          pid_in_pane=controller.pid_in_pane)

    if args.demo and args.now is None:
        # Demo mode: pretend "now" is just after the latest fixture event,
        # so the fixtures show a variety of states instead of all-history.
        latest = max((s["updated_at"] for s in dashboard.scan()["sessions"]),
                     default=int(time.time() * 1000))
        demo_now = latest + 10_000
        dashboard.now_fn = lambda: demo_now

    if args.no_auth:
        token = None
        print("=" * 64)
        print("WARNING: --no-auth given. The dashboard is UNAUTHENTICATED.")
        print("Anyone who can reach this port can read session logs.")
        print("=" * 64)
    else:
        token = os.environ.get("SESSIONBOARD_TOKEN") or \
            load_or_create_token(args.token_file)

    httpd = build_server(args.host, args.port, dashboard, token)
    bound_port = httpd.server_address[1]   # real port (also with --port 0)

    if args.port_file:
        try:
            _write_port_file(args.port_file, httpd.server_address[1])
        except OSError as e:
            print(f"warning: cannot write --port-file: {e}",
                  file=sys.stderr, flush=True)

    if hub is not None:
        hub.auto_connect()      # background; never blocks startup

    hostname = socket.gethostname()
    suffix = "" if token is None else f"?token={token}"
    print(f"sessionboard listening (liveness: {dashboard.liveness_mode})",
          flush=True)
    if summarizer.enabled:
        print(f"  AI summaries: enabled (model {summarizer.model}, "
              f"max {args.summary_concurrency} concurrent)", flush=True)
    else:
        print("  AI summaries: disabled (no DEEPSEEK_API_KEY / --no-summary)",
              flush=True)
    if controller.disabled:
        print("  chat control: disabled (--no-send, read-only)", flush=True)
    else:
        fa = "off (--no-full-access)" if args.no_full_access else \
            "toggle available"
        print(f"  chat control: enabled (tmux / headless resume; "
              f"full-access {fa})", flush=True)
    ls = dashboard.launch_settings()
    print("  new sessions: " + ("enabled (tmux)" if ls["enabled"] else
                                f"disabled ({ls['reason']})"), flush=True)
    print(f"  local:   http://127.0.0.1:{bound_port}/{suffix}", flush=True)
    if args.host == "0.0.0.0":
        for ip in primary_ips():
            print(f"  network: http://{ip}:{bound_port}/{suffix}", flush=True)
        print(f"  hostname: {hostname}", flush=True)
        print(f"  ssh tunnel: ssh -L {bound_port}:127.0.0.1:{bound_port} "
              f"<user>@{hostname}", flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
