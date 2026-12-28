"""Compatibility alias redirecting `addons.context_shield.preflight` to single source of truth."""

from __future__ import annotations

import importlib
import sys
from pathlib import Path

_SLEEP_MCP_DIR = str(Path(__file__).resolve().parents[2] / "sleep-mcp")
if _SLEEP_MCP_DIR not in sys.path:
    sys.path.insert(0, _SLEEP_MCP_DIR)

_pkg = "karjimut.context_shield.preflight" if "karjimut" in sys.modules else "src.context_shield.preflight"
_impl = importlib.import_module(_pkg)
sys.modules[__name__] = _impl
