"""Normalised data model shared by all tool parsers.

All timestamps are integer milliseconds since the Unix epoch.
Everything is plain dicts at the API boundary; these dataclasses just keep
the construction sites tidy and provide .to_dict().
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from typing import Optional

CONCLUSION_MAX = 1500

# A Bash/shell step is classified as "test" when the command mentions one of
# these well-known test runners.
TEST_RE = re.compile(
    r"(pytest|npm\s+test|go\s+test|cargo\s+test|jest|vitest|unittest)"
)

TOOL_KINDS = {
    "read": "read",
    "readmediafile": "read",
    "edit": "edit",
    "multiedit": "edit",
    "strreplace": "edit",
    "write": "write",
    "grep": "search",
    "glob": "search",
    "search": "search",
    "task": "subagent",
    "agent": "subagent",
    "webfetch": "web",
    "websearch": "web",
    "fetchurl": "web",
    "todowrite": "todo",
    "todolist": "todo",
}


def truncate(text: str, limit: int) -> str:
    text = (text or "").strip()
    if len(text) <= limit:
        return text
    return text[: limit - 1].rstrip() + "…"


def step_kind(tool_name: str, args: Optional[dict] = None) -> str:
    """Map a tool name (Claude/Codex/Kimi) to a normalised step kind."""
    n = (tool_name or "").strip().lower()
    if n in ("bash", "shell", "local_shell_call"):
        cmd = ""
        if args:
            raw = args.get("command") or args.get("cmd") or ""
            if isinstance(raw, list):
                raw = " ".join(str(c) for c in raw)
            cmd = str(raw)
        return "test" if TEST_RE.search(cmd) else "bash"
    return TOOL_KINDS.get(n, "other")


def step_label(tool_name: str, args: Optional[dict] = None) -> str:
    """Short human label for a step, e.g. 'Edit server.py' / 'Bash: pytest'."""
    args = args or {}
    n = (tool_name or "").strip()
    low = n.lower()
    if low in ("read", "edit", "write", "multiedit", "readmediafile"):
        path = args.get("path") or args.get("file_path") or ""
        base = os.path.basename(str(path)) if path else ""
        return f"{n} {base}".strip()
    if low in ("bash", "shell", "local_shell_call"):
        raw = args.get("command") or args.get("cmd") or ""
        if isinstance(raw, list):
            raw = " ".join(str(c) for c in raw)
        cmd = truncate(str(raw).replace("\n", " "), 60)
        kind = step_kind(n, args)
        return f"{'Test' if kind == 'test' else 'Bash'}: {cmd}"
    if low in ("grep", "glob", "search"):
        pat = args.get("pattern") or args.get("query") or ""
        return truncate(f"{n}: {pat}", 60)
    if low in ("task", "agent"):
        desc = args.get("description") or args.get("prompt") or ""
        return truncate(f"Subagent: {desc}", 60)
    if low in ("webfetch", "fetchurl", "websearch"):
        tgt = args.get("url") or args.get("query") or ""
        return truncate(f"{n}: {tgt}", 60)
    if low in ("todowrite", "todolist"):
        return "Todos"
    return n or "step"


@dataclass
class Step:
    kind: str  # read|edit|write|bash|test|search|subagent|web|todo|other
    label: str
    detail: str = ""
    ts: int = 0
    subagent_id: Optional[str] = None

    def to_dict(self) -> dict:
        d = {"kind": self.kind, "label": self.label, "detail": self.detail,
             "ts": self.ts}
        if self.subagent_id:
            d["subagent_id"] = self.subagent_id
        return d


@dataclass
class Subagent:
    id: str
    label: str
    steps: list = field(default_factory=list)  # list[Step]
    conclusion: str = ""

    def to_dict(self) -> dict:
        return {"id": self.id, "label": self.label,
                "steps": [s.to_dict() for s in self.steps],
                "conclusion": self.conclusion}


@dataclass
class Turn:
    index: int
    prompt: str
    started_at: int = 0
    steps: list = field(default_factory=list)        # list[Step]
    subagents: list = field(default_factory=list)    # list[Subagent]
    conclusion: str = ""

    def to_dict(self) -> dict:
        return {"index": self.index, "prompt": self.prompt,
                "started_at": self.started_at,
                "steps": [s.to_dict() for s in self.steps],
                "subagents": [a.to_dict() for a in self.subagents],
                "conclusion": truncate(self.conclusion, CONCLUSION_MAX)}


@dataclass
class Session:
    id: str
    tool: str            # claude | codex | kimi
    cwd: str
    path: str            # log file path (claude/codex) or session dir (kimi)
    first_prompt: str = ""
    started_at: int = 0
    updated_at: int = 0
    last_action: str = ""
    # assistant_turn_end | permission_request | tool_call | tool_result |
    # user_prompt | other
    last_event_kind: str = "other"
    turns: list = field(default_factory=list)  # list[Turn], parse_full only

    @property
    def project(self) -> str:
        base = os.path.basename((self.cwd or "").rstrip("/"))
        return base or self.cwd or "?"

    def summary_dict(self) -> dict:
        return {"id": self.id, "tool": self.tool, "cwd": self.cwd,
                "project": self.project, "path": self.path,
                "first_prompt": truncate(self.first_prompt, 200),
                "started_at": self.started_at, "updated_at": self.updated_at,
                "last_action": self.last_action,
                "last_event_kind": self.last_event_kind}

    def full_dict(self) -> dict:
        d = self.summary_dict()
        d["turns"] = [t.to_dict() for t in self.turns]
        return d
