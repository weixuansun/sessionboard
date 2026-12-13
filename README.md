# sessionboard

A local web dashboard of coding-agent CLI sessions — Claude Code, Codex
CLI, and Kimi Code. Active sessions show as cards, history sits in a
sidebar, and each session opens as one Codex-style timeline (chat plus
inline workflow steps). From a session you can send prompts to the agent
(chat control via tmux or headless resume, with an optional full-access
toggle and slash-command popup; `--no-send` makes it fully read-only).
A hub mode lets one instance (e.g. on a Mac) add SSH dev machines from
the UI and show their sessions too.

Pure Python 3 standard library (no pip dependencies at runtime) plus one
self-contained HTML/JS/CSS page (no build step, no CDN, no external
requests — works on machines with no internet).

## Quick start

Works on macOS and Linux with Python 3.8+ (standard library only, so no
runtime pip dependencies and no install step):

```sh
git clone https://github.com/weixuansun/sessionboard.git
cd sessionboard
python3 -m sessionboard                      # http://127.0.0.1:8765
```

Startup prints the ready-to-open URL including the access token, e.g.
`http://127.0.0.1:8765/?token=...`. On later starts the same token is
reused from `~/.sessionboard/token`; print the URL again with
`echo "http://127.0.0.1:8765/?token=$(cat ~/.sessionboard/token)"`.

Optional: run the test suite (needs pytest):

```sh
python3 -m venv .venv && .venv/bin/pip install pytest
.venv/bin/pytest -q
```

Other ways to start:

```sh
python3 -m sessionboard --host 0.0.0.0       # reachable from your LAN
python3 -m sessionboard --demo               # bundled fixture sessions
```

On first start an access token is generated and the ready-to-open URL is
printed, e.g. `http://127.0.0.1:8765/?token=...`. Opening that URL sets an
HttpOnly cookie and redirects to the clean URL; keep the tokenized URL for
other browsers. A `?token=` in the URL always wins over
an existing cookie. Browsers share cookies across ports, so a stale cookie
from another sessionboard on the same host can't lock you out.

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
`--unread-hours 24` (see States below), `--no-launch` (disable creating sessions from the UI; see Projects).

## AI progress summaries (optional, opt-in)

Each active card can show a short AI-generated Chinese progress summary
(1–2 sentences: goal + current progress / what it is waiting on). It is
**opt-in**: without a key nothing is started — no worker threads, no
network traffic, cards show the native first-prompt text.

Enable by providing a key (never printed, logged, cached, or sent
anywhere except the configured API):

```sh
export DEEPSEEK_API_KEY=...          # or: --summary-key-file FILE
python3 -m sessionboard
```

| Flag / env | Default | Meaning |
|------------|---------|---------|
| `DEEPSEEK_API_KEY` | — | API key (opt-in switch) |
| `--summary-key-file FILE` | — | read the key from a file instead |
| `--no-summary` | off | disable the layer entirely |
| `--summary-model` | `deepseek-flash` | model id |
| `--summary-base-url` | `https://api.deepseek.com` | OpenAI-compatible endpoint |
| `--summary-concurrency` | `2` | max concurrent API calls |
| `--summary-min-interval` | `60` | min seconds between calls per session |

How it works: generation happens in background worker threads (never in
the request path). A session is re-summarised only when it has new steps
(cache key = tool:session_id:step_count), debounced per session with
exponential backoff after errors. Results are cached in
`~/.sessionboard/summaries.json` (next to the state file); a restart with
an unchanged step count makes no API call. Only active canvas sessions
(running / waiting / idle / done_unread) are summarised — history is not.

**Privacy note:** when enabled, a bounded excerpt of each active session
(first prompt + the last ~12 step labels, capped at ~4000 chars) is sent
to the configured API (`api.deepseek.com` by default). When disabled (no
key or `--no-summary`), nothing is ever sent. The card shows an
"AI 总结" marker with the summary's age; stale summaries show "更新中…",
pending ones "总结生成中…", failures "总结失败" (hover for the error).
On API errors the last good text is kept and surfaced with
`status: "error"` in the API.

## Projects and new sessions

**Projects = working directories.** The canvas is grouped by project. Each
project section shows its active cards plus a **＋ 新建 Session** button. The
left sidebar lists every project with its active-session count, and its
history underneath grouped by day. In hub mode projects are per host, with a
host chip on each project. A session's project is

1. the deepest *saved* project that contains its cwd, else
2. the enclosing git work tree (nearest parent with a `.git`; never your
   home directory or `/`), else
3. the cwd itself.

Sessions without a cwd go to **其他/未归类**.

**新建 Project** (top bar or sidebar): pick the host (本机 or a connected
remote), enter an absolute path (`~` is expanded) and optionally a display
name. Tick *目录不存在时创建* to `mkdir -p` it. Saved projects live in
`<state dir>/projects.json` (`~/.sessionboard/projects.json` by default; on a
remote host, in its own agent state dir). That way an empty project shows up
before it has any session.

The server validates paths: absolute only, no `..` segments, no NUL or
newlines, not `/` itself, and must be a directory. It stores the realpath.
Removing a project never deletes files.

**新建 Session**: choose Claude Code, Codex or Kimi Code. An agent whose
binary isn't found on that host is greyed out, with the reason. Binaries are
looked up in `--{tool}-bin`, then `$PATH`, then `~/.kimi-code/bin`,
`~/.local/bin`, `/opt/homebrew/bin`, `/usr/local/bin` and similar. You also
set the full-access switch and an optional first prompt. The server starts
the agent's interactive TUI in a new detached tmux session in the project
directory:

```sh
tmux new-session -d -s sb-<tool>-<hex> -c <project dir> -x 200 -y 50 -- '<cmd>'
claude [--dangerously-skip-permissions] [-- <first prompt>]
codex  [--dangerously-bypass-approvals-and-sandbox] [-- <first prompt>]
kimi   [--auto]
```

The command string is built with `shlex.join` from an argv list, so the path
and prompt can't inject shell syntax. Claude and Codex take the first prompt
as their documented positional `[PROMPT]` argument. Kimi's TUI has no
initial-prompt argument, so sessionboard types the prompt through tmux (the
same path as chat control) once the TUI's status bar is drawn. For Kimi,
full access maps to `--auto` ("Never Ask" mode; see `kimi --help`). The
headless resume channel still uses `kimi -p`, which always auto-approves.

The UI then shows a **启动中…** page (`#/launch/<host>/<id>`) until the new
session's log appears. It picks the session that

- uses the same tool,
- runs in the same directory,
- started after the launch, and
- isn't claimed by another launch,

preferring the session whose live process runs inside the new tmux pane. It
then opens that session's conversation view, where chat control works over
the tmux channel. The page also shows the tmux name and the
`tmux attach -t ...` command, so you can always open the terminal yourself.

- **Start-up dialogs are never answered for you.** In a directory it hasn't
  seen, an agent may ask whether to trust it (Kimi 2.10: *Trust this
  project?*; Claude and Codex ask similar questions). sessionboard detects
  the dialog, shows its text on the launch page and waits. **信任并继续**
  sends Enter, which picks the highlighted first option. **退出** sends Esc.
  The first prompt is typed only after that.
- Time spent on a dialog doesn't count toward the 90 s discovery timeout.
- Without a first prompt, some agents (Kimi, Claude) write no log until you
  send the first message, so the page times out with an explanation. The
  agent keeps running in tmux. Its session shows up as soon as it writes a
  log.
- If the tmux session ends before a log appears (for example, not logged in
  or a bad config), the launch page says so.

**Turning it off:**

- `--no-launch` disables launching; projects still work.
- `--no-send` (read-only) disables both project creation and launching.
- `--demo` disables launching.

**Hub mode:** creating projects and launching on a remote host go to that
host's agent API over the existing tunnel, with its token, exactly like chat
control. A hub started with `--no-launch` or `--no-send` refuses remote
launches too. A host added as 只读 refuses them on its own side.

**API:**

- `GET /api/agents`
- `POST /api/projects` `{path, create, name}`
- `POST /api/projects/remove` `{path}`
- `POST /api/launch` `{tool, path, full_access, prompt}`
- `GET /api/launches/<id>`
- `POST /api/launches/<id>/answer` `{choice: accept|reject}`

Each also has a host-prefixed form: `/api/hosts/<host>/agents`,
`.../projects`, `.../projects/remove`, `.../launch`, `.../launches/<id>` and
`.../launches/<id>/answer`. `/api/sessions` gains a per-session
`project_path` plus top-level `projects` and `launch_settings`. All of these
endpoints need the token, and POSTs reject foreign origins.

## Chat control (optional, on by default)

The session view (`#/s/<tool>/<id>`) is one **unified timeline**: each
turn shows the user's prompt as a right-aligned chat bubble, the turn's
tool steps as workflow nodes on a vertical rail (grouped folds like
"Wrote 14 files", subagent branches), and the assistant's reply as a
left-aligned, readable markdown text block (Codex-app style; bold,
italic, inline/fenced code, headings and lists). The latest turn is
expanded by default; finished older turns fold into a one-line
"已处理 N 步 · 用时 … ▸" row (your choices survive the 3 s
poll, and step nodes are built lazily only when expanded). A compact
header carries What it's doing / Where it is / Latest conclusion (plus
the AI summary when enabled), all truncated and expandable. New events
auto-scroll only when you're already near the bottom; otherwise a
floating "↓ 新消息" pill appears. A message box at the bottom
(Ctrl/Cmd+Enter or 发送) delivers a prompt to that session; a pending
bubble shows until the log reflects the sent message.

**Delivery channels** (picked automatically per session):

| Channel | When | How |
|---------|------|-----|
| `tmux` | CLI process alive and inside tmux | the prompt is typed into the pane (`tmux send-keys -l`, then Enter) — identical to typing in the terminal; permissions are whatever that terminal session has |
| `resume` | process exited | headless relaunch resuming the session (below) |
| `none` | process alive but not in tmux | refused: 请在终端里回复，或改用 tmux 启动 |

Headless resume commands (argv lists, **no shell** — quotes, `$(...)`,
backticks, `;` in the prompt are inert):

- claude: `claude -p --resume <id> --permission-mode default -- <prompt>`
- codex: `codex exec resume <id> -- <prompt>` (no extra args — `codex exec`
  defaults to a read-only sandbox)
- kimi: `kimi -S <id> --prompt=<prompt>` — **note: `kimi -p` auto-approves all
  tool calls** (per the docs, prompt mode always uses the "auto"/Never Ask
  permission mode and rejects `--yolo`/`--auto`/`--plan`).

`--` (claude/codex) and the `--prompt=` form (kimi) make sure a prompt that
starts with `-` is never parsed as a flag.

The resumed process runs detached with cwd = the session's work dir
(must still exist) and logs to `~/.sessionboard/sends/`. While it runs,
the session shows as running and further sends are refused.
**Claude caveat:** `claude -p --resume` may write the reply to a *new*
session file/id — the answer may appear as a new card.

**Multi-line prompts:** for the tmux channel newlines are collapsed into
spaces (TUIs treat Enter as submit). The text is sent with
`tmux send-keys -l --`, then, after a 0.5 s pause, a separate `Enter`:
verified with kimi 2.10.0 that an Enter sent in the same burst is swallowed
by the TUI's paste handling and the prompt just sits in the input box. The resume channel passes the prompt
verbatim as one argv element.

**Gating** (enforced server-side, mirrored in the UI): sending is allowed
only in states waiting / idle / done_unread / history-with-exited-process.
Refused when: `running` ("agent 正在运行，等它停下再发"), last event is a
permission/approval request ("agent 在等你批准操作，请在终端里处理"), or
one send is still in flight ("上一条还在处理中"; a resume process still
running, or a tmux send less than 15 s ago). The detail endpoint still
reports the channel and mode while sending is blocked.

Approval detection for Kimi also covers kimi >= 2.10's
`interaction.request` (kind `approval`) wire record, and a live session
whose latest event is an approval request is `waiting` immediately.

Note: after a turn ends the session stays `running` for up to 30 s (the
running window), so the input unlocks up to 30 s after the reply appears.

Flags: `--no-send` (fully read-only; the endpoint answers 403
"只读模式"), `--no-full-access` (disable the full-access toggle
entirely), `--resume-claude-args` / `--resume-codex-args` /
`--resume-kimi-args` (shlex-split custom args, overriding the
conservative defaults above), `--claude-bin` / `--codex-bin` /
`--kimi-bin` (binary lookup: `$PATH`, plus `~/.kimi-code/bin/kimi` for
kimi).

The detail endpoint exposes the decision as
`"control": {"enabled", "channel", "can_send", "reason", "mode", "pane",
"full_access", "full_access_setting"}`.

### Full access (完全权限) toggle

Per-tool switch in the chat view (persisted in the state file under
`settings.full_access`, default **off**). When on, the headless resume
uses the tool's bypass flag **instead of** the conservative default
(custom `--resume-*-args` still apply and are appended):

- claude: `--dangerously-skip-permissions`
  ([docs](https://code.claude.com/docs/en/cli-reference); alias for
  `--permission-mode bypassPermissions`)
- codex: `--dangerously-bypass-approvals-and-sandbox` placed before
  `resume` ([docs](https://developers.openai.com/codex/cli/reference);
  alias `--yolo`)
- kimi: **no flag exists** — `kimi -p` *always* auto-approves every tool
  call ([docs](https://moonshotai.github.io/kimi-code/en/reference/kimi-command.html));
  the toggle changes nothing and the UI always shows
  "FULL ACCESS（kimi -p 固有）" for the kimi resume channel.

Turning the switch on asks for a one-time confirmation; while on, a red
"FULL ACCESS" badge shows next to the input. The tmux channel is
unaffected — a TUI session's permission mode was fixed when it was
launched (the mode string says so). API:
`POST /api/settings/full-access {"tool": "claude", "enabled": true}`
(auth + Origin check; 403 under `--no-send`/`--no-full-access`, 400 for
unknown tools); current state is in `/api/sessions` under
`control_settings`.

### Slash commands

Typing `/` at the start of the chat input opens an autocomplete popup of
the tool's built-in commands (name + short Chinese description) with
arrow/Enter/Tab/Esc and mouse support. Command lists are curated from the
official docs (see `sessionboard/slash.py` for the per-list source URLs):
[kimi](https://moonshotai.github.io/kimi-code/en/reference/slash-commands.html),
[claude](https://code.claude.com/docs/en/commands),
[codex](https://developers.openai.com/codex/cli/slash-commands).

Slash commands are TUI controls, so every entry is `headless: false`:
they can only be delivered via the **tmux** channel (sent as literal text
+ Enter; the TUI's own completion handles them). On the resume channel
the popup greys them out ("仅 tmux 会话可用") and the server refuses
known commands with 400; unknown `/text` is sent as a regular message
(matching the CLIs' documented behaviour).

**Security note:** `/send` is remote command execution on the dev
machine. It requires the auth token like everything else, rejects
cross-origin requests, limits prompts to 8000 chars, and logs only
tool/session/channel/length (never the prompt text, never the token).
Consider `--no-send` when exposing the port on shared networks.

API additions: top-level `"summary": {"enabled", "model"}` in
`/api/sessions`, and per-session
`"ai_summary": null | {"text", "generated_at", "stale", "status", "error"}`
in both the list and the single-session endpoint.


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

## Multi-host (hub) mode

Run ONE sessionboard on your workstation (the hub, e.g. a Mac) and add
SSH dev machines in the web UI ("主机" panel): their sessions show up on
the same canvas with a host chip, and chat control works for them too.

**How it works** (per host, all over the system `ssh`, argv only, no
shell, `BatchMode=yes` — keys / ssh-agent only, no passwords):

1. **检查远端** — require python3 ≥ 3.8.
2. **部署** — the local package version (sha256 over the package files)
   is compared to the remote `~/.sessionboard/app/VERSION`; on mismatch
   an in-memory tar.gz of the package is streamed over ssh and swapped
   in atomically (`app.new` → `app`).
3. **启动远端 agent** — a remote sessionboard is started (or reused if a
   current-version one is alive) with
   `nohup python3 -m sessionboard --host 127.0.0.1 --port 0 --port-file …
   --no-summary [--no-send] [--no-full-access]`. nohup means it survives
   tunnel drops and serves the next connect; the hub only stops it when
   you 删除 the host.
4. **读取令牌** — the remote token is read once and kept in memory only
   (never logged, never in any API response).
5. **建立隧道** — `ssh -N -L 127.0.0.1:<local>:127.0.0.1:<remote>`; the
   hub waits for the remote's unauthenticated `/healthz` (which returns
   only `{"ok":true}`).

`ControlMaster=auto`/`ControlPersist=120` (socket under
`<state dir>/ssh/`, created 0700) is used for the short bootstrap
commands so they share one TCP/auth handshake. The `-N -L` tunnel is a
**separate, non-multiplexed** ssh (`ControlMaster=no`, `ControlPath=none`,
`ServerAliveInterval=15`): a multiplexed `-N` client hands the forward to
the master and exits at once, so the hub could not watch the tunnel
process. Polling goes over the tunnel (plain HTTP), so it never
re-handshakes. A per-host poller
caches `/api/sessions`; drops flip the host to 错误 and it auto-reconnects
with exponential backoff (2s → 60s cap). Per-host flags at add time:
只读 (remote `--no-send`) and 禁用完全权限 (remote `--no-full-access`).
All remote `control` objects are produced by the remote and passed
through unchanged.

**Security:** the remote agent binds 127.0.0.1 — it is only reachable
through the tunnel, and the hub authenticates upstream with the remote
token. Everything still requires the hub's own token. Host keys use
`StrictHostKeyChecking=accept-new` (trust on first use). AI summaries
are generated **on the hub only** (the DeepSeek key never leaves it);
remote agents run with `--no-summary`.

**Flags:** `--no-hosts` (disable hub mode), `--ssh-bin`,
`--ssh-config` (host suggestions in the add-host form). New:
`--port-file FILE` (write the bound port; used by the remote bootstrap
with `--port 0`).

**Troubleshooting (shown per host in the UI):** 认证失败：需要密钥或
ssh-agent（不支持密码登录）· 找不到主机 · 连不上 host:port（拒绝连接/超时）
· 连接被关闭（没有可用的 ssh 服务）· 主机密钥校验失败（known_hosts 不匹配）· 远端没有 python3 (>=3.8) ·
远端 agent 启动超时 (see `~/.sessionboard/agent/agent.log` on the remote).

**Bootstrap details found during live testing:** the start command
`cd`s first and backgrounds only the `nohup` command (backgrounding a
`mkdir && cd && nohup …` list keeps ssh's stdout open, so ssh never
returns); the stop step also deletes the old `agent.port` so a restart
never reads the previous agent's port. Hub mode does not depend on
`--port` being free: the bound port is read from `--port-file`.

**Limits:** do not add two hosts that reach the *same remote account*
(e.g. an ssh-config alias and the same user@host:port): they share
`~/.sessionboard/agent` and the shared ControlMaster socket, so they can
restart each other's agent. Removing a host stops the agent but leaves
`~/.sessionboard/` (app, token file 0600) on the remote; delete it by
hand if you want.

**macOS notes:** the hub's local liveness uses `ps`/`lsof` (no /proc)
via a `ProcessSource` abstraction (Linux keeps reading /proc); the tmux
pane walk uses the ps parent map there. Interpreter launches like
`node /usr/local/bin/claude` are recognized.

**API additions:** `GET /api/hosts`, `GET /api/ssh-config-hosts`,
`POST /api/hosts`, `POST /api/hosts/<name>/connect|disconnect|reconnect|remove`,
host-prefixed mirrors of every session route
(`/api/hosts/<host>/sessions/...`, `/api/hosts/<host>/settings/full-access`;
`local` means this machine), `GET /healthz` (unauthenticated, no data).
`/api/sessions` gains per-session `"host"` and top-level `"hosts"`.

## Multi-agent workbench & real-time sync

Designed for managing several concurrent agent sessions across one or more
projects:

- **Git worktree isolation**: when launching a new session inside a Git
  repository, enable **独立 Git Worktree 隔离** (optionally specifying a
  branch name, defaulting to `sb/<agent>-<hex>`). The worktree is created
  under `<state dir>/worktrees/` and automatically grouped back under the
  parent project on the canvas with an `⎇ wt:<branch>` badge.
- **Needs Attention inbox & web approval**: sessions waiting for approval,
  waiting for a reply, or newly completed (`done_unread`) appear in the top
  **待处理队列** on the board. For live tmux sessions paused on a
  `permission_request`, sessionboard captures the pane excerpt and offers
  one-click **批准 (Enter)** / **拒绝 (Esc)** / `y` / `n` buttons directly
  in the inbox, card, and session view.
- **Session lifecycle & metadata**: rename any session, add tags and notes
  (`POST .../meta`), inspect a live tmux terminal snapshot (`GET .../pane`),
  interrupt a running turn with Ctrl+C (`POST .../interrupt`), or stop/close
  the tmux pane (`POST .../stop`). After an explicit `assistant_turn_end`,
  sessions settle to `waiting` in 3 s instead of 30 s so the chat box unlocks
  quickly.
- **Multi-session split workbench & tabs**: open multiple sessions in a top
  tab bar (`#tabbar`), or toggle **◫ 分屏** to monitor and control a second
  session side-by-side next to the board or another session. Waiting cards
  also support inline **💬 快速回复**.
- **SSE real-time push**: `GET /api/events` streams board updates over
  Server-Sent Events (stdlib only, no dependencies) with instant push after
  POST actions and automatic fallback to polling. Optional browser desktop
  notifications (**🔔**) alert on new approvals, waiting turns, or completed
  sessions.

## API

- `GET /api/sessions` — `{liveness, now, unread_hours, sessions:[summary + state + alive]}`
- `GET /api/events` — Server-Sent Events stream (`event: board` with `changed_keys`)
- `GET /api/sessions/<tool>/<id>` — full workflow (turns, steps,
  subagents, conclusions) plus `state`, `alive`, `liveness`, `control`
  (including `can_interrupt`, `can_stop`, `can_approve`, `approval_text`);
  also marks the session seen
- `GET /api/sessions/<tool>/<id>/pane` — live tmux pane text snapshot
- `POST /api/sessions/<tool>/<id>/seen` — mark seen
- `POST /api/sessions/<tool>/<id>/collapse` — collapse to history
- `POST /api/sessions/<tool>/<id>/pin` — pin back to canvas
- `POST /api/sessions/<tool>/<id>/meta` — body `{"title", "note", "tags"}`
- `POST /api/sessions/<tool>/<id>/send` — body `{"prompt": "..."}`; chat
  control (see below)
- `POST /api/sessions/<tool>/<id>/approve` — body `{"choice": "accept"|"reject"|"y"|"n"}`
- `POST /api/sessions/<tool>/<id>/interrupt` — body `{"key": "ctrl_c"|"esc"}`
- `POST /api/sessions/<tool>/<id>/stop` — close tmux pane or terminate resume process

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
`sessionboard/{control,remote,projects,launcher}.py` and friends,
`sessionboard/parsers/{claude,codex,kimi}.py`,
`sessionboard/static/index.html`, `tests/`.

## Known limits

- New sessions: launching Kimi Code was verified end to end on Linux (local
  and over an SSH hub), including the trust dialog and the typed first
  prompt. Claude Code and Codex launching is covered by tests only. Their
  `-- <prompt>` argument form and their trust-dialog wording are unverified
  against real binaries, and so is matching a session to its tmux pane on
  macOS. If that matching fails, the earliest new session in the directory
  is used.
- Prototype: parsing is schema-tolerant but best-effort; exotic or future
  log formats degrade to `other` events rather than failing.
- Claude sidechain (Task subagent) attribution uses parentUuid chains;
  heavily interleaved subagents may attach to the most recent Task call.
- Liveness matching by cwd can misattribute when several live sessions of
  the same tool share one directory (most recently updated wins).
- Plain HTTP (see security notes above); no TLS.
- Summaries use a 64 KB tail read; a single event line larger than that is
  skipped.
