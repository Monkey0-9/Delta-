"""Canonical DELTA OS runtime directory resolution.

All state, vault, session, audit, and daemon files resolve relative to
``delta_home()``, which honors the ``DELTA_HOME`` environment variable when
set and falls back to ``Path.home() / ".delta"``.
"""
from __future__ import annotations

import os
from pathlib import Path


def delta_home() -> Path:
    """Return the active DELTA runtime directory, honoring ``DELTA_HOME``."""
    override = os.environ.get("DELTA_HOME", "").strip()
    if override:
        return Path(override).expanduser()
    return Path.home() / ".delta"


def delta_path(*parts: str) -> Path:
    """Return a path inside the active DELTA runtime directory."""
    return delta_home().joinpath(*parts)
