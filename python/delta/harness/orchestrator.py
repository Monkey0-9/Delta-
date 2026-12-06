"""Model-agnostic multi-parallel swarm harness with disjoint file-ownership enforcement."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import PurePosixPath
from typing import Callable, Literal

from delta.harness.parallel import ParallelQuantRunner, QuantTaskResult

EffortTier = Literal["low", "medium", "high", "max"]
ModelFamily = Literal["gemini_4_carbon", "claude_opus_5_5", "frontier_generic"]


@dataclass(frozen=True, slots=True)
class ModelCalibration:
    model: ModelFamily
    effort: EffortTier
    max_output_tokens: int
    reasoning_budget_ratio: float


def calibrate_effort(model: ModelFamily, criticality: Literal["routine", "standard", "critical"]) -> ModelCalibration:
    """Calibrate reasoning depth and output budget to task criticality."""
    effort_map: dict[str, EffortTier] = {
        "routine": "low",
        "standard": "medium",
        "critical": "max" if model == "claude_opus_5_5" else "high",
    }
    effort = effort_map[criticality]
    budget_map = {"low": 0.25, "medium": 0.50, "high": 0.75, "max": 0.90}
    token_map = {"low": 4096, "medium": 8192, "high": 16384, "max": 32768}
    return ModelCalibration(
        model=model,
        effort=effort,
        max_output_tokens=token_map[effort],
        reasoning_budget_ratio=budget_map[effort],
    )


@dataclass(frozen=True, slots=True)
class TrackAssignment:
    track_id: str
    role: str
    owned_paths: tuple[str, ...]
    criticality: Literal["routine", "standard", "critical"] = "standard"
    invariants: tuple[str, ...] = ()


@dataclass
class ParallelSwarmPlan:
    name: str
    tracks: list[TrackAssignment] = field(default_factory=list)

    def validate_disjoint_ownership(self) -> None:
        """Fail closed if any two tracks claim overlapping files or parent/child directories."""
        seen: list[tuple[str, PurePosixPath]] = []
        for track in self.tracks:
            if not track.owned_paths:
                raise ValueError(f"Track {track.track_id!r} must declare at least one owned path")
            for raw in track.owned_paths:
                norm = PurePosixPath(raw.replace("\\", "/").strip("/"))
                for other_id, other_path in seen:
                    if other_id == track.track_id:
                        continue
                    if norm == other_path or norm in other_path.parents or other_path in norm.parents:
                        raise ValueError(
                            f"Ownership conflict between {track.track_id!r} ({norm}) and {other_id!r} ({other_path})"
                        )
                seen.append((track.track_id, norm))


@dataclass(frozen=True, slots=True)
class TrackOutcome:
    track_id: str
    role: str
    calibration: ModelCalibration
    ok: bool
    duration_ms: float
    summary: str
    error: str | None = None


class SwarmHarness:
    """Executes disjoint parallel tracks and enforces pre-flight ownership invariants."""

    def __init__(self, model: ModelFamily = "frontier_generic", max_workers: int | None = None) -> None:
        self.model = model
        self._runner = ParallelQuantRunner(max_workers=max_workers)

    def run_plan(
        self,
        plan: ParallelSwarmPlan,
        executors: dict[str, Callable[[TrackAssignment, ModelCalibration], str]],
    ) -> list[TrackOutcome]:
        plan.validate_disjoint_ownership()
        missing = [t.track_id for t in plan.tracks if t.track_id not in executors]
        if missing:
            raise KeyError(f"Missing executors for tracks: {missing}")

        tasks: list[tuple[str, tuple[TrackAssignment, ModelCalibration, Callable[[TrackAssignment, ModelCalibration], str]]]] = []
        calibrations: dict[str, ModelCalibration] = {}
        for track in plan.tracks:
            cal = calibrate_effort(self.model, track.criticality)
            calibrations[track.track_id] = cal
            tasks.append((track.track_id, (track, cal, executors[track.track_id])))

        def _invoke(
            item: tuple[TrackAssignment, ModelCalibration, Callable[[TrackAssignment, ModelCalibration], str]],
        ) -> str:
            trk, cal, fn = item
            return fn(trk, cal)

        raw: list[QuantTaskResult[str]] = self._runner.map_tasks(tasks, _invoke)
        outcomes: list[TrackOutcome] = []
        for track, res in zip(plan.tracks, raw):
            outcomes.append(
                TrackOutcome(
                    track_id=track.track_id,
                    role=track.role,
                    calibration=calibrations[track.track_id],
                    ok=res.ok,
                    duration_ms=res.duration_ms,
                    summary=res.value or "",
                    error=res.error,
                )
            )
        return outcomes


__all__ = [
    "EffortTier",
    "ModelCalibration",
    "ModelFamily",
    "ParallelSwarmPlan",
    "SwarmHarness",
    "TrackAssignment",
    "TrackOutcome",
    "calibrate_effort",
]
