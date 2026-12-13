"""Optional LLM progress-summary layer (OpenAI-compatible chat API).

Opt-in: without an API key (or with --no-summary) the layer is fully
disabled -- no threads, no network, and cards fall back to the native
first-prompt text.

Design rules:
  * Generation happens ONLY in background worker threads (default
    concurrency 2).  The HTTP/poll path merely enqueues candidates and
    attaches whatever is already cached.
  * A session is re-summarised only when it has new steps: the step key is
    "<tool>:<session_id>:<total step count>".  Debounce: at most one API
    call per session per min_interval seconds, with exponential backoff
    after failures so a broken endpoint is not hammered.
  * The API key lives only in memory.  It is never logged, never written
    to the cache file, and is scrubbed out of any error text.
  * Cache: JSON file (atomic write) next to the state file, keyed by
    tool:session_id -> {text, step_key, generated_at, model}.  A warm
    cache with an unchanged step_key means no API call after a restart.

The HTTP call is injectable (transport=...) so tests never touch the
network.
"""

from __future__ import annotations

import json
import os
import queue
import tempfile
import threading
import time
import urllib.error
import urllib.request

SYSTEM_PROMPT = (
    "你在为一个编程 agent 会话监控看板撰写进度总结。"
    "只输出 1-2 句中文：会话目标 + 当前进展，或它正在等待什么。"
    "不超过 80 字。不要 markdown，不要引号，不要任何前后缀。"
)

NL = chr(10)
MAX_BACKOFF_MULT = 32          # cap the failure backoff at interval * 32
SUMMARY_TEXT_MAX = 160         # hard cap on the stored summary text


def default_transport(api_key, model, base_url, messages, timeout_s):
    """One chat-completion call via urllib.  Returns the reply text."""
    body = json.dumps({
        "model": model,
        "messages": messages,
        "max_tokens": 200,
        "temperature": 0.3,
        # keep reasoning off so replies are short and fast
        "thinking": {"type": "disabled"},
    }).encode("utf-8")
    req = urllib.request.Request(
        base_url.rstrip("/") + "/chat/completions",
        data=body, method="POST",
        headers={"Authorization": "Bearer " + api_key,
                 "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout_s) as res:
        data = json.loads(res.read().decode("utf-8", "replace"))
    choices = data.get("choices") or []
    content = ((choices[0].get("message") or {}).get("content")
               if choices else None)
    if not content:
        raise ValueError("empty reply")
    return str(content).strip()


def _get(x, key, default=None):
    if isinstance(x, dict):
        return x.get(key, default)
    return getattr(x, key, default)


def _steps_of(turn):
    return _get(turn, "steps") or []


def build_excerpt(first_prompt, turns, last_n=12, step_chars=100,
                  max_chars=4000, state=None):
    """Bounded model input: first prompt, the latest user prompt (when it
    differs), the last N step labels, and the latest assistant reply.
    Accepts Turn objects or plain dicts (remote sessions)."""
    turns = list(turns or [])
    steps = [st for t in turns for st in _steps_of(t)]
    recent = steps[-last_n:]
    lines = ["目标: " + (first_prompt or "").strip()[:500]]
    last = turns[-1] if turns else None
    last_prompt = (_get(last, "prompt", "") or "").strip()
    if last is not None and len(turns) > 1 and last_prompt and \
            last_prompt != (first_prompt or "").strip():
        lines.append("最新指令: " + last_prompt[:500])
    if state:
        lines.append("当前状态: " + str(state))
    lines.append("最近步骤:")
    for st in recent:
        label = _get(st, "label", "") or ""
        lines.append("- " + label[:step_chars])
    if not recent:
        lines.append("- (暂无工具步骤)")
    conclusion = (_get(last, "conclusion", "") or "").strip()
    if conclusion:
        lines.append("最新回复: " + conclusion[:500])
    return NL.join(lines)[:max_chars]


def step_count(turns):
    return sum(len(_steps_of(t)) for t in (turns or []))


def step_key_for(tool, session_id, turns):
    """Changes when the session has new steps, a new turn, or its latest
    turn gains a reply (so a no-tool answer still triggers a refresh)."""
    turns = list(turns or [])
    replied = 1 if turns and (_get(turns[-1], "conclusion", "") or
                              "").strip() else 0
    return f"{tool}:{session_id}:{step_count(turns)}.{len(turns)}.{replied}"


class Summarizer:
    def __init__(self, api_key=None, model="deepseek-flash",
                 base_url="https://api.deepseek.com", cache_path=None,
                 concurrency=2, min_interval_s=60.0, timeout_s=20.0,
                 transport=None, clock=None, last_n=12):
        self.enabled = bool(api_key)
        self.model = model if self.enabled else None
        self._key = api_key or ""
        self._base_url = base_url
        self._cache_path = cache_path
        self._concurrency = max(1, int(concurrency))
        self._min_interval = float(min_interval_s)
        self._timeout = float(timeout_s)
        self._transport = transport or default_transport
        self._clock = clock or time.monotonic
        self.last_n = int(last_n)

        self._cache = {}             # key -> {text, step_key, generated_at, model}
        self._status = {}            # key -> {"status":..., "error":...}
        self._fails = {}             # key -> consecutive failure count
        self._next_allowed = {}      # key -> monotonic ts of next attempt
        self._queued = set()         # keys queued or in flight
        self._inflight = 0
        self._queue = queue.Queue()
        self._lock = threading.Lock()
        self._started = False

        if self.enabled:
            self._load_cache()

    # -- lifecycle ---------------------------------------------------------

    def start(self):
        """Start worker threads (lazy, so tests can construct freely)."""
        if not self.enabled or self._started:
            return
        self._started = True
        for _ in range(self._concurrency):
            t = threading.Thread(target=self._worker, daemon=True,
                                 name="sessionboard-summarizer")
            t.start()

    def flush(self, timeout=10.0):
        """Tests: wait until the queue is drained and nothing is in flight."""
        deadline = time.monotonic() + timeout
        self._queue.join()
        while time.monotonic() < deadline:
            with self._lock:
                if self._inflight == 0:
                    return True
            time.sleep(0.005)
        return False

    # -- cache --------------------------------------------------------------

    def _load_cache(self):
        if not self._cache_path:
            return
        try:
            with open(self._cache_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                self._cache = {k: v for k, v in data.items()
                               if isinstance(v, dict) and "text" in v}
        except FileNotFoundError:
            pass
        except (json.JSONDecodeError, OSError):
            self._cache = {}           # corrupt cache: start fresh
        for key in self._cache:
            self._status[key] = {"status": "ok", "error": None}

    def _save_cache(self):
        if not self._cache_path:
            return
        d = os.path.dirname(self._cache_path)
        try:
            if d:
                os.makedirs(d, mode=0o700, exist_ok=True)
            fd, tmp = tempfile.mkstemp(dir=d or ".", prefix=".sum-",
                                       suffix=".tmp")
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(self._cache, f, ensure_ascii=False)
            os.replace(tmp, self._cache_path)
        except OSError:
            try:
                os.unlink(tmp)
            except OSError:
                pass

    # -- key hygiene ----------------------------------------------------------

    def _scrub(self, text):
        """The API key must never surface in error messages."""
        text = str(text)
        if self._key:
            text = text.replace(self._key, "***")
        return text[:200]

    # -- enqueue / view -------------------------------------------------------

    @staticmethod
    def _cache_key(tool, session_id):
        return f"{tool}:{session_id}"

    def consider(self, tool, session_id, step_key, excerpt):
        """Maybe enqueue a generation.  Called from the poll path; must be
        cheap and never block.  Returns True when enqueued."""
        if not self.enabled:
            return False
        self.start()
        key = self._cache_key(tool, session_id)
        with self._lock:
            cached = self._cache.get(key)
            fresh = cached is not None and cached.get("step_key") == step_key
            status = self._status.get(key, {}).get("status")
            if fresh and status != "error":
                return False
            if key in self._queued:
                return False
            now = self._clock()
            if now < self._next_allowed.get(key, 0.0):
                return False
            # reserve the slot so rapid polls cannot double-enqueue
            self._next_allowed[key] = now + self._min_interval
            self._queued.add(key)
            self._status[key] = {"status": "pending",
                                 "error": self._status.get(key, {})
                                 .get("error")}
        self._queue.put((key, step_key, excerpt))
        return True

    def view(self, tool, session_id, current_step_key=None):
        """Cached status for the API, or None when disabled/unknown."""
        if not self.enabled:
            return None
        key = self._cache_key(tool, session_id)
        with self._lock:
            entry = self._cache.get(key)
            st = dict(self._status.get(key) or
                      {"status": "pending", "error": None})
        if entry is None and st["status"] != "error":
            st["status"] = "pending"
        return {"text": entry.get("text") if entry else None,
                "generated_at": entry.get("generated_at") if entry else None,
                "stale": bool(entry and current_step_key and
                              entry.get("step_key") != current_step_key),
                "status": st["status"],
                "error": st.get("error")}

    # -- worker ---------------------------------------------------------------

    def _worker(self):
        while True:
            key, step_key, excerpt = self._queue.get()
            try:
                with self._lock:
                    self._inflight += 1
                # excerpt may be a callable (built lazily in the worker,
                # e.g. fetching a remote session through the tunnel)
                if callable(excerpt):
                    excerpt = excerpt()
                messages = [{"role": "system", "content": SYSTEM_PROMPT},
                            {"role": "user", "content": excerpt}]
                try:
                    text = self._transport(self._key, self.model,
                                           self._base_url, messages,
                                           self._timeout)
                    text = text.strip().splitlines()[0].strip() \
                        if text.strip() else ""
                    if not text:
                        raise ValueError("empty reply")
                    text = text[:SUMMARY_TEXT_MAX]
                    with self._lock:
                        self._cache[key] = {
                            "text": text, "step_key": step_key,
                            "generated_at": int(time.time() * 1000),
                            "model": self.model}
                        self._status[key] = {"status": "ok", "error": None}
                        self._fails[key] = 0
                    self._save_cache()
                except Exception as e:      # noqa: BLE001 -- report, keep old
                    msg = self._error_message(e)
                    with self._lock:
                        fails = self._fails.get(key, 0) + 1
                        self._fails[key] = fails
                        self._status[key] = {"status": "error", "error": msg}
                        backoff = self._min_interval * min(
                            2 ** (fails - 1), MAX_BACKOFF_MULT)
                        self._next_allowed[key] = self._clock() + backoff
            finally:
                with self._lock:
                    self._inflight -= 1
                    self._queued.discard(key)
                self._queue.task_done()

    def _error_message(self, exc):
        if isinstance(exc, urllib.error.HTTPError):
            return f"HTTP {exc.code}"
        if isinstance(exc, (TimeoutError,)) or \
                "timed out" in str(exc).lower():
            return "timeout"
        if isinstance(exc, urllib.error.URLError):
            return self._scrub(getattr(exc, "reason", exc))
        return self._scrub(exc)
