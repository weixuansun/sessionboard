# sessionboard

A local, **read-only** web dashboard that observes running coding-agent CLI
sessions — Claude Code, Codex CLI, and Kimi Code — by reading their local
log files. The agents keep running in their own terminals; sessionboard
only reads the logs. No sending prompts, no fork/merge.

Pure Python 3 standard library (no pip dependencies at runtime) plus one
self-contained HTML/JS/CSS page (no build step, no CDN, no external
requests — works on machines with no internet).

## Quick start

```sh
python3 -m sessionboard                      # http://127.0.0.1:8765
python3 -m sessionboard --host 0.0.0.0       # reachable from your LAN
python3 -m sessionboard --demo               # bundled fixture sessions
```

On first start an access token is generated and the ready-to-open URL is
printed, e.g. `http://127.0.0.1:8765/?token=...`. Opening that URL sets an
HttpOnly cookie and redirects to the clean URL; keep the tokenized URL for
other browsers.

## Session sources

| Tool        | Default root        | Override flag     | Env var                    |
|-------------|---------------------|-------------------|----------------------------|
| Claude Code | `~/.claude/projects`| `--claude-root`   | `SESSIONBOARD_CLAUDE_ROOT` |
| Codex CLI   | `~/.codex/sessions` | `--codex-root`    | `SESSIONBOARD_CODEX_ROOT`  |
| Kimi Code   | `~/.kimi-code`      | `--kimi-root`     | `SESSIONBOARD_KIMI_ROOT`   |

Missing directories are tolerated. Parsed summaries are cached by
(path, mtime, size), so the 3-second polling is cheap.

Other flags: `--port 8765`, `--state-file ~/.sessionboard/state.json`,
`--token-file ~/.sessionboard/token`, `--no-ps` (disable process liveness),
`--no-auth` (see below), `--now <ms>` (override "now", useful for demos),
`--unread-hours 24` (see States below).

## States

| State        | Meaning |
|--------------|---------|
| `running`    | log written within the last 30 s (process alive, or liveness unknown) |
| `waiting`    | process alive, last event is an assistant turn end or a permission/approval request — the agent is parked on you |
| `idle`       | process alive, last event was mid-work (tool call/result) but nothing written for > 15 min |
| `done_unread`| process gone, the session has new activity you haven't opened yet, and the last update is within the unread window (default 24 h) |
| `history`    | process gone and everything seen; anything you collapse manually; and never-seen dead sessions older than the unread window |

Thresholds are constants in `sessionboard/classify.py`. Waiting takes
priority over idle while it is the latest event. A dead session flips from
`done_unread` to `history` when you open its workflow (or POST `/seen`).
"Pin back to canvas" shows a history session on the main canvas again.

The **unread window** keeps an old backlog from flooding the canvas: a
dead session only counts as unread when its last update is newer than
`--unread-hours` (env `SESSIONBOARD_UNREAD_HOURS`, default `24`). Older
never-seen sessions go straight to `history`. The active window is
reported as `unread_hours` in `/api/sessions`.

**Liveness** (`liveness` field in `/api/sessions`): with `ps` mode, live
agent processes are found by scanning `/proc` on Linux (falling back to
`ps` + `lsof` on macOS) and matched to sessions by session id in the
command line, then by working directory (most recently updated session
wins when several share a cwd). With `--no-ps` or if scanning fails, the
server reports `heuristic` mode: written < 30 s → running; updated within
2 h → waiting (if turn end / approval) or idle; older → dead.

## Running on a remote machine

The primary scenario: sessionboard runs on a remote Linux dev box (GPU
machine, possibly offline) and you open it from your laptop.

```sh
python3 -m sessionboard --host 0.0.0.0 --port 8765
```

Startup prints the tokenized URLs, including the machine's primary
non-loopback IP and hostname, plus an SSH-tunnel hint.

- **Token**: generated on first start, stored `0600` in
  `~/.sessionboard/token` (dir `0700`). Override with `SESSIONBOARD_TOKEN`
  or `--token-file`. To **rotate**: delete the file and restart — a new
  token is generated.
- **From your laptop**: browse to the printed `http://<ip>:8765/?token=...`.
  The page needs the token on every request; the cookie is set via the
  redirect.
- **Firewall**: the port must be reachable (e.g. `sudo ufw allow 8765/tcp`
  or your cloud security group). If you can't or don't want to open a
  port, use the SSH tunnel instead.
- **SSH tunnel (recommended on untrusted networks)**: bind locally and
  tunnel:
  ```sh
  python3 -m sessionboard                       # binds 127.0.0.1
  ssh -L 8765:127.0.0.1:8765 user@gpu-box       # on your laptop
  # then open http://127.0.0.1:8765/?token=... on the laptop
  ```
- **Keep it running**: `tmux` / `nohup python3 -m sessionboard &`, or a
  `systemd --user` unit:
  ```ini
  [Service]
  ExecStart=%h/bin/python3 -m sessionboard --host 0.0.0.0 --port 8765
  Restart=on-failure
  ```
  (run with `systemctl --user enable --now sessionboard` from the module
  directory; enable lingering for boot persistence).
- **Security notes**: this is plain HTTP — the token travels in clear text
  on any network between you and the machine, and session logs contain
  code and prompts. On anything but a trusted LAN, prefer the SSH tunnel.
  `--no-auth` disables auth entirely; only use it on a loopback bind or a
  fully trusted network (a loud warning is printed). State-changing POSTs
  reject cross-origin requests. The token never appears in access logs.

## API

- `GET /api/sessions` — `{liveness, now, unread_hours, sessions:[summary + state + alive]}`
- `GET /api/sessions/<tool>/<id>` — full workflow (turns, steps,
  subagents, conclusions) plus `state`, `alive` and `liveness`;
  also marks the session seen
- `POST /api/sessions/<tool>/<id>/seen` — mark seen
- `POST /api/sessions/<tool>/<id>/collapse` — collapse to history
- `POST /api/sessions/<tool>/<id>/pin` — pin back to canvas

POST bodies are JSON; `collapse`/`pin` accept `{"value": true|false}`.
Auth: cookie `sb_token`, `Authorization: Bearer`, or `?token=` (302 +
cookie). Unauthorized API calls get `401 {"error":"unauthorized"}`;
browser page requests get a small explanatory 401 page.

## Demo

```sh
python3 -m sessionboard --demo
```

Serves the fixture sessions from `tests/fixtures/` (synthetic Claude/Codex
logs + sanitised Kimi logs in the real wire format), disables process
liveness, and pretends "now" is just after the latest fixture event so the
board shows a variety of states (running / waiting / idle / unread).

## Development

```sh
.venv/bin/pytest -q
```

Layout: `sessionboard/{__main__,server,models,classify,liveness,store}.py`,
`sessionboard/parsers/{claude,codex,kimi}.py`,
`sessionboard/static/index.html`, `tests/`.

## Known limits

- Prototype: parsing is schema-tolerant but best-effort; exotic or future
  log formats degrade to `other` events rather than failing.
- Claude sidechain (Task subagent) attribution uses parentUuid chains;
  heavily interleaved subagents may attach to the most recent Task call.
- Liveness matching by cwd can misattribute when several live sessions of
  the same tool share one directory (most recently updated wins).
- Plain HTTP (see security notes above); no TLS.
- Summaries use a 64 KB tail read; a single event line larger than that is
  skipped.
