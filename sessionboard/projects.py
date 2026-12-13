"""Projects: sessions grouped by working directory.

A project is a directory on one host.  Projects come from two places:

* saved entries in <state dir>/projects.json ({"name", "path", "host"}),
  created from the UI ("新建 Project") -- an empty project shows even
  before it has any session;
* auto-discovery: every session's cwd is mapped to a project root.

Mapping a session cwd to its project root (project_root_for):
  1. the deepest SAVED project that contains the cwd;
  2. else the enclosing git work tree (nearest parent with a .git entry,
     never the home directory or / itself);
  3. else the normalised cwd.
A session without a cwd belongs to no project (UI: "其他/未归类").

Path validation for new projects (validate_path) is strict: the path
must be absolute (a leading ~ is expanded), may not contain NUL bytes or
".." segments, may not be / itself, and must be (or, with create=True,
become) a directory.  The stored path is the realpath.
"""

from __future__ import annotations

import json
import os
import tempfile
import threading

from . import worktree as worktree_mod

MAX_PATH_CHARS = 1024
MAX_NAME_CHARS = 80


def _norm(path):
    return os.path.realpath(os.path.expanduser(path))


def validate_path(path, create=False, mkdirs=None):
    """Return (realpath, None) or (None, error message).  With create=True
    a missing directory is created (mkdir -p, 0755)."""
    if not isinstance(path, str) or not path.strip():
        return None, "请填写目录路径"
    path = path.strip()
    if len(path) > MAX_PATH_CHARS:
        return None, "路径太长"
    if "\x00" in path or "\n" in path or "\r" in path:
        return None, "路径包含非法字符"
    expanded = os.path.expanduser(path)
    if not os.path.isabs(expanded):
        return None, "请使用绝对路径（以 / 或 ~ 开头）"
    if ".." in expanded.replace("\\", "/").split("/"):
        return None, "路径不能包含 .."
    real = os.path.realpath(expanded)
    if real == os.path.sep:
        return None, "不能把根目录 / 作为 project"
    if os.path.exists(real):
        if not os.path.isdir(real):
            return None, f"不是目录：{real}"
        return real, None
    if not create:
        return None, f"目录不存在：{real}（可勾选“创建目录”）"
    try:
        (mkdirs or os.makedirs)(real, mode=0o755, exist_ok=True)
    except OSError as e:
        return None, f"创建目录失败：{e.strerror or e}"
    if not os.path.isdir(real):
        return None, f"创建目录失败：{real}"
    return real, None


def clean_name(name, path):
    if isinstance(name, str) and name.strip():
        return " ".join(name.split())[:MAX_NAME_CHARS]
    return os.path.basename(path.rstrip("/")) or path


class ProjectStore:
    """Saved projects of THIS machine (host is always "local" here; a hub
    asks each remote for its own list)."""

    def __init__(self, path):
        self.path = os.path.expanduser(path)
        self._lock = threading.Lock()
        self._items = []
        self._load()

    def _load(self):
        try:
            with open(self.path, encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, ValueError):
            return
        items = data.get("projects") if isinstance(data, dict) else None
        if not isinstance(items, list):
            return
        out = []
        for e in items:
            if isinstance(e, dict) and isinstance(e.get("path"), str) and \
                    e["path"].startswith("/"):
                out.append({"name": clean_name(e.get("name"), e["path"]),
                            "path": e["path"], "host": "local",
                            "created_at": e.get("created_at")})
        self._items = out

    def _save(self):
        d = os.path.dirname(self.path)
        if d:
            os.makedirs(d, mode=0o700, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=d or ".", prefix=".projects-",
                                   suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump({"projects": self._items}, f, ensure_ascii=False,
                          indent=1)
            os.replace(tmp, self.path)
        except OSError:
            try:
                os.unlink(tmp)
            except OSError:
                pass

    def list(self):
        with self._lock:
            return [dict(e) for e in self._items]

    def paths(self):
        with self._lock:
            return [e["path"] for e in self._items]

    def get(self, path):
        with self._lock:
            for e in self._items:
                if e["path"] == path:
                    return dict(e)
        return None

    def add(self, path, name=None, now_ms=None):
        """Add (or rename) a saved project.  path must already be
        validated (realpath)."""
        with self._lock:
            for e in self._items:
                if e["path"] == path:
                    if name:
                        e["name"] = clean_name(name, path)
                        self._save()
                    return dict(e)
            e = {"name": clean_name(name, path), "path": path,
                 "host": "local", "created_at": now_ms}
            self._items.append(e)
            self._save()
            return dict(e)

    def remove(self, path):
        with self._lock:
            n = len(self._items)
            self._items = [e for e in self._items if e["path"] != path]
            if len(self._items) != n:
                self._save()
                return True
        return False


class ProjectMapper:
    """cwd -> project root, with a small cache for the git lookup."""

    def __init__(self, store=None, home=None, isdir=None, exists=None):
        self.store = store
        self.home = _norm(home or "~")
        self._isdir = isdir or os.path.isdir
        self._exists = exists or os.path.exists
        self._git_cache = {}

    def _git_root(self, path):
        hit = self._git_cache.get(path)
        if hit is not None or path in self._git_cache:
            return hit
        found = None
        cur = path
        for _ in range(64):
            if cur in (os.path.sep, self.home):
                break
            dot_git = os.path.join(cur, ".git")
            if self._exists(dot_git):
                # If this is a linked git worktree (.git file pointing to
                # <main>/.git/worktrees/<name>), map it back to main_root so
                # parallel worktree sessions group under the same Project!
                _, main_root, is_wt = worktree_mod._resolve_git_entry(dot_git)
                found = main_root if (is_wt and main_root) else cur
                break
            parent = os.path.dirname(cur)
            if parent == cur:
                break
            cur = parent
        if len(self._git_cache) > 4096:
            self._git_cache.clear()
        self._git_cache[path] = found
        return found

    def root_for(self, cwd):
        if not cwd or not isinstance(cwd, str):
            return None
        path = _norm(cwd) if cwd.startswith(("/", "~")) else None
        if not path:
            return None
        best = None
        for p in (self.store.paths() if self.store else []):
            if path == p or path.startswith(p.rstrip("/") + "/"):
                if best is None or len(p) > len(best):
                    best = p
        if best:
            return best
        if self._isdir(path):
            g = self._git_root(path)
            if g:
                # Re-check saved projects against the resolved main repo root
                # (e.g. a worktree stored under ~/.sessionboard/worktrees/
                # belonging to a saved project).
                for p in (self.store.paths() if self.store else []):
                    if g == p or g.startswith(p.rstrip("/") + "/"):
                        if best is None or len(p) > len(best):
                            best = p
                return best or g
        return path


def build_projects(sessions, store, host="local", exists=None):
    """Project list for one host: saved entries + roots discovered from
    sessions (dicts carrying project_path/state/updated_at)."""
    exists = exists or os.path.isdir
    by_path = {}

    def _mk_entry(p, name, saved, latest):
        ex = bool(exists(p))
        gi = worktree_mod.git_info(p) if ex else {"is_git": False, "branch": None}
        return {"host": host, "path": p, "name": name, "saved": saved,
                "exists": ex, "is_git": bool(gi.get("is_git")),
                "git_branch": gi.get("branch"),
                "session_count": 0, "active_count": 0, "latest": latest}

    for e in (store.list() if store else []):
        by_path[e["path"]] = _mk_entry(
            e["path"], e["name"], True, e.get("created_at") or 0)
    for s in sessions:
        p = s.get("project_path")
        if not p:
            continue
        pr = by_path.get(p)
        if pr is None:
            pr = by_path[p] = _mk_entry(
                p, os.path.basename(p.rstrip("/")) or p, False, 0)
        pr["session_count"] += 1
        if s.get("state") != "history" or s.get("pinned"):
            pr["active_count"] += 1
        pr["latest"] = max(pr["latest"] or 0, s.get("updated_at") or 0)
    return sorted(by_path.values(), key=lambda p: -(p["latest"] or 0))
