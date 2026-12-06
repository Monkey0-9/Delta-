"""Strongly typed Pydantic configuration schemas and environment-based secret loading."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field, model_validator


class RiskConfig(BaseModel):
    max_position_qty: float = Field(default=10_000.0, gt=0)
    max_order_notional: float = Field(default=1_000_000.0, gt=0)
    max_gross_exposure: float = Field(default=5_000_000.0, gt=0)
    max_drawdown_bps: int = Field(default=1_500, ge=1, le=10_000)
    max_orders_per_sec: int = Field(default=50, ge=1)
    max_staleness_ns: int = Field(default=5_000_000_000, ge=1)


class EngineConfig(BaseModel):
    initial_cash: float = Field(default=100_000.0, gt=0)
    fee_bps: int = Field(default=5, ge=0)
    slippage_bps: int = Field(default=2, ge=0)
    mode: Literal["backtest", "paper", "live"] = "backtest"
    risk: RiskConfig = Field(default_factory=RiskConfig)


class StrategyConfig(BaseModel):
    name: Literal["sma_crossover", "momentum_rsi"] = "sma_crossover"
    fast_window: int = Field(default=10, ge=2)
    slow_window: int = Field(default=30, ge=3)
    rsi_period: int = Field(default=14, ge=2)
    target_qty: float = Field(default=100.0, gt=0)

    @model_validator(mode="after")
    def _validate_windows(self) -> "StrategyConfig":
        if self.fast_window >= self.slow_window:
            raise ValueError(
                f"fast_window ({self.fast_window}) must be strictly less than slow_window ({self.slow_window})"
            )
        return self


class DataConfig(BaseModel):
    symbol: str = Field(default="SPY", min_length=1)
    source_path: Path | None = None
    allow_unsorted: bool = False


class BrokerSecrets(BaseModel):
    """Loaded exclusively from environment variables or .env; never hardcoded."""

    api_key: str | None = None
    api_secret: str | None = None
    unlock_token: str | None = None

    @classmethod
    def from_env(cls, dotenv_path: Path | None = None) -> "BrokerSecrets":
        env_map = dict(os.environ)
        if dotenv_path is not None and dotenv_path.exists():
            for raw_line in dotenv_path.read_text(encoding="utf-8").splitlines():
                line = raw_line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                env_map.setdefault(k.strip(), v.strip().strip('"').strip("'"))
        return cls(
            api_key=env_map.get("DELTA_BROKER_API_KEY") or None,
            api_secret=env_map.get("DELTA_BROKER_API_SECRET") or None,
            unlock_token=env_map.get("DELTA_UNLOCK_TOKEN") or None,
        )


__all__ = [
    "BrokerSecrets",
    "DataConfig",
    "EngineConfig",
    "RiskConfig",
    "StrategyConfig",
]
