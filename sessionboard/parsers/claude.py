"""Claude Code session logs: <root>/<project-slug>/<session-id>.jsonl

Each line is a JSON object like:
    {"type": "user"|"assistant"|"system"|"summary",
     "message": {"role": ..., "content": str | [blocks]},
     "timestamp": "2026-12-12T10:00:00.123Z", "cwd": ..., "sessionId": ...,
     "uuid": ..., "parentUuid": ..., "isSidechain": bool}

Content blocks: {"type":"text"}, {"type":"tool_use","id","name","input"},
{"type":"tool_result","tool_use_id","content"}.  User lines whose content
is a list of tool_result blocks are tool results, not prompts.  Subagent
(Task tool) work shows up as a Task tool_use plus sidechain entries
(isSidechain=true) linked back via parentUuid.
"""

from __future__ import annotations

import os
from datetime import datetime, timezone

from ..models import Session, Step, Subagent, Turn, step_kind, step_label, \
    truncate
from . import iter_json_lines, head_json_lines, tail_json_lines, \
    file_mtime_ms


def discover(root):
    root = os.path.expanduser(root)
    if not os.path.isdir(root):
        return
    for slug in sorted(os.listdir(root)):
        d = os.path.join(root, slug)
        if not os.path.isdir(d):
            continue
        for name in sorted(os.listdir(d)):
            if name.endswith(".jsonl"):
                yield os.path.join(d, name)


def _ts_ms(entry) -> int:
    ts = entry.get("timestamp")
    if not ts:
        return 0
    try:
        dt = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return int(dt.timestamp() * 1000)
    except ValueError:
        return 0


def _blocks(entry):
    msg = entry.get("message") or {}
    content = msg.get("content")
    if isinstance(content, str):
        return [{"type": "text", "text": content}] if content else []
    if isinstance(content, list):
        return [b for b in content if isinstance(b, dict)]
    return []


def _prompt_text(entry):
    """Text of a real user prompt, or None for tool-result user lines."""
    if entry.get("type") != "user":
        return None
    texts = []
    for b in _blocks(entry):
        if b.get("type") == "text":
            texts.append(b.get("text") or "")
        elif b.get("type") == "tool_result":
            return None
    text = "\n".join(t for t in texts if t).strip()
    # Skip injected system reminders masquerading as user text.
    if not text or text.startswith("<system-reminder>"):
        return None
    return text


def _last_event(entries):
    """Reduce a stream of entries to (ts, kind, action)."""
    ts = kind = action = None
    for e in entries:
        e_ts = _ts_ms(e)
        etype = e.get("type")
        if "permission" in str(etype):
            ts, kind, action = e_ts or ts, "permission_request", \
                "waiting for approval"
            continue
        if etype == "user":
            if _prompt_text(e):
                ts, kind, action = e_ts or ts, "user_prompt", "user prompt"
            for b in _blocks(e):
                if b.get("type") == "tool_result":
                    ts, kind, action = e_ts or ts, "tool_result", \
                        "tool result"
        elif etype == "assistant":
            for b in _blocks(e):
                if b.get("type") == "tool_use":
                    ts = e_ts or ts
                    kind = "tool_call"
                    action = step_label(b.get("name"), b.get("input"))
                elif b.get("type") == "text" and (b.get("text") or "").strip():
                    ts, kind, action = e_ts or ts, "assistant_turn_end", \
                        "assistant replied"
        if e_ts and ts is None:
            ts = e_ts
    return ts or 0, kind or "other", action or ""


def parse_summary(path) -> Session:
    sid = os.path.splitext(os.path.basename(path))[0]
    s = Session(id=sid, tool="claude", cwd="", path=path)
    got_prompt = False
    for e in head_json_lines(path):
        if not s.cwd and e.get("cwd"):
            s.cwd = e["cwd"]
        if e.get("sessionId"):
            s.id = str(e["sessionId"])
        ts = _ts_ms(e)
        if ts and not s.started_at:
            s.started_at = ts
        if not got_prompt:
            text = _prompt_text(e)
            if text:
                s.first_prompt = text
                got_prompt = True
        if s.cwd and got_prompt and s.started_at:
            break
    ts, kind, action = _last_event(tail_json_lines(path))
    s.updated_at = ts or file_mtime_ms(path)
    s.last_event_kind = kind
    s.last_action = action
    if not s.started_at:
        s.started_at = s.updated_at
    return s


def parse_full(path) -> Session:
    s = parse_summary(path)
    entries = list(iter_json_lines(path))
    by_uuid = {e.get("uuid"): e for e in entries if e.get("uuid")}

    main = [e for e in entries if not e.get("isSidechain")]
    side = [e for e in entries if e.get("isSidechain")]

    turns = []
    turn = None
    sub_by_task = {}   # Task tool_use id -> Subagent
    last_sub = None    # most recent subagent (fallback parent)

    def ensure_turn(ts):
        nonlocal turn
        if turn is None:
            turn = Turn(index=len(turns), prompt="(continued)", started_at=ts)
            turns.append(turn)
        return turn

    for e in main:
        ts = _ts_ms(e)
        prompt = _prompt_text(e)
        if prompt is not None:
            turn = Turn(index=len(turns), prompt=prompt, started_at=ts)
            turns.append(turn)
            last_sub = None
            continue
        if e.get("type") != "assistant":
            continue
        t = ensure_turn(ts)
        for b in _blocks(e):
            if b.get("type") == "tool_use":
                name = b.get("name") or ""
                args = b.get("input") or {}
                st = Step(kind=step_kind(name, args),
                          label=step_label(name, args),
                          detail=truncate(str(args.get("command") or
                                              args.get("path") or
                                              args.get("file_path") or ""),
                                          300),
                          ts=ts)
                if st.kind == "subagent":
                    sub = Subagent(
                        id=str(b.get("id") or f"task-{len(sub_by_task)}"),
                        label=truncate(args.get("description") or
                                       args.get("prompt") or "subagent", 120))
                    sub_by_task[sub.id] = sub
                    t.subagents.append(sub)
                    st.subagent_id = sub.id
                    last_sub = sub
                t.steps.append(st)
                t.conclusion = ""
            elif b.get("type") == "text":
                txt = (b.get("text") or "").strip()
                if txt:
                    t.conclusion = (t.conclusion + "\n" + txt).strip()

    # Attach sidechain work to the subagent whose Task call spawned it.
    def owner(e):
        seen = set()
        cur = e
        while cur is not None:
            pu = cur.get("parentUuid")
            if not pu or pu in seen:
                return None
            seen.add(pu)
            parent = by_uuid.get(pu)
            if parent is None:
                return None
            if not parent.get("isSidechain"):
                for b in _blocks(parent):
                    if b.get("type") == "tool_use" and \
                            str(b.get("id")) in sub_by_task:
                        return sub_by_task[str(b.get("id"))]
                return None
            cur = parent
        return None

    for e in side:
        if e.get("type") != "assistant":
            continue
        sub = owner(e) or last_sub
        if sub is None:
            continue
        ts = _ts_ms(e)
        for b in _blocks(e):
            if b.get("type") == "tool_use":
                name = b.get("name") or ""
                args = b.get("input") or {}
                sub.steps.append(Step(kind=step_kind(name, args),
                                      label=step_label(name, args), ts=ts))
                sub.conclusion = ""
            elif b.get("type") == "text":
                txt = (b.get("text") or "").strip()
                if txt:
                    sub.conclusion = (sub.conclusion + "\n" + txt).strip()

    s.turns = turns
    return s
