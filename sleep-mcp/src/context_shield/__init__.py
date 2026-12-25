"""Karjimut Context Shield — Bundled Sleep-Time Pre-Flight & Lossless Observation Engine.

Terintegrasi langsung sebagai subpaket `karjimut.context_shield`, membaca database inti
Karjimut dalam mode read-only (`?mode=ro`), dan menyimpan indeks struktural, re-export hubs,
PageRank, coupling Git, branch-aware dead-end, serta observasi lossless (`tee` + SQLite)
pada `.karjimut/workspace_index.db`.
"""

from __future__ import annotations

__version__ = "0.2.0"

from .indexer import build_index
from .observer import retrieve_observation, run_and_observe
from .preflight import generate_preflight
from .store import get_sidecar_db_path

__all__ = [
    "__version__",
    "build_index",
    "generate_preflight",
    "get_sidecar_db_path",
    "retrieve_observation",
    "run_and_observe",
]
