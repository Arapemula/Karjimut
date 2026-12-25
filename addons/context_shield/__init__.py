"""Compatibility shim redirecting `addons.context_shield` to bundled `karjimut.context_shield`."""

from __future__ import annotations

import sys
from pathlib import Path

_SLEEP_MCP_DIR = str(Path(__file__).resolve().parents[2] / "sleep-mcp")
if _SLEEP_MCP_DIR not in sys.path:
    sys.path.insert(0, _SLEEP_MCP_DIR)

from src.context_shield import (  # noqa: E402,F401
    __all__,
    __version__,
    build_index,
    generate_preflight,
    get_sidecar_db_path,
    retrieve_observation,
    run_and_observe,
)
