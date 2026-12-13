import os

from conftest import CLAUDE_ROOT, CODEX_ROOT, KIMI_ROOT, BASE_MS

from sessionboard.parsers import claude, codex, kimi


def one(paths):
    paths = list(paths)
    assert len(paths) == 1
    return paths[0]


# ---------------------------------------------------------------- claude

CLAUDE_A = os.path.join(
    CLAUDE_ROOT, "demo-project",
    "aaaa1111-0000-4000-8000-000000000001.jsonl")
CLAUDE_B = os.path.join(
    CLAUDE_ROOT, "demo-project",
    "bbbb2222-0000-4000-8000-000000000002.jsonl")


def test_claude_discover():
    assert len(list(claude.discover(CLAUDE_ROOT))) == 2
    assert list(claude.discover("/nonexistent")) == []


def test_claude_summary():
    s = claude.parse_summary(CLAUDE_A)
    assert s.tool == "claude"
    assert s.id == "aaaa1111-0000-4000-8000-000000000001"
    assert s.cwd == "/home/demo/demo-project"
    assert s.project == "demo-project"
    assert s.first_prompt.startswith("Fix the failing parser tests")
    assert s.started_at == BASE_MS - 120_000
    assert s.updated_at == BASE_MS - 70_000
    assert s.last_event_kind == "assistant_turn_end"
    assert s.last_action == "assistant replied"


def test_claude_summary_midwork():
    s = claude.parse_summary(CLAUDE_B)
    assert s.last_event_kind == "tool_result"
    assert s.updated_at == BASE_MS - 5_000


def test_claude_full_turns_steps():
    s = claude.parse_full(CLAUDE_A)
    assert len(s.turns) == 1
    t = s.turns[0]
    assert t.prompt.startswith("Fix the failing parser tests")
    kinds = [st.kind for st in t.steps]
    assert kinds == ["read", "read", "edit", "test", "subagent"]
    assert t.steps[0].label == "Read parser.py"
    assert t.steps[2].label == "Edit parser.py"
    assert "pytest" in t.steps[3].label
    assert t.conclusion.startswith("Fixed the parser edge case")


def test_claude_full_subagent():
    s = claude.parse_full(CLAUDE_A)
    sub = s.turns[0].subagents[0]
    assert sub.label == "Investigate flaky test"
    assert s.turns[0].steps[-1].subagent_id == sub.id
    assert [st.kind for st in sub.steps] == ["search"]
    assert "dict ordering" in sub.conclusion


# ----------------------------------------------------------------- codex

CODEX_APPROVAL = os.path.join(
    CODEX_ROOT, "sessions", "2026", "06", "16",
    "rollout-2026-06-16T15-56-00-cccc3333-0000-4000-8000-000000000003.jsonl")
CODEX_IDLE = os.path.join(
    CODEX_ROOT, "sessions", "2026", "06", "16",
    "rollout-2026-06-16T15-38-00-dddd4444-0000-4000-8000-000000000004.jsonl")


def test_codex_discover():
    assert len(list(codex.discover(CODEX_ROOT))) == 2


def test_codex_summary():
    s = codex.parse_summary(CODEX_APPROVAL)
    assert s.id == "cccc3333-0000-4000-8000-000000000003"
    assert s.cwd == "/home/demo/codex-proj"
    assert s.first_prompt.startswith("Clean up the build directory")
    assert s.last_event_kind == "permission_request"
    assert s.last_action == "waiting for approval"
    assert s.updated_at == BASE_MS - 177_000


def test_codex_summary_tool_result():
    s = codex.parse_summary(CODEX_IDLE)
    assert s.last_event_kind == "tool_result"
    assert s.updated_at == BASE_MS - 1_200_000


def test_codex_full():
    s = codex.parse_full(CODEX_APPROVAL)
    assert len(s.turns) == 2
    t0, t1 = s.turns
    assert t0.prompt.startswith("Clean up the build directory")
    assert [st.kind for st in t0.steps] == ["bash"]
    assert t0.steps[0].label == "Bash: ls build/"
    assert "stale objects" in t0.conclusion
    assert t1.prompt == "Go ahead"
    assert [st.kind for st in t1.steps] == ["bash"]


def test_codex_test_step_classification():
    s = codex.parse_full(CODEX_IDLE)
    assert s.turns[0].steps[0].kind == "test"


# ------------------------------------------------------------------ kimi

KIMI_OLD = os.path.join(
    KIMI_ROOT, "sessions", "wd_demo_aaaaaaaaaaaa",
    "session_k1111111-0000-4000-8000-000000000011")
KIMI_LIVE = os.path.join(
    KIMI_ROOT, "sessions", "wd_demo_aaaaaaaaaaaa",
    "session_k2222222-0000-4000-8000-000000000022")


def test_kimi_discover():
    found = sorted(kimi.discover(KIMI_ROOT))
    assert found == sorted([KIMI_OLD, KIMI_LIVE])


def test_kimi_summary():
    s = kimi.parse_summary(KIMI_OLD)
    assert s.id == "session_k1111111-0000-4000-8000-000000000011"
    assert s.cwd == "/home/demo/kimi-old"
    assert s.first_prompt == "Reply with exactly: ok"
    assert s.updated_at == BASE_MS - 10_800_000
    assert s.last_event_kind == "assistant_turn_end"


def test_kimi_full():
    s = kimi.parse_full(KIMI_LIVE)
    assert len(s.turns) == 1
    t = s.turns[0]
    assert t.prompt == "Add tests for the sessionboard parsers"
    kinds = [st.kind for st in t.steps]
    assert kinds == ["read", "read", "edit", "test", "subagent"]
    assert t.steps[2].label == "Edit test_parsers.py"
    assert t.conclusion.startswith("Added parser tests")


def test_kimi_full_subagent():
    s = kimi.parse_full(KIMI_LIVE)
    sub = s.turns[0].subagents[0]
    assert sub.id == "agent-0"
    assert sub.label == "Review parser edge cases"
    assert s.turns[0].steps[-1].subagent_id == "agent-0"
    # steps come from the subagent's own wire file
    assert [st.kind for st in sub.steps] == ["search", "read"]
    assert "coverage looks good" in sub.conclusion


def test_kimi_updated_from_state():
    s = kimi.parse_summary(KIMI_LIVE)
    assert s.updated_at == BASE_MS
    assert s.last_event_kind == "assistant_turn_end"


def test_kimi_interaction_request_is_permission_request():
    from sessionboard.parsers.kimi import _classify_event
    e = {"type": "interaction.request", "kind": "approval", "time": 5,
         "request": {"toolName": "Bash", "action": "Running: sleep 20"}}
    ts, kind, action = _classify_event(e)
    assert (ts, kind) == (5, "permission_request")
    assert "sleep 20" in action
    q = {"type": "interaction.request", "kind": "question", "time": 6}
    assert _classify_event(q)[1] == "permission_request"
