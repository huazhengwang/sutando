"""Which runtime a worker test uses: creating a Claude Code worker is refused on Windows."""
from __future__ import annotations

import os
import unittest

NO_CLAUDE_CODE = os.name == "nt"
ANY = "codex" if NO_CLAUDE_CODE else "claude"  # for a test that needs a worker, not a certain runtime


def runs_bash(argv) -> bool:
    """Whether a command runs bash, by name or, as on Windows, by Git Bash's full path."""
    return os.path.basename(str(argv[0])).lower() in ("bash", "bash.exe")


needs_claude_code = unittest.skipIf(NO_CLAUDE_CODE, "needs a Claude Code worker, which Windows doesn't support yet")
