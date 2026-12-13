"""Kimi Code sessions.

Layout (learned from the real ~/.kimi-code directory):
    <root>/session_index.jsonl
        one JSON object per line: {"sessionId", "sessionDir", "workDir"}
    <sessionDir>/state.json
        {"id", "cwd", "createdAt", "updatedAt", "agents": {...},
         "lastTurnReason": "completed"|"failed"|"cancelled", ...}
        (times are ms epoch)
    <sessionDir>/agents/<agentId>/wire.jsonl
        "main" is the primary agent; "agent-N" are subagents.
        Relevant event types (all carry "time" in ms epoch):
          turn.prompt {input:[{type:"text",text}], origin:{kind:"user"}}
          context.append_loop_event {event:{type:...}} with event types:
            tool.call  {name, args, toolCallId, display:{...}}
            tool.result {toolCallId, result:{output}}
            content.part {part:{type:"text"|"think", text|think}}
          turn.ended {turnId, reason}
          permission.* (other than permission.set_mode) -> approval request
          interaction.request {kind:"approval", request:{action,...}}
            (kimi >= 2.10) -> approval request
          subagent.spawned {subagentId, parentToolCallId, description}
          subagent.completed {subagentId, resultSummary}
          task.started/task.terminated {info:{kind:"process", command, ...}}
"""

from __future__ import annotations

import json
import os

from ..models import Session, Step, Subagent, Turn, step_kind, step_label, \
    truncate
from . import iter_json_lines, head_json_lines, tail_json_lines, \
    file_mtime_ms


def discover(root):
    """Yield session dirs.  Prefers session_index.jsonl; falls back to
    scanning <root>/sessions/*/*/state.json."""
    root = os.path.expanduser(root)
    index = os.path.join(root, "session_index.jsonl")
    seen = set()
    for e in iter_json_lines(index):
        d = e.get("sessionDir")
        if not d:
            continue
        if not os.path.isabs(d):
            d = os.path.join(root, d)
        if not os.path.isdir(d):
            # Stale/moved root (e.g. fixtures checked into a repo):
            # locate the session dir by id under <root>/sessions/*/.
            sid = os.path.basename(d.rstrip("/"))
            base = os.path.join(root, "sessions")
            if os.path.isdir(base):
                for wd in sorted(os.listdir(base)):
                    cand = os.path.join(base, wd, sid)
                    if os.path.isdir(cand):
                        d = cand
                        break
        if os.path.isdir(d) and d not in seen:
            seen.add(d)
            yield d
    base = os.path.join(root, "sessions")
    if os.path.isdir(base):
        for wd in sorted(os.listdir(base)):
            wd_path = os.path.join(base, wd)
            if not os.path.isdir(wd_path):
                continue
            for sid in sorted(os.listdir(wd_path)):
                d = os.path.join(wd_path, sid)
                if d not in seen and \
                        os.path.isfile(os.path.join(d, "state.json")):
                    seen.add(d)
                    yield d


def _read_state(session_dir):
    try:
        with open(os.path.join(session_dir, "state.json"),
                  encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _wire_path(session_dir, agent="main"):
    return os.path.join(session_dir, "agents", agent, "wire.jsonl")


def _prompt_text(e):
    if e.get("type") != "turn.prompt":
        return None
    if (e.get("origin") or {}).get("kind") not in (None, "user"):
        return None
    texts = []
    for part in e.get("input") or []:
        if isinstance(part, dict) and part.get("type") == "text":
            texts.append(part.get("text") or "")
    text = "\n".join(t for t in texts if t).strip()
    if not text or text.startswith("<system-reminder>"):
        return None
    return text


def _time(e):
    try:
        return int(e.get("time") or 0)
    except (TypeError, ValueError):
        return 0


def _classify_event(e):
    """(kind, action) contribution of one wire event, or None."""
    t = e.get("type")
    ts = _time(e)
    if t == "turn.prompt":
        if _prompt_text(e):
            return ts, "user_prompt", "user prompt"
        return None
    if t == "turn.ended":
        reason = e.get("reason") or "completed"
        action = {"completed": "assistant replied",
                  "failed": "turn failed",
                  "cancelled": "turn cancelled"}.get(reason, "turn ended")
        return ts, "assistant_turn_end", action
    if t == "context.append_loop_event":
        ev = e.get("event") or {}
        et = ev.get("type")
        if et == "tool.call":
            return ts, "tool_call", step_label(ev.get("name"),
                                               ev.get("args"))
        if et == "tool.result":
            return ts, "tool_result", "tool result"
        if et == "content.part" and \
                (ev.get("part") or {}).get("type") == "text":
            return ts, "assistant_turn_end", "assistant replied"
        return None
    if t == "task.started":
        info = e.get("info") or {}
        if info.get("kind") == "process":
            cmd = truncate(str(info.get("command") or ""), 60)
            return ts, "tool_call", f"Bash (detached): {cmd}"
        return None
    if isinstance(t, str) and t.startswith("permission.") and \
            t != "permission.set_mode":
        return ts, "permission_request", "waiting for approval"
    if t == "interaction.request":
        # kimi >= 2.10: {"type":"interaction.request","kind":"approval",
        #   "request":{"toolName","action":"Running: sleep 20",...}}
        # (observed live in a tmux TUI session waiting on "Run this
        # command?").  Other kinds (questions) also park on the user.
        req = e.get("request") or {}
        if e.get("kind") == "approval":
            act = truncate(str(req.get("action") or req.get("toolName")
                               or ""), 60)
            return ts, "permission_request", \
                ("waiting for approval: " + act) if act else \
                "waiting for approval"
        return ts, "permission_request", "waiting for your answer"
    return None


def parse_summary(session_dir) -> Session:
    state = _read_state(session_dir)
    sid = str(state.get("id") or os.path.basename(session_dir))
    s = Session(id=sid, tool="kimi", cwd=str(state.get("cwd") or ""),
                path=session_dir)
    s.started_at = int(state.get("createdAt") or 0)
    s.updated_at = int(state.get("updatedAt") or 0)

    wire = _wire_path(session_dir)
    if not s.first_prompt:
        for e in head_json_lines(wire):
            text = _prompt_text(e)
            if text:
                s.first_prompt = text
                break

    kind, action, ts = "other", "", 0
    for e in tail_json_lines(wire):
        c = _classify_event(e)
        if c:
            ts, kind, action = c
    if kind != "other":
        s.last_event_kind = kind
        s.last_action = action
    if not s.updated_at:
        s.updated_at = ts or file_mtime_ms(wire) or file_mtime_ms(session_dir)
    if not s.started_at:
        s.started_at = s.updated_at
    return s


def _extract_steps(wire_path):
    """(steps, conclusion) from one agent's wire file."""
    steps = []
    conclusion = ""
    for e in iter_json_lines(wire_path):
        if e.get("type") != "context.append_loop_event":
            continue
        ev = e.get("event") or {}
        et = ev.get("type")
        ts = _time(e)
        if et == "tool.call":
            name = ev.get("name") or ""
            args = ev.get("args") or {}
            steps.append(Step(kind=step_kind(name, args),
                              label=step_label(name, args),
                              detail=truncate(str(
                                  args.get("command") or args.get("path") or
                                  ""), 300),
                              ts=ts))
            conclusion = ""
        elif et == "content.part":
            part = ev.get("part") or {}
            if part.get("type") == "text" and (part.get("text") or "").strip():
                conclusion = (conclusion + "\n" + part["text"].strip()).strip()
    return steps, conclusion


def parse_full(session_dir) -> Session:
    s = parse_summary(session_dir)
    turns = []
    turn = None
    subagents = {}          # subagentId -> Subagent
    pending_calls = {}      # toolCallId -> Step (Agent calls awaiting spawn)

    def ensure_turn(ts):
        nonlocal turn
        if turn is None:
            turn = Turn(index=len(turns), prompt="(continued)", started_at=ts)
            turns.append(turn)
        return turn

    for e in iter_json_lines(_wire_path(session_dir)):
        t = e.get("type")
        ts = _time(e)
        prompt = _prompt_text(e)
        if prompt is not None:
            turn = Turn(index=len(turns), prompt=prompt, started_at=ts)
            turns.append(turn)
            continue
        if t == "context.append_loop_event":
            ev = e.get("event") or {}
            et = ev.get("type")
            if et == "tool.call":
                name = ev.get("name") or ""
                args = ev.get("args") or {}
                st = Step(kind=step_kind(name, args),
                          label=step_label(name, args),
                          detail=truncate(str(args.get("command") or
                                              args.get("path") or ""), 300),
                          ts=ts)
                cur = ensure_turn(ts)
                cur.steps.append(st)
                cur.conclusion = ""
                if st.kind == "subagent":
                    pending_calls[str(ev.get("toolCallId") or "")] = (cur, st)
            elif et == "content.part":
                part = ev.get("part") or {}
                if part.get("type") == "text" and \
                        (part.get("text") or "").strip():
                    cur = ensure_turn(ts)
                    cur.conclusion = (cur.conclusion + "\n" +
                                      part["text"].strip()).strip()
        elif t == "task.started":
            info = e.get("info") or {}
            if info.get("kind") == "process":
                cmd = str(info.get("command") or "")
                cur = ensure_turn(ts)
                cur.steps.append(Step(kind=step_kind("Bash", {"command": cmd}),
                                      label="Bash (detached): " +
                                            truncate(cmd, 50),
                                      detail=truncate(cmd, 300), ts=ts))
        elif t == "subagent.spawned":
            sub_id = str(e.get("subagentId") or f"agent-{len(subagents)}")
            sub = Subagent(id=sub_id,
                           label=truncate(e.get("description") or
                                          e.get("subagentName") or
                                          "subagent", 120))
            subagents[sub_id] = sub
            owner = pending_calls.pop(str(e.get("parentToolCallId") or ""),
                                      None)
            cur = owner[0] if owner else ensure_turn(ts)
            if owner:
                owner[1].subagent_id = sub_id
            cur.subagents.append(sub)
        elif t == "subagent.completed":
            sub = subagents.get(str(e.get("subagentId") or ""))
            if sub is not None:
                sub.conclusion = truncate(e.get("resultSummary") or "", 1500)

    # Fill subagent steps from their own wire files.
    agents_dir = os.path.join(session_dir, "agents")
    for sub_id, sub in subagents.items():
        wire = _wire_path(session_dir, sub_id)
        if os.path.isfile(wire):
            steps, conclusion = _extract_steps(wire)
            sub.steps = steps
            if not sub.conclusion:
                sub.conclusion = conclusion

    s.turns = turns
    return s
