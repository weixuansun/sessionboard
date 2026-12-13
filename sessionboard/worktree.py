"""Git worktree helpers for isolating parallel agent sessions in one repo.

Pure Python standard library (zero runtime dependencies):
* Reading git repo / linked-worktree metadata (git_info) parses .git and
  HEAD files directly — microseconds, zero subprocesses on the poll path.
* Creating / removing worktrees uses `git` with argv lists (no shell=True),
  strictly validating branch names and paths.
"""

from __future__ import annotations

import os
import re
import secrets
import shutil
import subprocess

# Safe git branch names: letters, digits, /, -, _, . (no .., no leading -,
# no leading/trailing / or ., no .lock suffix, no control chars or spaces).
BRANCH_CHARS_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,99}$")


class WorktreeError(Exception):
    """User-facing, secret-free git worktree error."""


def _default_runner(argv, timeout=20):
    return subprocess.run(argv, capture_output=True, text=True,
                          timeout=timeout)


def _norm(path: str) -> str:
    return os.path.realpath(os.path.expanduser(path))


def _read_head_branch(git_dir: str):
    """Return branch name from <git_dir>/HEAD, or short commit hash, or None."""
    try:
        with open(os.path.join(git_dir, "HEAD"), "r", encoding="utf-8",
                  errors="replace") as f:
            line = f.readline().strip()
    except OSError:
        return None
    if not line:
        return None
    if line.startswith("ref:"):
        ref = line[4:].strip()
        if ref.startswith("refs/heads/"):
            return ref[len("refs/heads/"):]
        return ref
    return line[:8]


def _resolve_git_entry(dot_git: str):
    """Given path to a `.git` dir or file, return
    (git_dir, main_root, is_worktree) or (None, None, False)."""
    if os.path.isdir(dot_git):
        return dot_git, os.path.dirname(dot_git), False
    if not os.path.isfile(dot_git):
        return None, None, False
    try:
        with open(dot_git, "r", encoding="utf-8", errors="replace") as f:
            first = f.readline().strip()
    except OSError:
        return None, None, False
    if not first.startswith("gitdir:"):
        return None, None, False
    raw = first[len("gitdir:"):].strip()
    if not raw:
        return None, None, False
    base = os.path.dirname(dot_git)
    git_dir = raw if os.path.isabs(raw) else os.path.join(base, raw)
    git_dir = os.path.realpath(git_dir)
    # Linked worktree gitdir is <main_git_dir>/worktrees/<name>, and has a
    # `commondir` file pointing to <main_git_dir> (usually "../..").
    common = None
    try:
        with open(os.path.join(git_dir, "commondir"), "r",
                  encoding="utf-8", errors="replace") as f:
            rel = f.readline().strip()
        if rel:
            common = rel if os.path.isabs(rel) else os.path.join(git_dir, rel)
            common = os.path.realpath(common)
    except OSError:
        pass
    if common and os.path.basename(common) == ".git":
        main_root = os.path.dirname(common)
        return git_dir, main_root, True
    # Fallback: check .../worktrees/<name> structure
    parent = os.path.dirname(git_dir)
    if os.path.basename(parent) == "worktrees":
        main_git = os.path.dirname(parent)
        if os.path.basename(main_git) == ".git":
            return git_dir, os.path.dirname(main_git), True
    # Submodule or custom gitfile (not a linked worktree)
    return git_dir, os.path.dirname(dot_git), False


def git_info(path: str, home: str | None = None) -> dict:
    """Fast filesystem-only git/worktree inspection for a directory.

    Returns:
      {
        "is_git": bool,
        "root": str | None,        # this work tree's top-level dir
        "main_root": str | None,   # primary repo dir (== root if not worktree)
        "branch": str | None,      # current branch name (or detached sha)
        "is_worktree": bool,       # True if linked git worktree
      }
    """
    empty = {"is_git": False, "root": None, "main_root": None,
             "branch": None, "is_worktree": False}
    if not path or not isinstance(path, str):
        return empty
    try:
        cur = _norm(path)
    except OSError:
        return empty
    if not os.path.isdir(cur):
        return empty
    home_real = _norm(home or "~")
    for _ in range(64):
        if cur in (os.path.sep, home_real):
            break
        dot_git = os.path.join(cur, ".git")
        if os.path.exists(dot_git):
            git_dir, main_root, is_wt = _resolve_git_entry(dot_git)
            if git_dir:
                return {
                    "is_git": True,
                    "root": cur,
                    "main_root": main_root or cur,
                    "branch": _read_head_branch(git_dir),
                    "is_worktree": is_wt,
                }
        parent = os.path.dirname(cur)
        if parent == cur:
            break
        cur = parent
    return empty


def validate_branch(branch: str) -> tuple[str | None, str | None]:
    """Return (cleaned_branch, None) or (None, error)."""
    if not isinstance(branch, str) or not branch.strip():
        return None, "分支名不能为空"
    b = branch.strip()
    if not BRANCH_CHARS_RE.match(b):
        return None, "分支名只允许字母、数字、/、-、_、. 且必须以字母或数字开头"
    if ".." in b or "//" in b or b.endswith(("/", ".", ".lock")) or \
            "@{" in b:
        return None, "分支名格式不合法"
    parts = b.split("/")
    if any(not p or p.startswith(".") or p.endswith(".lock") for p in parts):
        return None, "分支名格式不合法"
    return b, None


def slugify(text: str, max_len: int = 36) -> str:
    s = re.sub(r"[^A-Za-z0-9._-]+", "-", (text or "").strip()).strip("-.")
    return (s or "wt")[:max_len]


def default_worktrees_root(state_dir: str | None = None) -> str:
    base = os.path.expanduser(state_dir or "~/.sessionboard")
    return os.path.join(base, "worktrees")


def create_worktree(repo_path: str, tool: str = "agent", branch: str | None = None,
                    base_dir: str | None = None, runner=None, which=None) -> dict:
    """Create a linked git worktree + new branch for an isolated session.

    Returns {"path": wt_path, "branch": branch, "main_root": main_root}.
    Raises WorktreeError on failure.
    """
    run = runner or _default_runner
    git_bin = (which or shutil.which)("git")
    if not git_bin:
        raise WorktreeError("找不到 git 命令，无法创建 worktree")
    info = git_info(repo_path)
    if not info["is_git"] or not info["main_root"]:
        raise WorktreeError("该目录不是 Git 仓库，无法创建 worktree")
    main_root = info["main_root"]

    if branch and branch.strip():
        cleaned, err = validate_branch(branch)
        if err:
            raise WorktreeError(err)
        branch_name = cleaned
    else:
        branch_name = f"sb/{slugify(tool, 12)}-{secrets.token_hex(3)}"

    wt_root = os.path.expanduser(base_dir or default_worktrees_root())
    try:
        os.makedirs(wt_root, mode=0o755, exist_ok=True)
    except OSError as e:
        raise WorktreeError(f"创建 worktree 目录失败：{e.strerror or e}")

    repo_slug = slugify(os.path.basename(main_root.rstrip("/")), 24)
    branch_slug = slugify(branch_name.replace("/", "-"), 28)
    wt_path = os.path.join(wt_root, f"{repo_slug}-{branch_slug}")
    if os.path.exists(wt_path):
        wt_path = f"{wt_path}-{secrets.token_hex(2)}"

    try:
        res = run([git_bin, "-C", main_root, "worktree", "add",
                   "-b", branch_name, wt_path])
    except (OSError, subprocess.SubprocessError) as e:
        raise WorktreeError(f"git worktree 创建失败：{e}")
    if getattr(res, "returncode", 1) != 0:
        err_lines = (getattr(res, "stderr", "") or "").strip().splitlines()
        msg = err_lines[-1][:200] if err_lines else "未知错误"
        raise WorktreeError(f"git worktree 创建失败：{msg}")

    real_wt = os.path.realpath(wt_path)
    return {"path": real_wt, "branch": branch_name, "main_root": main_root}


def remove_worktree(wt_path: str, force: bool = False,
                    runner=None, which=None) -> dict:
    """Remove a linked git worktree safely."""
    run = runner or _default_runner
    git_bin = (which or shutil.which)("git")
    if not git_bin:
        raise WorktreeError("找不到 git 命令")
    info = git_info(wt_path)
    if not info["is_worktree"] or not info["main_root"] or not info["root"]:
        raise WorktreeError("目标目录不是 linked git worktree")
    argv = [git_bin, "-C", info["main_root"], "worktree", "remove"]
    if force:
        argv.append("--force")
    argv.append(info["root"])
    try:
        res = run(argv)
    except (OSError, subprocess.SubprocessError) as e:
        raise WorktreeError(f"移除 worktree 失败：{e}")
    if getattr(res, "returncode", 1) != 0:
        err_lines = (getattr(res, "stderr", "") or "").strip().splitlines()
        msg = err_lines[-1][:200] if err_lines else "未知错误"
        raise WorktreeError(f"移除 worktree 失败：{msg}")
    return {"ok": True, "removed": info["root"], "main_root": info["main_root"]}
