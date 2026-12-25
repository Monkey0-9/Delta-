"""Shared model-download policy: local/offline input or an immutable Hub revision."""
from __future__ import annotations

import os
from pathlib import Path
import re


def model_revision(model_id: str, revision: str | None = None, *, local_files_only: bool = False) -> str | None:
    """Validate before any tokenizer/model fetch; never resolve a mutable branch online."""
    revision = revision or os.environ.get("DELTA_MODEL_REVISION")
    if revision is not None and not re.fullmatch(r"[0-9a-fA-F]{40}", revision):
        raise ValueError("Model revision must be a full 40-character commit hash")
    if Path(model_id).is_dir() or local_files_only:
        return revision
    if revision is None:
        raise ValueError("Remote model downloads require a pinned revision or DELTA_MODEL_REVISION; use a local checkpoint or local_files_only for offline loading")
    return revision
