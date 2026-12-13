from sessionboard.slash import COMMANDS, commands_for, find


def test_lists_non_empty():
    for tool in ("claude", "codex", "kimi"):
        assert len(COMMANDS[tool]) >= 15


def test_entry_shape():
    for tool, cmds in COMMANDS.items():
        for c in cmds:
            assert c["name"].startswith("/"), (tool, c)
            assert c["desc"].strip(), (tool, c)
            assert c["headless"] is False, (tool, c)


def test_plan_and_goal_documented():
    for tool in ("claude", "codex", "kimi"):
        names = {c["name"] for c in COMMANDS[tool]}
        assert "/plan" in names, tool
        assert "/goal" in names, tool


def test_commands_for_unknown_tool():
    assert commands_for("emacs") == []


def test_find():
    assert find("kimi", "/goal")["name"] == "/goal"
    assert find("kimi", "/nope") is None
    assert find("claude", "/plan")["headless"] is False
