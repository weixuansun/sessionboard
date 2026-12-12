import json
import threading
import time

from sessionboard.models import Step, Turn
from sessionboard.summarizer import (Summarizer, build_excerpt,
                                     step_count, step_key_for)

KEY = "sk-testkey-abcdef123456"
SUMMARY = "正在修复解析器测试：已修改 parser.py，等待测试通过。"


def make_turns(n):
    return [Turn(index=0, prompt="p",
                 steps=[Step(kind="read", label=f"Read f{i}.py")
                        for i in range(n)])]


def ok_transport(text=SUMMARY):
    calls = []

    def t(api_key, model, base_url, messages, timeout):
        calls.append({"api_key": api_key, "model": model,
                      "base_url": base_url, "messages": messages})
        return text
    return t, calls


def make_sm(tmp_path, transport=None, **kw):
    kw.setdefault("api_key", KEY)
    kw.setdefault("cache_path", str(tmp_path / "summaries.json"))
    kw.setdefault("min_interval_s", 0)
    return Summarizer(transport=transport or ok_transport()[0], **kw)


def test_generate_and_cache(tmp_path):
    transport, calls = ok_transport()
    sm = make_sm(tmp_path, transport=transport)
    turns = make_turns(3)
    sk = step_key_for("kimi", "s1", turns)
    assert sk == "kimi:s1:3.1.0"
    assert sm.consider("kimi", "s1", sk, "excerpt") is True
    assert sm.consider("kimi", "s1", sk, "excerpt") is False  # queued
    assert sm.flush()
    assert len(calls) == 1
    v = sm.view("kimi", "s1", sk)
    assert v["text"] == SUMMARY
    assert v["status"] == "ok"
    assert v["stale"] is False
    assert v["generated_at"] > 0
    # same step key: cached, no new call
    assert sm.consider("kimi", "s1", sk, "excerpt") is False
    assert len(calls) == 1
    # request uses the key only in memory, correct model, bounded prompt
    assert calls[0]["api_key"] == KEY
    assert calls[0]["model"] == "deepseek-flash"


def test_regenerate_only_on_new_steps(tmp_path):
    transport, calls = ok_transport()
    sm = make_sm(tmp_path, transport=transport)
    sm.consider("kimi", "s1", "kimi:s1:3", "e1")
    assert sm.flush()
    sm.consider("kimi", "s1", "kimi:s1:3", "e1")     # unchanged
    sm.consider("kimi", "s1", "kimi:s1:4", "e2")     # new step
    assert sm.flush()
    assert len(calls) == 2


def test_warm_cache_restart_makes_no_call(tmp_path):
    sm1 = make_sm(tmp_path)
    sm1.consider("kimi", "s1", "kimi:s1:3", "e")
    assert sm1.flush()

    def boom(*a):
        raise AssertionError("must not call the API")
    sm2 = Summarizer(api_key=KEY,
                     cache_path=str(tmp_path / "summaries.json"),
                     min_interval_s=0, transport=boom)
    assert sm2.enabled
    assert sm2.consider("kimi", "s1", "kimi:s1:3", "e") is False
    v = sm2.view("kimi", "s1", "kimi:s1:3")
    assert v["text"] == SUMMARY
    assert v["status"] == "ok"


def test_debounce_with_injected_clock(tmp_path):
    clock = [1000.0]
    transport, calls = ok_transport()
    sm = make_sm(tmp_path, transport=transport,
                 clock=lambda: clock[0], min_interval_s=60)
    sm.consider("kimi", "s1", "kimi:s1:1", "e1")
    assert sm.flush()
    assert len(calls) == 1
    # new steps but within the min interval -> no call
    assert sm.consider("kimi", "s1", "kimi:s1:2", "e2") is False
    clock[0] += 61
    assert sm.consider("kimi", "s1", "kimi:s1:2", "e2") is True
    assert sm.flush()
    assert len(calls) == 2


def test_disabled_without_key(tmp_path):
    sm = Summarizer(api_key=None,
                    cache_path=str(tmp_path / "summaries.json"),
                    transport=ok_transport()[0])
    assert sm.enabled is False
    assert sm.model is None
    threads_before = len(threading.enumerate())
    sm.start()
    assert sm._started is False
    assert len(threading.enumerate()) == threads_before  # no threads
    assert sm.consider("kimi", "s1", "kimi:s1:1", "e") is False
    assert sm.view("kimi", "s1") is None


def test_error_keeps_last_good_text_and_scrubs_key(tmp_path):
    state = {"fail": False}

    def flaky(api_key, model, base_url, messages, timeout):
        if state["fail"]:
            raise Exception(f"401 invalid_api_key: {api_key}")
        return SUMMARY

    sm = make_sm(tmp_path, transport=flaky)
    sm.consider("kimi", "s1", "kimi:s1:1", "e1")
    assert sm.flush()
    state["fail"] = True
    sm.consider("kimi", "s1", "kimi:s1:2", "e2")
    assert sm.flush()
    v = sm.view("kimi", "s1", "kimi:s1:2")
    assert v["status"] == "error"
    assert v["text"] == SUMMARY            # last good text preserved
    assert v["stale"] is True              # text is for the old step key
    assert KEY not in (v["error"] or "")
    assert "***" in v["error"]
    # the key must never reach the cache file either
    raw = open(sm._cache_path, encoding="utf-8").read()
    assert KEY not in raw
    data = json.loads(raw)
    assert data["kimi:s1"]["text"] == SUMMARY
    assert data["kimi:s1"]["step_key"] == "kimi:s1:1"


def test_error_backoff(tmp_path):
    clock = [0.0]

    def bad(*a):
        raise TimeoutError("timed out")
    sm = make_sm(tmp_path, transport=bad, clock=lambda: clock[0],
                 min_interval_s=60)
    sm.consider("kimi", "s1", "kimi:s1:1", "e")
    assert sm.flush()
    v = sm.view("kimi", "s1")
    assert v["status"] == "error"
    assert v["error"] == "timeout"
    # first failure: next attempt after interval; second: doubled
    assert sm._next_allowed["kimi:s1"] == 60
    clock[0] = 61
    sm.consider("kimi", "s1", "kimi:s1:1", "e")
    assert sm.flush()
    assert sm._next_allowed["kimi:s1"] == 61 + 120


def test_bounded_input():
    turns = [Turn(index=0, prompt="p",
                  steps=[Step(kind="bash", label="Bash: " + "x" * 500)
                         for _ in range(50)])]
    excerpt = build_excerpt("目标 " + "长" * 5000, turns)
    assert len(excerpt) <= 4000
    lines = excerpt.splitlines()
    assert len(lines) <= 2 + 12          # header + at most 12 steps
    assert step_count(turns) == 50


def test_concurrency_cap(tmp_path):
    cur = [0]
    peak = [0]
    lock = threading.Lock()

    def slow(api_key, model, base_url, messages, timeout):
        with lock:
            cur[0] += 1
            peak[0] = max(peak[0], cur[0])
        time.sleep(0.05)
        with lock:
            cur[0] -= 1
        return SUMMARY

    sm = make_sm(tmp_path, transport=slow, concurrency=2)
    for i in range(6):
        assert sm.consider("kimi", f"s{i}", f"kimi:s{i}:1", f"e{i}") is True
    assert sm.flush(timeout=15)
    assert peak[0] <= 2
    assert peak[0] >= 1
    for i in range(6):
        assert sm.view("kimi", f"s{i}", f"kimi:s{i}:1")["text"] == SUMMARY


def test_corrupt_cache_starts_fresh(tmp_path):
    path = tmp_path / "summaries.json"
    path.write_text("{not json", encoding="utf-8")
    sm = Summarizer(api_key=KEY, cache_path=str(path),
                    transport=ok_transport()[0])
    assert sm._cache == {}


def test_excerpt_includes_reply_state_and_latest_prompt():
    from sessionboard.models import Turn, Step
    turns = [Turn(index=0, prompt="first", steps=[Step("bash", "Bash: ls")],
                  conclusion="all done"),
             Turn(index=1, prompt="second", conclusion="reply two")]
    ex = build_excerpt("first", turns, state="waiting")
    assert "目标: first" in ex and "最新指令: second" in ex
    assert "当前状态: waiting" in ex and "最新回复: reply two" in ex
    assert len(build_excerpt("x" * 9000, turns)) <= 4000


def test_step_key_changes_when_reply_arrives_without_new_steps():
    from sessionboard.models import Turn
    a = [Turn(index=0, prompt="p")]
    b = [Turn(index=0, prompt="p", conclusion="PONG")]
    assert step_key_for("kimi", "s", a) != step_key_for("kimi", "s", b)
