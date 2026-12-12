"""Codex CLI session logs: <root>/YYYY/MM/DD/rollout-<ts>-<uuid>.jsonl

Line shapes (be tolerant: .get() everywhere, skip unknown types):
    {"timestamp": "...", "type": "session_meta",
     "payload": {"id": ..., "cwd": ..., "cli_version": ...}}
    {"type": "response_item", "payload": {"type": "message",
        "role": "user"|"assistant",
        "content": [{"type": "input_text"|"output_text", "text": ...}]}}
    {"type": "response_item", "payload": {"type": "function_call",
        "name": "shell", "arguments": "<json string>", "call_id": ...}}
    {"type": "response_item", "payload": {"type": "function_call_output",
        "call_id": ..., "output": ...}}
    {"type": "event_msg", "payload": {"type": "user_message"|
        "agent_message"|"task_started"|"task_complete"|"token_count"|
        "turn_aborted"|"exec_approval_request", ...}}
"""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone

from ..models import Session, Step, Turn, step_kind, step_label, truncate
from . import iter_json_lines, head_json_lines, tail_json_lines, \
    file_mtime_ms


def discover(root):
    root = os.path.expanduser(root)
    if not os.path.isdir(root):
        return
    for dirpath, _dirnames, filenames in os.walk(root):
        for name in sorted(filenames):
            if name.startswith("rollout-") and name.endswith(".jsonl"):
                yield os.path.join(dirpath, name)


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


def _message_text(payload, role, part_type):
    if payload.get("type") != "message" or payload.get("role") != role:
        return None
    texts = []
    for part in payload.get("content") or []:
        if isinstance(part, dict) and part.get("type") == part_type:
            texts.append(part.get("text") or "")
    text = "\n".join(t for t in texts if t).strip()
    return text or None


def _call_args(payload):
    raw = payload.get("arguments")
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError:
            pass
    return {}


def _step_from_call(payload):
    name = payload.get("name") or ""
    args = _call_args(payload)
    return Step(kind=step_kind(name, args), label=step_label(name, args),
                detail=truncate(str(args.get("command") or ""), 300))


def _last_event(entries):
    ts = kind = action = None
    for e in entries:
        e_ts = _ts_ms(e)
        etype = e.get("type")
        payload = e.get("payload") or {}
        ptype = payload.get("type")
        if etype == "response_item":
            if ptype == "message":
                if _message_text(payload, "user", "input_text"):
                    ts, kind, action = e_ts or ts, "user_prompt", \
                        "user prompt"
                elif _message_text(payload, "assistant", "output_text"):
                    ts, kind, action = e_ts or ts, "assistant_turn_end", \
                        "assistant replied"
            elif ptype in ("function_call", "local_shell_call"):
                st = _step_from_call(payload)
                ts, kind, action = e_ts or ts, "tool_call", st.label
            elif ptype == "function_call_output":
                ts, kind, action = e_ts or ts, "tool_result", "tool result"
        elif etype == "event_msg":
            if ptype == "user_message":
                ts, kind, action = e_ts or ts, "user_prompt", "user prompt"
            elif ptype == "agent_message":
                ts, kind, action = e_ts or ts, "assistant_turn_end", \
                    "assistant replied"
            elif ptype == "exec_approval_request":
                ts, kind, action = e_ts or ts, "permission_request", \
                    "waiting for approval"
            elif ptype in ("task_complete", "turn_aborted"):
                ts, kind, action = e_ts or ts, "assistant_turn_end", \
                    "turn ended"
        if e_ts and ts is None:
            ts = e_ts
    return ts or 0, kind or "other", action or ""


def parse_summary(path) -> Session:
    sid = os.path.splitext(os.path.basename(path))[0]
    s = Session(id=sid, tool="codex", cwd="", path=path)
    got_prompt = False
    for e in head_json_lines(path):
        etype = e.get("type")
        payload = e.get("payload") or {}
        if etype == "session_meta":
            if payload.get("id"):
                s.id = str(payload["id"])
            if not s.cwd and payload.get("cwd"):
                s.cwd = payload["cwd"]
        elif etype == "turn_context" and not s.cwd and payload.get("cwd"):
            s.cwd = payload["cwd"]
        ts = _ts_ms(e)
        if ts and not s.started_at:
            s.started_at = ts
        if not got_prompt and etype == "response_item":
            text = _message_text(payload, "user", "input_text")
            if text:
                s.first_prompt = text
                got_prompt = True
        if not got_prompt and etype == "event_msg" and \
                payload.get("type") == "user_message":
            text = str(payload.get("message") or "").strip()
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
    turns = []
    turn = None

    def ensure_turn(ts):
        nonlocal turn
        if turn is None:
            turn = Turn(index=len(turns), prompt="(continued)", started_at=ts)
            turns.append(turn)
        return turn

    def new_turn(prompt, ts):
        nonlocal turn
        turn = Turn(index=len(turns), prompt=prompt, started_at=ts)
        turns.append(turn)

    for e in iter_json_lines(path):
        ts = _ts_ms(e)
        etype = e.get("type")
        payload = e.get("payload") or {}
        ptype = payload.get("type")
        if etype == "response_item":
            if ptype == "message":
                text = _message_text(payload, "user", "input_text")
                if text:
                    new_turn(text, ts)
                    continue
                text = _message_text(payload, "assistant", "output_text")
                if text:
                    t = ensure_turn(ts)
                    t.conclusion = (t.conclusion + "\n" + text).strip()
            elif ptype in ("function_call", "local_shell_call"):
                t = ensure_turn(ts)
                st = _step_from_call(payload)
                st.ts = ts
                t.steps.append(st)
                t.conclusion = ""
        elif etype == "event_msg":
            if ptype == "user_message":
                text = str(payload.get("message") or "").strip()
                if text:
                    new_turn(text, ts)
            elif ptype == "agent_message":
                text = str(payload.get("message") or "").strip()
                if text:
                    t = ensure_turn(ts)
                    t.conclusion = (t.conclusion + "\n" + text).strip()

    s.turns = turns
    return s
