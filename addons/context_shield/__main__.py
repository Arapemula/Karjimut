"""Entrypoint `python -m addons.context_shield` delegating to bundled `src.context_shield.cli`."""

from __future__ import annotations

from .cli import main

if __name__ == "__main__":
    raise SystemExit(main())
