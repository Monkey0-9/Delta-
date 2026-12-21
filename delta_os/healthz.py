"""Operational health endpoint (audit gap: no /healthz). Read-only, no trading."""
from __future__ import annotations

import time


def healthz() -> dict:
    from delta_os.safety import read_persisted_safety_mode

    mode = read_persisted_safety_mode()
    halted = isinstance(mode, str) and mode.strip().upper() in ("HALT", "HALTED")
    return {
        "status": "halted" if halted else "ok",
        "mode": "PAPER",
        "safety_mode": mode or "UNKNOWN",
        "authenticated": False,
        "kill_armed": not halted,
        "ts": time.time(),
    }
