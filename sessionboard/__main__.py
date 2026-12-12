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
import socket
import sys
import time

from .liveness import Liveness
from .server import Dashboard, build_server, load_or_create_token
from .store import StateStore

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
        description="Read-only dashboard for coding-agent CLI sessions.")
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

    now_fn = None
    if args.now is not None:
        fixed = args.now
        now_fn = lambda: fixed
    dashboard = Dashboard(roots, store, liveness=liveness, now_fn=now_fn,
                          unread_hours=args.unread_hours)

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

    hostname = socket.gethostname()
    suffix = "" if token is None else f"?token={token}"
    print(f"sessionboard listening (liveness: {dashboard.liveness_mode})",
          flush=True)
    print(f"  local:   http://127.0.0.1:{args.port}/{suffix}", flush=True)
    if args.host == "0.0.0.0":
        for ip in primary_ips():
            print(f"  network: http://{ip}:{args.port}/{suffix}", flush=True)
        print(f"  hostname: {hostname}", flush=True)
        print(f"  ssh tunnel: ssh -L {args.port}:127.0.0.1:{args.port} "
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
