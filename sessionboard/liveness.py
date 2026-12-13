"""Process liveness: which agent CLI sessions have a live process?

Strategy (Linux first, macOS fallback):
  * Linux: scan /proc directly -- read /proc/<pid>/cmdline and
    /proc/<pid>/cwd.  No subprocess spawning; cheap even on GPU boxes with
    thousands of processes (results cached ~2s).
  * macOS / fallback: `ps -eo pid,command` plus
    `lsof -a -p <pid> -d cwd -Fn` for the working directory.

A process counts as an agent CLI when its argv[0] basename starts with one
of the known binary names (claude / codex / kimi / kimi-code).  The
dashboard itself (and anything whose argv0 does not match, like
`python3 -m sessionboard` or a stray grep) is naturally excluded.

Matching a process to a session:
  1. session id appearing in the command line (e.g. `--resume <id>`,
     `-r <id>`, `-S <id>`) -- exact, wins first;
  2. else cwd == session cwd; when several sessions share a cwd and there
     are fewer processes than sessions, the most recently updated sessions
     win.  A process maps to at most one session.

Everything is injectable (ps_provider / cwd_resolver) so tests never touch
the real process table.
"""

from __future__ import annotations

import os
import platform
import subprocess
import time
from dataclasses import dataclass
from typing import Callable, Optional

TOOL_NAMES = {"claude": "claude", "codex": "codex",
              "kimi": "kimi", "kimi-code": "kimi"}

# interpreter argv0s: the real tool is the next argument
# (e.g. "node /usr/local/bin/claude")
_INTERPRETERS = ("node", "python", "python3")

CACHE_TTL_S = 2.0


@dataclass
class Proc:
    pid: int
    tool: str
    cmdline: str
    cwd: Optional[str] = None


def _tool_for_argv0(argv0: str) -> Optional[str]:
    name = os.path.basename(argv0).lower()
    for prefix, tool in TOOL_NAMES.items():
        if name.startswith(prefix):
            return tool
    return None


def _tool_for_cmdline(cmdline: str) -> Optional[str]:
    """Tool for a full command line, unwrapping interpreter launches
    like `node /usr/local/bin/claude`."""
    parts = cmdline.split()
    if not parts:
        return None
    tool = _tool_for_argv0(parts[0])
    if tool:
        return tool
    if os.path.basename(parts[0]).lower() in _INTERPRETERS and \
            len(parts) > 1:
        return _tool_for_argv0(parts[1])
    return None


class ProcessSource:
    """Process table access (Linux /proc or ps/lsof on macOS/BSD)."""

    def scan(self):
        """[(pid, cmdline)] for all processes."""
        raise NotImplementedError

    def cwd_of(self, pid):
        raise NotImplementedError

    def ppid_of(self, pid):
        raise NotImplementedError


class LinuxProcSource(ProcessSource):
    """Reads /proc directly; no subprocess spawning."""

    def scan(self):
        out = []
        for entry in os.listdir("/proc"):
            if not entry.isdigit():
                continue
            try:
                with open(f"/proc/{entry}/cmdline", "rb") as f:
                    raw = f.read()
            except OSError:
                continue
            if not raw:
                continue
            argv = [a.decode("utf-8", "replace")
                    for a in raw.split(b"\0") if a]
            if argv:
                out.append((int(entry), " ".join(argv)))
        return out

    def cwd_of(self, pid):
        try:
            return os.readlink(f"/proc/{pid}/cwd")
        except OSError:
            return None

    def ppid_of(self, pid):
        try:
            with open(f"/proc/{pid}/stat", "r", encoding="utf-8",
                      errors="replace") as f:
                data = f.read()
            rparen = data.rfind(")")
            parts = data[rparen + 2:].split()
            return int(parts[1])
        except (OSError, ValueError, IndexError):
            return None


class PsSource(ProcessSource):
    """macOS / BSD: ps for the process list + parents, lsof for cwd."""

    def __init__(self, runner=None):
        # runner(argv) -> object with .stdout; injectable for tests
        self._runner = runner or (
            lambda argv: subprocess.run(argv, capture_output=True,
                                        text=True, timeout=10))
        self._ppid_map = {}
        self._map_at = 0.0

    def scan(self):
        out = []
        ppids = {}
        try:
            res = self._runner(["ps", "-axo", "pid=,ppid=,command="])
        except (OSError, subprocess.SubprocessError):
            return out
        for line in res.stdout.splitlines():
            parts = line.strip().split(None, 2)
            if len(parts) < 3:
                continue
            try:
                pid, ppid = int(parts[0]), int(parts[1])
            except ValueError:
                continue
            ppids[pid] = ppid
            out.append((pid, parts[2]))
        self._ppid_map = ppids
        self._map_at = time.monotonic()
        return out

    def ppid_of(self, pid):
        if time.monotonic() - self._map_at > 30 or pid not in self._ppid_map:
            self.scan()                     # refresh the parent map
        return self._ppid_map.get(pid)

    def cwd_of(self, pid):
        try:
            res = self._runner(
                ["lsof", "-a", "-p", str(pid), "-d", "cwd", "-Fn"])
        except (OSError, subprocess.SubprocessError):
            return None
        for line in res.stdout.splitlines():
            if line.startswith("n") and len(line) > 1:
                return line[1:]
        return None


def default_source():
    if platform.system() == "Linux" and os.path.isdir("/proc"):
        return LinuxProcSource()
    return PsSource()


class Liveness:
    """Finds live agent processes and matches them to sessions."""

    def __init__(self,
                 ps_provider: Optional[Callable] = None,
                 cwd_resolver: Optional[Callable] = None,
                 source: Optional[ProcessSource] = None,
                 cache_ttl: float = CACHE_TTL_S,
                 enabled: bool = True):
        self.enabled = enabled
        self._cache_ttl = cache_ttl
        self._cache_at = 0.0
        self._cache: list = []
        if source is not None:
            self._ps = source.scan
            self._cwd = source.cwd_of
        elif ps_provider is not None:
            self._ps = ps_provider
            self._cwd = cwd_resolver or default_source().cwd_of
        else:
            src = default_source()
            self._ps = src.scan
            self._cwd = src.cwd_of

    def processes(self) -> list:
        """All live agent CLI processes (cached for ~cache_ttl seconds)."""
        if not self.enabled:
            return []
        now = time.monotonic()
        if now - self._cache_at < self._cache_ttl:
            return list(self._cache)
        self_pid = os.getpid()
        procs = []
        for pid, cmdline in self._ps():
            if pid == self_pid:
                continue
            tool = _tool_for_cmdline(cmdline)
            if not tool:
                continue
            procs.append(Proc(pid=pid, tool=tool, cmdline=cmdline,
                              cwd=self._cwd(pid)))
        self._cache = procs
        self._cache_at = now
        return list(procs)

    def process_map(self, sessions) -> dict:
        """Map (tool, session_id) -> Proc for sessions with a live process.

        sessions: iterable of objects/dicts with .tool/.id/.cwd/.updated_at.
        """
        def get(s, k):
            return s.get(k) if isinstance(s, dict) else getattr(s, k)

        procs = self.processes()
        alive = {}
        unmatched_procs = []

        # Pass 1: exact match on session id in the command line.
        by_tool = {}
        for s in sessions:
            by_tool.setdefault(get(s, "tool"), []).append(s)
        for p in procs:
            hit = None
            for s in by_tool.get(p.tool, []):
                sid = str(get(s, "id"))
                if sid and sid in p.cmdline:
                    hit = s
                    break
            if hit is not None:
                alive[(p.tool, str(get(hit, "id")))] = p
            else:
                unmatched_procs.append(p)

        # Pass 2: cwd match, most recently updated session first.
        for p in unmatched_procs:
            if not p.cwd:
                continue
            candidates = [s for s in by_tool.get(p.tool, [])
                          if (p.tool, str(get(s, "id"))) not in alive
                          and get(s, "cwd") == p.cwd]
            if not candidates:
                continue
            best = max(candidates, key=lambda s: get(s, "updated_at") or 0)
            alive[(p.tool, str(get(best, "id")))] = p
        return alive

    def alive_ids(self, sessions) -> set:
        """Return the set of (tool, session_id) with a live process."""
        return set(self.process_map(sessions))
