"""Compatibility re-export of `sleep-mcp/src/context_shield/preflight.py` (single source of truth)."""

from __future__ import annotations

import sys
from pathlib import Path

_SLEEP_MCP_DIR = str(Path(__file__).resolve().parents[2] / "sleep-mcp")
if _SLEEP_MCP_DIR not in sys.path:
    sys.path.insert(0, _SLEEP_MCP_DIR)

from src.context_shield import preflight as _impl  # noqa: E402

for _k, _v in vars(_impl).items():
    if not (_k.startswith("__") and _k.endswith("__")):
        globals()[_k] = _v
