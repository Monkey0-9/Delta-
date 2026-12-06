"""Multi-parallel quant task runner leveraging GIL-free Rust delta_py kernels."""

from __future__ import annotations

import os
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from typing import Callable, Generic, Sequence, TypeVar

T = TypeVar("T")
R = TypeVar("R")


@dataclass(frozen=True, slots=True)
class QuantTaskResult(Generic[R]):
    task_id: str
    ok: bool
    duration_ms: float
    value: R | None = None
    error: str | None = None


class ParallelQuantRunner:
    """Deterministic fan-out/fan-in executor for independent quant workloads.

    Because `delta_py` releases the Python GIL (`py.detach`) on heavy Rust kernels,
    thread-pool execution scales across CPU cores without process pickling overhead.
    """

    def __init__(self, max_workers: int | None = None) -> None:
        cpu = os.cpu_count() or 4
        self.max_workers = max(1, max_workers if max_workers is not None else min(16, cpu))

    def map_tasks(
        self,
        tasks: Sequence[tuple[str, T]],
        fn: Callable[[T], R],
    ) -> list[QuantTaskResult[R]]:
        if not tasks:
            return []

        results: dict[int, QuantTaskResult[R]] = {}
        with ThreadPoolExecutor(max_workers=min(self.max_workers, len(tasks))) as pool:
            future_map = {}
            for idx, (task_id, payload) in enumerate(tasks):
                fut = pool.submit(self._run_one, task_id, payload, fn)
                future_map[fut] = (idx, task_id)

            for fut in as_completed(future_map):
                idx, _ = future_map[fut]
                results[idx] = fut.result()

        return [results[i] for i in range(len(tasks))]

    @staticmethod
    def _run_one(task_id: str, payload: T, fn: Callable[[T], R]) -> QuantTaskResult[R]:
        t0 = time.perf_counter()
        try:
            val = fn(payload)
            return QuantTaskResult(
                task_id=task_id,
                ok=True,
                duration_ms=(time.perf_counter() - t0) * 1000.0,
                value=val,
            )
        except Exception as exc:
            return QuantTaskResult(
                task_id=task_id,
                ok=False,
                duration_ms=(time.perf_counter() - t0) * 1000.0,
                error=f"{type(exc).__name__}: {exc}",
            )


__all__ = [
    "ParallelQuantRunner",
    "QuantTaskResult",
]
