import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

FIXTURES = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                        "fixtures")
CLAUDE_ROOT = os.path.join(FIXTURES, "claude")
CODEX_ROOT = os.path.join(FIXTURES, "codex")
KIMI_ROOT = os.path.join(FIXTURES, "kimi")

# All fixture timelines hang off this base (2026-06-16T16:00:00Z, ms epoch).
BASE_MS = 1781625600000
