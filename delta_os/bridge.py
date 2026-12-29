"""DELTA OS — Headless JSON-RPC bridge for the native Rust TUI.

Provides typed, deterministic access to the DELTA runtime:
- Live Portfolio, Risk, Orders, Execution, Models, Agents, System
- Natural language quantitative research synthesis
- Deterministic slash command execution
- Authoritative Kill Switch control

Communicates via newline-delimited JSON over stdin/stdout.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import secrets
import sys
import threading
import time
import traceback
from dataclasses import replace as _dc_replace
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from delta_os.repl import Terminal, _load_session, _save_session
from core.canonical_pipeline import CanonicalInstitutionalPipeline, OrderSide


_SESSION_TOKENS: dict[str, datetime] = {}
_SESSION_LOCK = threading.Lock()


class DeltaBridge:
    def __init__(self) -> None:
        self.term = Terminal()
        # initial_cash=0.0 explicitly overrides the pipeline's 1_000_000 default.
        # That default is preserved for test-suite compatibility only.
        # In the production bridge, cash is populated by the live broker/session ledger.
        self.pipeline = CanonicalInstitutionalPipeline(
            initial_cash=0.0,
            venue="XNYS",
            kill_board=self.term.safety.kill,
        )
        try:
            _load_session(self.term)
        except Exception:
            pass

    def get_state(self) -> dict[str, Any]:
        now = datetime.now(timezone.utc)
        cur = self.term.router.current()
        ledger = getattr(cur, "_ledger", None)

        cash = float(getattr(ledger, "cash", self.pipeline.cash) if ledger else self.pipeline.cash)
        positions_raw = getattr(ledger, "positions", {}) if ledger else {}

        # Merge positions from terminal and pipeline
        price_map: dict[str, float] = {}
        pos_list = []
        equity = cash
        gross_exp = 0.0

        all_syms = set(positions_raw.keys()) | set(self.pipeline.positions.keys())
        for sym in sorted(all_syms):
            pos_data = positions_raw.get(sym)
            if pos_data:
                qty = float(getattr(pos_data, "quantity", getattr(pos_data, "qty", 0.0)))
                avg_px = float(getattr(pos_data, "avg_price", getattr(pos_data, "price", 0.0)))
            else:
                qty = float(self.pipeline.positions.get(sym, 0.0))
                avg_px = float(self.pipeline.position_costs.get(sym, 100.0))

            cur_px = avg_px
            try:
                q = self.term.data.quote(sym)
                cur_px = float(q.frame["close"].iloc[-1])
            except Exception:
                cur_px = avg_px
            price_map[sym] = cur_px

            mkt_val = qty * cur_px
            equity += mkt_val
            gross_exp += abs(mkt_val)
            cost = qty * avg_px
            unrealized = mkt_val - cost
            unrealized_pct = (unrealized / cost * 100.0) if cost > 0 else 0.0
            if abs(qty) > 0.0001:
                pos_list.append({
                    "symbol": sym,
                    "quantity": qty,
                    "avg_price": avg_px,
                    "current_price": cur_px,
                    "market_value": mkt_val,
                    "unrealized_pnl": unrealized,
                    "unrealized_pnl_pct": unrealized_pct,
                })

        net_exp = sum(p["market_value"] for p in pos_list)
        base = self.term.safety.day_start_equity or self.pipeline.initial_cash
        day_pnl = equity - base
        day_pnl_pct = (day_pnl / base * 100.0) if base > 0 else 0.0
        leverage = (gross_exp / equity) if equity > 0 else 0.0
        # A3: an empty book (no positions AND no day-start equity) is
        # UNAVAILABLE — never $0.00/day-PnL 0 as if measured. Numerics stay
        # for schema parity; display layers must gate on status/provenance.
        has_book = len(pos_list) > 0
        has_base = base > 0
        book_available = has_book or has_base
        if has_base:
            day_pnl_display = f"{day_pnl:+,.2f} ({day_pnl_pct:+.2f}%)"
        else:
            day_pnl_display = "n/a (no day-start equity)"
        portfolio_status = "AVAILABLE" if book_available else "UNAVAILABLE"
        if book_available:
            portfolio_reason = ""
            portfolio_prov = "PAPER" if self.term.broker_name == "paper" else "LIVE"
        elif not has_base:
            portfolio_reason = "no day-start equity (empty book)"
            portfolio_prov = "UNAVAILABLE"
        else:
            portfolio_reason = "empty book (no positions)"
            portfolio_prov = "UNAVAILABLE"

        # Exact venue calendar check (NYSE via exchange_calendar; no UTC hack)
        try:
            from data.market.exchange_calendar import ExchangeCalendar
            _cal = ExchangeCalendar(venue="NYSE")
            is_session_open = _cal.is_open(now)
            market_status = "REGULAR HOURS (OPEN)" if is_session_open else "CLOSED"
            cal_provenance = "LIVE"
        except Exception:
            is_session_open = False
            market_status = "UNAVAILABLE"
            cal_provenance = "UNAVAILABLE"

        # Dynamic risk metrics calculation
        risk_m = self.pipeline.evaluate_risk(price_map)
        ks_mode = getattr(self.term.safety, "mode", "MANUAL").upper()
        is_halted = ks_mode == "HALTED" or self.pipeline.kill_switch_halted
        risk_status = "CRITICAL / HALTED" if is_halted else ("ELEVATED" if leverage > 1.5 else "SAFE")

        # Native acceleration check
        native_active = False
        try:
            import delta_native
            native_active = True
        except Exception:
            native_active = False

        # Working / filled orders from pipeline + active paper/broker ledger
        orders_payload = [
            {
                "id": o.order_id,
                "symbol": o.symbol,
                "side": o.side.value if hasattr(o.side, "value") else str(o.side),
                "qty": float(o.quantity),
                "price": float(o.price),
                "order_type": str(o.order_type),
                "status": o.status.value if hasattr(o.status, "value") else str(o.status),
                "timestamp": o.created_at.strftime("%H:%M:%S"),
            }
            for o in self.pipeline.orders.values()
        ]
        seen_ids = {o["id"] for o in orders_payload}
        ledger_orders = getattr(ledger, "orders", None) if ledger is not None else None
        if isinstance(ledger_orders, dict):
            for oid, lo in ledger_orders.items():
                if oid in seen_ids:
                    continue
                orders_payload.append({
                    "id": str(getattr(lo, "order_id", oid)),
                    "symbol": str(getattr(lo, "symbol", "")),
                    "side": str(getattr(lo, "side", "")),
                    "qty": float(getattr(lo, "quantity", getattr(lo, "qty", 0.0))),
                    "price": float(getattr(lo, "avg_price", getattr(lo, "price", 0.0)) or 0.0),
                    "order_type": str(getattr(lo, "order_type", "MARKET")),
                    "status": str(getattr(lo, "status", "UNKNOWN")),
                    "timestamp": str(getattr(lo, "created_at", now.strftime("%H:%M:%S"))),
                })

        alerts_list = list(risk_m.alerts)
        if not is_halted and not alerts_list:
            alerts_list.append({"level": "INFO", "message": "Pre-trade risk governor operational", "time": now.strftime("%H:%M:%S")})

        return {
            "mode": "PAPER" if self.term.broker_name == "paper" else "LIVE",
            "safety_mode": ks_mode,
            "market_status": market_status,
            "market_status_provenance": cal_provenance,
            "market_status_asof": now.isoformat(),
            "clock_utc": now.strftime("%H:%M:%S UTC"),
            "workspace": self.term.workspace,
            "trading_style": self.term.trading_style,
            "trading_method": self.term.trading_method,
            "trading_instrument": self.term.trading_instrument,
            "broker": {
                "name": self.term.broker_name,
                "connected": True if self.term.broker_name == "paper" else None,
                "connected_provenance": "PAPER_ENGINE" if self.term.broker_name == "paper" else "UNPROBED",
                "type": "PAPER_ENGINE" if self.term.broker_name == "paper" else "DIRECT_BROKER",
            },
            "portfolio": {
                "net_liq": equity,
                "cash": cash,
                "equity": equity,
                "day_pnl": day_pnl,
                "day_pnl_pct": day_pnl_pct,
                "day_pnl_display": day_pnl_display,
                "status": portfolio_status,
                "status_reason": portfolio_reason,
                "provenance": portfolio_prov,
                "realized_pnl": self.pipeline.realized_pnl,
                "gross_exposure": gross_exp,
                "net_exposure": net_exp,
                "leverage": leverage,
                "positions_count": len(pos_list),
                "positions": pos_list,
            },
            "risk": {
                "status": risk_status if book_available else "UNAVAILABLE",
                "status_reason": "" if book_available else portfolio_reason,
                "var95": round(risk_m.var95_pct, 2),
                "var95_dollar": round(risk_m.var95_dollar, 2),
                "var99": round(risk_m.var99_pct, 2),
                "var99_dollar": round(risk_m.var99_dollar, 2),
                "cvar": round(risk_m.cvar_pct, 2),
                "cvar_dollar": round(risk_m.cvar_dollar, 2),
                "drawdown": round(risk_m.max_drawdown_pct, 2),
                "leverage": round(leverage, 2),
                "market_beta": round(risk_m.market_beta, 2),
                "concentration_pct": round(risk_m.concentration_pct, 2),
                "gross_limit": 2_000_000.0,
                "gross_limit_provenance": "CONFIG" if book_available else "UNAVAILABLE",
                "net_limit": 500_000.0,
                "net_limit_provenance": "CONFIG" if book_available else "UNAVAILABLE",
                "killswitch_armed": not is_halted,
                "killswitch_armed_provenance": "SAFETY_CORE",
                "killswitch_halted": is_halted,
                "risk_provenance": ("PAPER" if self.term.broker_name == "paper" else "LIVE") if book_available else "UNAVAILABLE",
                "risk_asof": now.isoformat(),
                "rate_shock_impact": round(risk_m.rate_shock_impact_pct, 2),
                "oil_shock_impact": round(risk_m.oil_shock_impact_pct, 2),
                "alerts": alerts_list,
            },
            "orders": orders_payload,
            "execution": [],
            "execution_provenance": "UNAVAILABLE",
            "models": {
                "active_model": self.term.model_name,
                "active_roles": getattr(self.term.models, "active", {}),
                "available_models": [self.term.model_name],
                "available_models_provenance": "CATALOGUE_UNPROBED",
                "health": "UNAVAILABLE",
                "health_provenance": "UNAVAILABLE",
                "confidence": None,
                "confidence_provenance": "UNAVAILABLE",
            },
            "agents": [],
            "agents_provenance": "UNAVAILABLE",
            "system": {
                "market_data_provider": "DataRouter (Yahoo / Fred / News / Synthetic Fallback)",
                "market_data_status": "UNAVAILABLE",
                "market_data_provenance": "UNAVAILABLE",
                "broker_connection": "UNAVAILABLE",
                "broker_connection_provenance": "UNAVAILABLE",
                "model_gateway": f"ModelGateway ({self.term.model_name})",
                "database": "Local SQLite / JSON State (~/.delta/)",
                "runtime": "DELTA Institutional Core v2.0",
                "native_acceleration": "delta_native (Rust C-ABI Active)" if native_active else "Python Fallback",
                "version": "DELTA OS 2.0-PRO",
                "environment": "PAPER",
            },
        }

    @staticmethod
    def _dispatch_status(command_text: str, output_text: str) -> str:
        """Map explicit terminal result markers to stable bridge statuses."""
        output = (output_text or "").strip()
        if not output:
            return "ok"

        upper = output.upper()
        if upper.startswith("KILLED:"):
            return "halted"
        if upper.startswith((
            "BLOCKED:", "REFUSED:", "DENIED:", "UNLOCK DENIED:",
            "DELTA SAFETY BOUNDARY",
        )):
            return "blocked"
        if upper.startswith(("ERROR:", "FAILED:", "DELTA LLM ERROR")):
            return "error"
        if upper.startswith(("UNKNOWN /", "UNKNOWN COMMAND")):
            return "unknown_command"
        if upper.lower().startswith("usage:"):
            return "invalid_input"
        if upper.lower().startswith(("cancelled", "canceled")):
            return "cancelled"

        # These commands return explicit feed failures in the result body.
        # Don't infer subsystem health from unrelated /status or /doctor text.
        first = (command_text or "").strip().split(maxsplit=1)
        command = first[0].lstrip("/").lower() if first else ""
        if command in {
            "data", "quote", "india", "news", "macro", "fundamental",
            "indicators", "stats", "quant", "backtest", "research", "train", "algo",
        } and "UNAVAILABLE" in upper:
            return "unavailable"

        return "ok"

    def dispatch(self, text: str) -> dict[str, Any]:
        text = (text or "").strip()
        if not text:
            return {"output": "", "status": "ok"}
        try:
            out, _ = self.term.handle(text)
            status = self._dispatch_status(text, out)
            return {"output": out, "status": status}
        except Exception as exc:
            return {"output": f"bridge error: {exc}", "status": "error"}

    def quote(self, symbol: str, *, stale_ttl_s: float | None = None) -> dict[str, Any]:
        sym = symbol.strip().upper()
        try:
            df = None
            q_prov = None
            try:
                q = self.term.data.quote(sym)
                df = getattr(q, "frame", None)
                q_prov = getattr(q, "provenance", None)
            except Exception:
                df = None
                q_prov = None

            is_synthetic = False
            if df is None or len(df) < 25:
                df = self.pipeline.fetch_market_bars(sym, n_bars=120)
                is_synthetic = True
            elif bool(df.attrs.get("synthetic")) or df.attrs.get("provenance") in ("hash_seeded", "synthetic", "demo_fallback"):
                is_synthetic = True

            last_close = float(df["close"].iloc[-1])
            prev_close = float(df["close"].iloc[-2]) if len(df) > 1 else last_close
            change = last_close - prev_close
            change_pct = (change / prev_close * 100.0) if prev_close > 0 else 0.0
            high = float(df["high"].iloc[-1])
            low = float(df["low"].iloc[-1])
            vol = float(df["volume"].iloc[-1])

            # Historical sparkline closes (up to 30 bars)
            sparkline = [float(x) for x in df["close"].tail(30).tolist()]

            # Genuine historical OHLCV bars (up to 60 bars)
            bars = []
            for idx, row in df.tail(60).iterrows():
                ts_str = str(idx) if not isinstance(idx, int) else str(row.get("timestamp", ""))
                bars.append({
                    "time": ts_str,
                    "timestamp": ts_str,
                    "open": float(row["open"]),
                    "high": float(row["high"]),
                    "low": float(row["low"]),
                    "close": float(row["close"]),
                    "volume": float(row["volume"]),
                })

            # Real historical RSI calculation across close series
            rsi_history = []
            if len(df) >= 15:
                try:
                    closes = df["close"]
                    diff = closes.diff()
                    gain = diff.clip(lower=0)
                    loss = -diff.clip(upper=0)
                    avg_gain = gain.rolling(window=14, min_periods=14).mean()
                    avg_loss = loss.rolling(window=14, min_periods=14).mean()
                    rs = avg_gain / avg_loss.replace(0, 1e-9)
                    rsi_series = 100.0 - (100.0 / (1.0 + rs))
                    rsi_history = [float(x) for x in rsi_series.dropna().tail(20).tolist()]
                except Exception:
                    rsi_history = []

            # Compute institutional technical indicators using canonical pipeline
            features = self.pipeline.extract_features(sym, df)
            regime = self.pipeline.detect_regime(features)

            # OHLCV bars contain no order-book observations.
            bids: list[dict[str, Any]] = []
            asks: list[dict[str, Any]] = []

            now_dt = datetime.now(timezone.utc)
            now_iso = now_dt.isoformat()
            prov_tier = "CANONICAL_PIPELINE"
            if q_prov is not None:
                prov_tier = str(getattr(q_prov, "tier", q_prov))
            elif hasattr(self.term, "data") and hasattr(self.term.data, "cache"):
                cached = self.term.data.cache.get(sym)
                if cached is not None and hasattr(cached, "provenance"):
                    prov_tier = cached.provenance.tier

            # D-044 / D-045 / D-052 / D-053: Preserve actual observation timestamp without
            # clamping future timestamps to 0.0 or fabricating now_iso on missing timestamps.
            obs_ts_iso: str | None = None
            data_age_s: float | None = None
            try:
                last_idx = df.index[-1]
                if hasattr(last_idx, "to_pydatetime"):
                    obs_dt = last_idx.to_pydatetime()
                elif isinstance(last_idx, datetime):
                    obs_dt = last_idx
                else:
                    obs_dt = None
                if obs_dt is not None:
                    if obs_dt.tzinfo is None or obs_dt.utcoffset() is None:
                        raise ValueError("observation timestamp timezone is unknown")
                    obs_utc = obs_dt.astimezone(timezone.utc)
                    obs_ts_iso = obs_utc.isoformat()
                    data_age_s = (now_dt - obs_utc).total_seconds()
            except Exception:
                obs_ts_iso = None
                data_age_s = None

            # D-057: Deterministic content fingerprint excluding request wall-clock time
            source_hash = hashlib.sha256(
                f"{sym}:{prov_tier}:{is_synthetic}:{obs_ts_iso or 'UNKNOWN'}:{last_close}:{high}:{low}:{vol}".encode("utf-8")
            ).hexdigest()

            # D-054: Strategy/firewall-configured freshness threshold (not hardcoded 300s)
            ttl = stale_ttl_s
            if ttl is None:
                fw = getattr(self.term, "_firewall", None)
                ttl = fw.limits.stale_data_ttl_s if fw is not None else 5.0
            if isinstance(ttl, bool):
                raise ValueError("freshness TTL must be finite and positive")
            ttl = float(ttl)
            if not math.isfinite(ttl) or ttl <= 0:
                raise ValueError("freshness TTL must be finite and positive")

            if is_synthetic:
                freshness_label = "SYNTHETIC"
            elif obs_ts_iso is None or data_age_s is None:
                freshness_label = "UNKNOWN_TIMESTAMP"
            elif data_age_s < 0.0:
                freshness_label = "FUTURE_TIMESTAMP_INVALID"
            elif data_age_s <= ttl and prov_tier in ("TIER1", "TIER2"):
                freshness_label = "REALTIME"
            else:
                freshness_label = "STALE"

            return {
                "symbol": sym,
                "price": last_close,
                "change": change,
                "change_pct": change_pct,
                "high": high,
                "low": low,
                "volume": vol,
                "sparkline": sparkline,
                "bars": bars,
                "rsi_history": rsi_history,
                "status": "AVAILABLE" if not is_synthetic else "SYNTHETIC",
                "synthetic": is_synthetic,
                "provider": "SYNTHETIC_PIPELINE" if is_synthetic else prov_tier,
                "as_of": now_iso,
                "observation_ts": obs_ts_iso,
                "data_age_s": round(data_age_s, 3) if data_age_s is not None else None,
                "timezone": "UTC",
                "freshness": freshness_label,
                "quality": "SYNTHETIC_DEMO" if is_synthetic else "PROVIDER_BARS",
                "source_hash": source_hash,
                "rsi": round(features.rsi, 2),
                "macd": round(features.macd, 3),
                "macd_signal": round(features.macd_signal, 3),
                "bb_upper": round(features.bb_upper, 2),
                "bb_middle": round(features.bb_middle, 2),
                "bb_lower": round(features.bb_lower, 2),
                "atr": round(features.atr, 2),
                "vwap": round(features.vwap, 2),
                "regime": regime.value,
                # Depth is synthetically modelled from mid-price — not real L2.
                # Display must badge this as SYNTHETIC provenance.
                "depth_bids": bids,
                "depth_asks": asks,
                "depth_provenance": "UNAVAILABLE",
                "depth_status": "UNAVAILABLE",
                "depth_reason": "OHLCV source supplies no order-book observations",
            }
        except Exception as exc:
            return {
                "symbol": sym,
                "status": "UNAVAILABLE",
                "error": f"Market data unavailable for {sym}: {exc}",
                "sparkline": [],
            }

    def kill_switch(self, confirm: bool = False) -> dict[str, Any]:
        # Priority lane: kill never queues behind work. Confirm is exact bool True only.
        if confirm is not True:
            return {
                "status": "ARMED",
                "message": "Kill switch armed. Confirmation required to halt execution.",
            }
        try:
            out, _ = self.term.handle("/kill CONFIRM")
        except Exception as exc:
            return {"status": "FAILED", "message": f"kill failed: {exc}",
                    "safety_mode": getattr(self.term.safety, "mode", "UNKNOWN")}
        halted = str(getattr(self.term.safety, "mode", "")).upper() == "HALTED"
        if halted:
            self.pipeline.kill_switch_halted = True
        return {
            "status": "HALTED" if halted else "FAILED",
            "message": out if halted else f"kill not confirmed by enforcer: {out}",
            "safety_mode": self.term.safety.mode,
        }

    def unlock(self, actor: str = "trader", reason: str = "manual_override",
               token: str | None = None, role: str | None = None) -> dict[str, Any]:
        # Fail-closed: arbitrary actor/reason strings over the pipe are NOT auth.
        # Require DELTA_UNLOCK_TOKEN env match; otherwise refuse and log.
        from delta_os.safety import _scrub_secret, _tokens_match
        expected = os.environ.get("DELTA_UNLOCK_TOKEN", "")
        # Unset server token denies everything (empty==empty must not pass).
        if not expected or not _tokens_match(token, expected):
            # Consistent 3-path audit: denials here are recorded like the
            # REPL/core gates (never the token value itself).
            try:
                self.term.safety.compliance.append(
                    "unlock_denied",
                    {"actor": _scrub_secret(actor, token or expected or None),
                     "reason": "missing_or_invalid_token"})
            except Exception:
                pass
            return {"status": "DENIED",
                    "message": "unlock denied: missing or invalid auth token",
                    "safety_mode": getattr(self.term.safety, "mode", "UNKNOWN")}
        if not actor or not isinstance(actor, str) or any(ch.isspace() for ch in actor):
            try:
                self.term.safety.compliance.append(
                    "unlock_denied", {"reason": "invalid_actor"})
            except Exception:
                pass
            return {"status": "DENIED",
                    "message": "unlock denied: invalid actor",
                    "safety_mode": getattr(self.term.safety, "mode", "UNKNOWN")}
        # Role passes through to the core unlock gate (unknown or
        # under-privileged roles are DENIED there); call unlock directly
        # instead of string-building a slash command (prevents flag injection).
        try:
            self.term.safety.unlock(actor=actor, reason=reason, token=token, role=role)
            out = f"UNLOCKED by {actor} ({reason})"
        except Exception as exc:
            return {"status": "DENIED",
                    "message": f"unlock failed: {exc}",
                    "safety_mode": getattr(self.term.safety, "mode", "UNKNOWN")}
        halted = str(getattr(self.term.safety, "mode", "")).upper() == "HALTED"
        out_str = str(out) if out is not None else ""
        if halted or any(m in out_str for m in ("DENIED", "BLOCKED:", "FAILED", "ERROR:", "usage:")):
            return {
                "status": "DENIED",
                "message": out_str,
                "safety_mode": self.term.safety.mode,
            }
        self.pipeline.kill_switch_halted = False
        return {
            "status": "UNLOCKED",
            "message": out,
            "safety_mode": self.term.safety.mode,
        }

    def cancel(self, order_id: str | None = None, token: str | None = None, role: str | None = None) -> dict[str, Any]:
        """Wire order cancellation directly to canonical OMS & broker."""
        expected = os.environ.get("DELTA_UNLOCK_TOKEN", "")
        from delta_os.safety import _tokens_match
        is_auth = bool(expected and token and _tokens_match(token, expected))
        if not is_auth:
            return {
                "status": "DENIED",
                "cancelled": False,
                "acknowledged": False,
                "error": "Unauthorized: invalid or missing DELTA_UNLOCK_TOKEN",
            }

        cur = self.term.router.current()
        now_iso = datetime.now(timezone.utc).isoformat()

        if order_id and order_id != "ALL":
            cancelled = False
            status = "UNKNOWN"
            # 1. Broker adapter cancel
            if hasattr(cur, "cancel"):
                res = cur.cancel(order_id)
                cancelled = bool(res.get("cancelled", False))
                status = res.get("status", "CANCELLED" if cancelled else "NOT_FOUND")
            elif hasattr(cur, "_ledger") and hasattr(cur._ledger, "cancel"):
                res = cur._ledger.cancel(order_id)
                cancelled = bool(res.get("cancelled", False))
                status = res.get("status", "CANCELLED" if cancelled else "NOT_FOUND")

            # 2. Pipeline orders (CanonicalOrder is frozen; use dataclasses.replace)
            if hasattr(self.pipeline, "orders") and order_id in self.pipeline.orders:
                from core.canonical_pipeline import CanonicalOrderStatus
                o = self.pipeline.orders[order_id]
                if o.status not in (
                    CanonicalOrderStatus.FILLED,
                    CanonicalOrderStatus.CANCELLED,
                    CanonicalOrderStatus.REJECTED,
                ):
                    self.pipeline.orders[order_id] = _dc_replace(
                        o, status=CanonicalOrderStatus.CANCELLED
                    )
                    cancelled = True
                    status = "CANCELLED"

            try:
                self.term.safety.compliance.append("cancel", {
                    "order_id": order_id,
                    "status": status,
                    "cancelled": cancelled,
                    "auth": "TOKEN_VERIFIED" if is_auth else "PAPER_PERMISSIVE",
                    "timestamp": now_iso,
                })
            except Exception:
                pass

            return {
                "status": "CANCELLED" if cancelled else status,
                "cancelled": cancelled,
                "order_id": order_id,
                "acknowledged": True,
                "timestamp": now_iso,
            }
        else:
            # Cancel all
            n = 0
            if hasattr(cur, "cancel_all"):
                r = cur.cancel_all()
                n = int(r.get("cancelled", 0) if isinstance(r, dict) else 0)
            if hasattr(self.pipeline, "orders"):
                from core.canonical_pipeline import CanonicalOrderStatus
                for oid, o in list(self.pipeline.orders.items()):
                    if getattr(o, "status", None) not in (
                        CanonicalOrderStatus.FILLED,
                        CanonicalOrderStatus.CANCELLED,
                        CanonicalOrderStatus.REJECTED,
                    ):
                        self.pipeline.orders[oid] = _dc_replace(
                            o, status=CanonicalOrderStatus.CANCELLED
                        )
                        n += 1
            return {
                "status": "CANCELLED",
                "cancelled": True,
                "cancelled_count": n,
                "acknowledged": True,
                "timestamp": now_iso,
            }

    def ncm_generate(self, params: dict[str, Any]) -> dict[str, Any]:
        """Generate Next-Concept trajectory with zero order execution authority."""
        from finance_model.ncm import NextConceptModel, NCMGenerationRequest
        engine = NextConceptModel()
        req = NCMGenerationRequest(
            symbol=params.get("symbol", "SPY"),
            macro_context=params.get("macro_context", ""),
            news_headlines=params.get("news_headlines", []),
            quant_metrics=params.get("quant_metrics", {}),
            horizon=int(params.get("horizon", 3)),
            temperature=float(params.get("temperature", 0.7)),
            top_k=int(params.get("top_k", 5)),
        )
        res = engine.generate_trajectory(req)
        return res.model_dump()

    def ncm_benchmark(self, params: dict[str, Any]) -> dict[str, Any]:
        """Run standardized 10-dimension institutional NCM benchmark suite."""
        from finance_model.ncm import NCMBenchmarkSuite
        suite = NCMBenchmarkSuite()
        samples = int(params.get("num_samples", 20))
        report = suite.run_benchmark(num_samples=samples)
        return report.model_dump()


def run_ipc_loop():
    import concurrent.futures
    bridge = DeltaBridge()
    # Priority lane: kill/unlock/ping are handled inline and never queue
    # behind slow dispatch/quote/cycle work (thread-pool).
    pool = concurrent.futures.ThreadPoolExecutor(max_workers=4, thread_name_prefix="bridge-work")
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(line_buffering=True, encoding="utf-8")

    def _handle_work(method: str, params: dict, req_id: object) -> None:
        try:
            if method == "get_state":
                resp_data = bridge.get_state()
            elif method == "dispatch":
                resp_data = bridge.dispatch(params.get("text", ""))
            elif method == "quote":
                resp_data = bridge.quote(params.get("symbol", "SPY"))
            elif method == "run_cycle":
                symbols = params.get("symbols", ["SPY", "QQQ", "NVDA", "AAPL", "MSFT"])
                resp_data = bridge.pipeline.run_cycle(symbols=symbols)
            elif method == "reconcile":
                results = bridge.pipeline.reconcile()
                resp_data = {"reconciliation": [r.status.value for r in results]}
            elif method == "ncm_generate":
                resp_data = bridge.ncm_generate(params)
            elif method == "ncm_benchmark":
                resp_data = bridge.ncm_benchmark(params)
            else:
                resp_data = {"error": f"Unknown method {method}"}
            out = json.dumps({"id": req_id, "result": resp_data}, default=str)
        except Exception as exc:
            out = json.dumps({"id": req_id, "error": {"message": str(exc),
                "traceback": traceback.format_exc()}})
        try:
            sys.stdout.write(out + "\n"); sys.stdout.flush()
        except Exception:
            pass

    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        req_id = None
        try:
            msg = json.loads(line)
            req_id = msg.get("id")
            method = msg.get("method")
            params = msg.get("params", {}) or {}
            if method in ("kill_switch", "unlock", "ping", "cancel"):
                try:
                    if method == "kill_switch":
                        resp_data = bridge.kill_switch(confirm=params.get("confirm", False))
                    elif method == "unlock":
                        resp_data = bridge.unlock(actor=params.get("actor", "trader"),
                            reason=params.get("reason", "manual"), token=params.get("token"),
                            role=params.get("role"))
                    elif method == "ping":
                        resp_data = {"pong": True, "time": datetime.now(timezone.utc).isoformat()}
                    elif method == "cancel":
                        resp_data = bridge.cancel(
                            order_id=params.get("order_id"),
                            token=params.get("token"),
                            role=params.get("role"),
                        )
                    else:
                        resp_data = {"error": f"Unknown fast method {method}"}
                    out = json.dumps({"id": req_id, "result": resp_data}, default=str)
                except Exception as exc:
                    out = json.dumps({"id": req_id, "error": {"message": str(exc)}})
                sys.stdout.write(out + "\n"); sys.stdout.flush()
            else:
                pool.submit(_handle_work, method, params, req_id)
        except Exception as exc:
            try:
                sys.stdout.write(json.dumps({"id": req_id, "error": {"message": str(exc)}}) + "\n")
                sys.stdout.flush()
            except Exception:
                pass



class PairingTokenRegistry:
    """Cryptographically secure, expiring, single-use pairing token manager."""

    @staticmethod
    def _registry_path() -> Path:
        base = Path(os.environ.get("DELTA_HOME", str(Path.home() / ".delta")))
        base.mkdir(parents=True, exist_ok=True)
        return base / "pairing_tokens.json"

    @classmethod
    def generate_token(cls, ttl_seconds: int = 900, metadata: dict | None = None) -> tuple[str, dict[str, Any]]:
        from delta_os.safety import atomic_write_json
        raw_token = secrets.token_urlsafe(32)
        token_hash = hashlib.sha256(raw_token.encode("utf-8")).hexdigest()
        now = datetime.now(timezone.utc)
        expires_at = now.timestamp() + ttl_seconds

        record = {
            "token_hash": token_hash,
            "created_at": now.isoformat(),
            "expires_at": datetime.fromtimestamp(expires_at, tz=timezone.utc).isoformat(),
            "ttl_seconds": ttl_seconds,
            "used": False,
            "used_at": None,
            "metadata": metadata or {},
        }

        p = cls._registry_path()
        tokens = {}
        if p.exists():
            try:
                tokens = json.loads(p.read_text(encoding="utf-8"))
            except Exception:
                tokens = {}
        tokens[token_hash] = record

        # Prune very old tokens (> 86400s)
        now_ts = now.timestamp()
        filtered = {}
        for h, rec in tokens.items():
            try:
                exp_dt = datetime.fromisoformat(rec["expires_at"]).timestamp()
                if now_ts - exp_dt < 86400:
                    filtered[h] = rec
            except Exception:
                filtered[h] = rec

        atomic_write_json(p, filtered)
        return raw_token, record

    @classmethod
    def redeem_token(cls, raw_token: str) -> tuple[bool, str]:
        from delta_os.safety import atomic_write_json
        if not raw_token or not isinstance(raw_token, str):
            return False, "INVALID_TOKEN"
        token_hash = hashlib.sha256(raw_token.strip().encode("utf-8")).hexdigest()
        p = cls._registry_path()
        if not p.exists():
            return False, "TOKEN_NOT_FOUND"
        try:
            tokens = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            return False, "REGISTRY_CORRUPTED"

        record = tokens.get(token_hash)
        if not record:
            return False, "TOKEN_NOT_FOUND"
        if record.get("used"):
            return False, "TOKEN_ALREADY_USED"

        try:
            exp_dt = datetime.fromisoformat(record["expires_at"])
            if datetime.now(timezone.utc) > exp_dt:
                return False, "TOKEN_EXPIRED"
        except Exception:
            return False, "INVALID_EXPIRATION"

        record["used"] = True
        record["used_at"] = datetime.now(timezone.utc).isoformat()
        tokens[token_hash] = record
        atomic_write_json(p, tokens)
        return True, "PAIRED_SUCCESSFULLY"


class _BridgeHTTPRequestHandler(BaseHTTPRequestHandler):
    bridge: DeltaBridge

    def log_message(self, format: str, *args: Any) -> None:
        if os.environ.get("DELTA_LOG_HTTP"):
            super().log_message(format, *args)

    cors: str = ""

    def _allowed_origins(self) -> list[str]:
        cors_attr = getattr(self, "cors", None)
        allowed_str = os.environ.get("DELTA_ALLOWED_ORIGINS") or (
            cors_attr if cors_attr and cors_attr != "*" else "http://127.0.0.1:*,http://localhost:*"
        )
        return [a.strip() for a in allowed_str.split(",") if a.strip() and a.strip() != "*"]

    @staticmethod
    def _origin_matches(origin: str, pattern: str) -> bool:
        if origin == pattern:
            return True
        if pattern.endswith(":*"):
            prefix = pattern[:-1]  # e.g. "http://127.0.0.1:"
            if origin.startswith(prefix):
                port_part = origin[len(prefix):]
                return port_part.isdigit()
        return False

    def _is_origin_allowed(self, origin: str) -> bool:
        if not origin:
            return True
        return any(self._origin_matches(origin, pat) for pat in self._allowed_origins())

    def _get_cors_origin(self) -> str:
        # P0-C: Eliminate wildcard CORS (*) to prevent drive-by RPC exploitation from malicious web origins.
        origin = self.headers.get("Origin", "")
        allowed = self._allowed_origins()
        if origin and self._is_origin_allowed(origin):
            return origin
        first = allowed[0] if allowed else "http://127.0.0.1"
        return first[:-2] if first.endswith(":*") else first

    def _send_cors_headers(self) -> None:
        self.send_header("Access-Control-Allow-Origin", self._get_cors_origin())
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization, X-Requested-With")

    def do_OPTIONS(self) -> None:
        self.send_response(204)
        self._send_cors_headers()
        self.end_headers()

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/")
        if path == "/healthz":
            data = {
                "status": "ok",
                "service": "delta-protocol-bridge",
                "version": "2.14",
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "safety_mode": getattr(self.bridge.term.safety, "mode", "UNKNOWN"),
                "fail_closed": True,
            }
            body = json.dumps(data).encode("utf-8")
            self.send_response(200)
            self._send_cors_headers()
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif path == "/pair":
            # URL query parameter tokens leak into proxy logs, server logs, and browser history.
            # Reject GET pairing; enforce POST /pair with JSON body or Authorization header.
            resp = {
                "paired": False,
                "status": "REJECTED",
                "reason": "GET_DISALLOWED: pairing tokens must be transmitted via POST body to prevent URL logging exposure",
                "timestamp": datetime.now(timezone.utc).isoformat(),
            }
            body = json.dumps(resp).encode("utf-8")
            self.send_response(405)
            self._send_cors_headers()
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        else:
            self.send_response(404)
            self._send_cors_headers()
            self.end_headers()

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/")
        MAX_PAYLOAD_BYTES = 2 * 1024 * 1024  # 2MB request limit
        content_len = int(self.headers.get("Content-Length", 0))

        if content_len > MAX_PAYLOAD_BYTES:
            err_resp = {
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32600, "message": "Payload Too Large: request body exceeds 2MB limit"},
            }
            body = json.dumps(err_resp).encode("utf-8")
            self.close_connection = True
            self.send_response(413)
            self._send_cors_headers()
            self.send_header("Connection", "close")
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            self.wfile.flush()
            try:
                import socket as _sock
                self.connection.shutdown(_sock.SHUT_WR)
            except OSError:
                pass
            return

        post_body = self.rfile.read(content_len) if content_len > 0 else b""

        if path == "/pair":
            token = ""
            try:
                data = json.loads(post_body.decode("utf-8")) if post_body else {}
                token = data.get("token", "")
            except Exception:
                pass
            ok, reason = PairingTokenRegistry.redeem_token(token)
            status_code = 200 if ok else (403 if "ALREADY" in reason or "EXPIRED" in reason else 401)
            session_token = None
            if ok:
                session_token = secrets.token_urlsafe(32)
                with _SESSION_LOCK:
                    _SESSION_TOKENS[session_token] = datetime.fromtimestamp(
                        datetime.now(timezone.utc).timestamp() + 3600.0, tz=timezone.utc
                    )
            resp = {
                "paired": ok,
                "status": "AUTHENTICATED" if ok else "REJECTED",
                "reason": reason,
                "session_token": session_token,
                "timestamp": datetime.now(timezone.utc).isoformat(),
            }
            body = json.dumps(resp).encode("utf-8")
            self.send_response(status_code)
            self._send_cors_headers()
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return

        if path == "/rpc":
            origin = self.headers.get("Origin", "")
            if origin and not self._is_origin_allowed(origin):
                err_resp = {
                    "jsonrpc": "2.0",
                    "id": None,
                    "error": {"code": -32001, "message": "Forbidden: disallowed Origin header"},
                }
                body = json.dumps(err_resp).encode("utf-8")
                self.send_response(403)
                self._send_cors_headers()
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return

            ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
            if ctype and ctype != "application/json":
                err_resp = {
                    "jsonrpc": "2.0",
                    "id": None,
                    "error": {"code": -32600, "message": "Unsupported Media Type: Content-Type must be application/json"},
                }
                body = json.dumps(err_resp).encode("utf-8")
                self.send_response(415)
                self._send_cors_headers()
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return

            req_id = None
            try:
                payload = json.loads(post_body.decode("utf-8"))
            except Exception as exc:
                err_resp = {
                    "jsonrpc": "2.0",
                    "id": None,
                    "error": {"code": -32700, "message": f"Parse error: {exc}"},
                }
                body = json.dumps(err_resp).encode("utf-8")
                self.send_response(400)
                self._send_cors_headers()
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return

            req_id = payload.get("id")
            method = payload.get("method")
            params = payload.get("params", {}) or {}

            if not method or not isinstance(method, str):
                err_resp = {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32600, "message": "Invalid Request: missing method"},
                }
                body = json.dumps(err_resp).encode("utf-8")
                self.send_response(400)
                self._send_cors_headers()
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return

            # 3-Tier Access Control: PUBLIC, AUTHENTICATED_READ, AUTHENTICATED_WRITE
            PUBLIC_METHODS = {"ping"}
            AUTHENTICATED_READ = {"get_state", "quote", "ncm_generate", "ncm_benchmark"}
            AUTHENTICATED_WRITE = {"dispatch", "run_cycle", "reconcile", "kill_switch", "cancel", "unlock"}
            ALL_SECURED_METHODS = AUTHENTICATED_READ | AUTHENTICATED_WRITE

            if method in ALL_SECURED_METHODS:
                auth_header = self.headers.get("Authorization", "").strip()
                header_token = ""
                if auth_header.lower().startswith("bearer "):
                    header_token = auth_header[7:].strip()
                auth_token = params.get("token") or header_token
                expected_token = os.environ.get("DELTA_UNLOCK_TOKEN") or os.environ.get("DELTA_RPC_KEY")
                client_ip = self.client_address[0] if hasattr(self, "client_address") and self.client_address else "127.0.0.1"
                is_direct_loopback = client_ip in ("127.0.0.1", "::1", "localhost")
                
                # Check for reverse proxy headers (anti-spoofing)
                has_proxy = bool(self.headers.get("X-Forwarded-For") or self.headers.get("X-Real-IP"))
                trusted_proxy = os.environ.get("DELTA_TRUSTED_PROXY") == "1"

                require_auth_env = os.environ.get("DELTA_REQUIRE_RPC_AUTH", "").strip().lower()
                require_auth = (
                    require_auth_env not in ("", "0", "false", "no", "off")
                    or (not is_direct_loopback)
                    or (has_proxy and not trusted_proxy)
                )

                if require_auth:
                    from delta_os.safety import _tokens_match
                    auth_ok = False
                    if expected_token and _tokens_match(auth_token, expected_token):
                        auth_ok = True
                    elif auth_token:
                        with _SESSION_LOCK:
                            exp_dt = _SESSION_TOKENS.get(auth_token)
                            if exp_dt is not None:
                                if datetime.now(timezone.utc) <= exp_dt:
                                    auth_ok = True
                                else:
                                    _SESSION_TOKENS.pop(auth_token, None)
                        if not auth_ok:
                            paired, _ = PairingTokenRegistry.redeem_token(auth_token)
                            if paired:
                                auth_ok = True

                    if not auth_ok:
                        try:
                            from governance.compliance import ComplianceLog
                            ComplianceLog().append("rpc_auth_denied", {
                                "method": method,
                                "client_ip": client_ip,
                                "has_proxy": has_proxy,
                                "timestamp": datetime.now(timezone.utc).isoformat(),
                            })
                        except Exception:
                            pass
                        err_resp = {
                            "jsonrpc": "2.0",
                            "id": req_id,
                            "error": {"code": -32001, "message": f"Unauthorized: method '{method}' requires valid authorization token"},
                        }
                        body = json.dumps(err_resp).encode("utf-8")
                        self.send_response(401)
                        self._send_cors_headers()
                        self.send_header("Content-Type", "application/json")
                        self.send_header("Content-Length", str(len(body)))
                        self.end_headers()
                        self.wfile.write(body)
                        return

            try:
                if method == "ping":
                    res = {"pong": True, "time": datetime.now(timezone.utc).isoformat()}
                elif method == "get_state":
                    res = self.bridge.get_state()
                elif method == "quote":
                    res = self.bridge.quote(params.get("symbol", "SPY"))
                elif method == "dispatch":
                    res = self.bridge.dispatch(params.get("text", ""))
                elif method == "run_cycle":
                    symbols = params.get("symbols", ["SPY", "QQQ", "NVDA", "AAPL", "MSFT"])
                    res = self.bridge.pipeline.run_cycle(symbols=symbols)
                elif method == "reconcile":
                    results = self.bridge.pipeline.reconcile()
                    res = {"reconciliation": [r.status.value for r in results]}
                elif method == "kill_switch":
                    res = self.bridge.kill_switch(confirm=params.get("confirm", False))
                elif method == "unlock":
                    auth_token = params.get("token") or self.headers.get("Authorization", "").replace("Bearer ", "").strip()
                    res = self.bridge.unlock(
                        actor=params.get("actor", "trader"),
                        reason=params.get("reason", "manual"),
                        token=auth_token,
                        role=params.get("role"),
                    )
                    if res.get("status") == "DENIED":
                        err_resp = {
                            "jsonrpc": "2.0",
                            "id": req_id,
                            "error": {"code": -32001, "message": res.get("message", "Unlock denied")},
                            "result": res,
                        }
                        body = json.dumps(err_resp).encode("utf-8")
                        self.send_response(401)
                        self._send_cors_headers()
                        self.send_header("Content-Type", "application/json")
                        self.send_header("Content-Length", str(len(body)))
                        self.end_headers()
                        self.wfile.write(body)
                        return
                elif method == "cancel":
                    auth_token = params.get("token") or self.headers.get("Authorization", "").replace("Bearer ", "").strip()
                    res = self.bridge.cancel(
                        order_id=params.get("order_id"),
                        token=auth_token,
                        role=params.get("role"),
                    )
                    if res.get("status") == "DENIED":
                        err_resp = {
                            "jsonrpc": "2.0",
                            "id": req_id,
                            "error": {"code": -32001, "message": res.get("error", "Unauthorized: cancellation requires authentication")},
                            "result": res,
                        }
                        body = json.dumps(err_resp).encode("utf-8")
                        self.send_response(401)
                        self._send_cors_headers()
                        self.send_header("Content-Type", "application/json")
                        self.send_header("Content-Length", str(len(body)))
                        self.end_headers()
                        self.wfile.write(body)
                        return
                elif method == "ncm_generate":
                    res = self.bridge.ncm_generate(params)
                elif method == "ncm_benchmark":
                    res = self.bridge.ncm_benchmark(params)
                else:
                    err_resp = {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "error": {"code": -32601, "message": f"Method not found: {method}"},
                    }
                    body = json.dumps(err_resp).encode("utf-8")
                    self.send_response(404)
                    self._send_cors_headers()
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return

                resp = {"jsonrpc": "2.0", "id": req_id, "result": res}
                body = json.dumps(resp, default=str).encode("utf-8")
                self.send_response(200)
                self._send_cors_headers()
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            except Exception as exc:
                err_resp = {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32603, "message": f"Internal error: {exc}"},
                }
                body = json.dumps(err_resp).encode("utf-8")
                self.send_response(500)
                self._send_cors_headers()
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
        else:
            self.send_response(404)
            self._send_cors_headers()
            self.end_headers()


def get_bridge_daemon_paths() -> tuple[Path, Path]:
    base = Path(os.environ.get("DELTA_HOME", str(Path.home() / ".delta")))
    base.mkdir(parents=True, exist_ok=True)
    return base / "bridge.pid", base / "bridge.log"


def is_bridge_daemon_running() -> tuple[bool, int | None]:
    pid_file, _ = get_bridge_daemon_paths()
    if not pid_file.exists():
        return False, None
    try:
        import psutil
        pid = int(pid_file.read_text(encoding="utf-8").strip())
        # os.kill(pid, 0) can terminate processes on Windows; use read-only psutil probe.
        proc = psutil.Process(pid)
        if not proc.is_running():
            pid_file.unlink(missing_ok=True)
            return False, None
        cmdline = " ".join(proc.cmdline())
        if cmdline and "delta_os.bridge" not in cmdline:
            pid_file.unlink(missing_ok=True)
            return False, None
        return True, pid
    except (ValueError, OSError, ProcessLookupError, Exception):
        try:
            pid_file.unlink(missing_ok=True)
        except Exception:
            pass
        return False, None


def start_bridge_daemon(hostname: str = "127.0.0.1", port: int = 8765, cors: str = "http://127.0.0.1:*,http://localhost:*") -> dict[str, Any]:
    running, pid = is_bridge_daemon_running()
    if running:
        return {"status": "ALREADY_RUNNING", "pid": pid, "message": f"Bridge already running (PID: {pid})"}
    pid_file, log_file = get_bridge_daemon_paths()
    import subprocess
    cmd = [
        sys.executable,
        "-m",
        "delta_os.bridge",
        "--serve",
        "--host",
        hostname,
        "--port",
        str(port),
        "--cors",
        cors,
    ]
    with open(log_file, "a", encoding="utf-8") as out:
        out.write(f"\n--- DELTA BRIDGE SERVICE BOOT {datetime.now(timezone.utc).isoformat()} ---\n")
        out.flush()
        proc = subprocess.Popen(
            cmd,
            stdout=out,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            start_new_session=True,
            close_fds=True,
        )
    pid_file.write_text(str(proc.pid), encoding="utf-8")
    time.sleep(0.3)
    if proc.poll() is not None:
        pid_file.unlink(missing_ok=True)
        return {"status": "FAILED", "code": proc.returncode, "message": "Bridge daemon failed to start. Check logs."}
    return {"status": "STARTED", "pid": proc.pid, "log": str(log_file)}


def stop_bridge_daemon() -> dict[str, Any]:
    running, pid = is_bridge_daemon_running()
    pid_file, _ = get_bridge_daemon_paths()
    if not running or pid is None:
        if pid_file.exists():
            pid_file.unlink(missing_ok=True)
        return {"status": "NOT_RUNNING", "message": "Bridge is not running."}
    import signal
    import psutil
    try:
        os.kill(pid, signal.SIGTERM)
        for _ in range(15):
            time.sleep(0.2)
            if not psutil.pid_exists(pid):
                break
        else:
            sigkill = getattr(signal, "SIGKILL", None)
            if sigkill is not None:
                os.kill(pid, sigkill)
            elif sys.platform == "win32":
                import subprocess
                subprocess.run(
                    ["taskkill", "/F", "/PID", str(pid)],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    check=False,
                )
            else:
                os.kill(pid, signal.SIGTERM)
    except OSError:
        pass
    if pid_file.exists():
        pid_file.unlink(missing_ok=True)
    return {"status": "STOPPED", "pid": pid, "message": f"Stopped bridge (PID: {pid})."}


def run_network_server(
    hostname: str = "127.0.0.1",
    port: int = 8765,
    cors: str = "http://127.0.0.1:*,http://localhost:*",
    timeout: float | None = None,
    ready_event: Any = None,
    bridge: DeltaBridge | None = None,
    allow_remote: bool = False,
) -> None:
    """Run an authentic asynchronous HTTP/JSON-RPC 2.0 network server for DELTA."""
    if hostname not in ("127.0.0.1", "localhost", "::1") and not allow_remote:
        msg = f"DELTA BRIDGE SECURITY ERROR: Refusing to bind to non-loopback interface '{hostname}' without --allow-remote."
        print(msg, file=sys.stderr)
        if ready_event is not None:
            ready_event.set()
        raise PermissionError(msg)

    try:
        br = bridge if bridge is not None else DeltaBridge()
    except Exception as exc:
        if ready_event is not None:
            ready_event.set()
        print(f"DELTA BRIDGE ERROR: Init failed: {exc}", file=sys.stderr)
        raise

    class BoundHandler(_BridgeHTTPRequestHandler):
        pass

    BoundHandler.bridge = br
    BoundHandler.cors = cors

    class ReusableThreadingHTTPServer(ThreadingHTTPServer):
        allow_reuse_address = True
        daemon_threads = True

    try:
        server = ReusableThreadingHTTPServer((hostname, port), BoundHandler)
    except OSError as exc:
        if ready_event is not None:
            ready_event.set()
        print(f"DELTA BRIDGE ERROR: Bind failed on {hostname}:{port}: {exc}", file=sys.stderr)
        raise

    server.daemon_threads = True

    if ready_event is not None:
        ready_event.set()

    if timeout is not None:
        timer = threading.Timer(timeout, server.shutdown)
        timer.daemon = True
        timer.start()

    try:
        server.serve_forever()
    except (KeyboardInterrupt, SystemExit):
        pass
    finally:
        server.server_close()


def main(argv: list[str] | None = None) -> int:
    """Bridge process entry: HTTP server or stdio IPC loop with fail-closed delivery.

    ``argv`` defaults to ``sys.argv[1:]``. Unknown arguments are tolerated so that
    an embedding harness (pytest, process supervisor, RPC host) cannot abort the
    process before the fail-closed audit-tamper path is evaluated. Argument
    errors must never be able to mask a tampered audit ledger.
    """
    import argparse
    parser = argparse.ArgumentParser(description="DELTA OS Protocol Bridge Server")
    parser.add_argument("--serve", action="store_true", help="Serve JSON-RPC over HTTP")
    parser.add_argument("--stdio", action="store_true", help="Serve JSON-RPC over stdio IPC")
    parser.add_argument("--host", default="127.0.0.1", help="Bind hostname")
    parser.add_argument("--port", type=int, default=8765, help="Port to listen on")
    parser.add_argument("--cors", default="http://127.0.0.1:*,http://localhost:*", help="Allowed CORS origins")
    parser.add_argument("--timeout", type=float, default=None, help="Auto-shutdown timeout in seconds")
    parser.add_argument("--allow-remote", action="store_true", help="Explicitly permit non-loopback network binding")
    args, _ignored = parser.parse_known_args(sys.argv[1:] if argv is None else argv)

    if args.serve:
        try:
            run_network_server(
                hostname=args.host,
                port=args.port,
                cors=args.cors,
                timeout=args.timeout,
                allow_remote=args.allow_remote,
            )
            return 0
        except OSError as exc:
            print(f"DELTA BRIDGE ERROR: Address already in use or bind failed: {exc}", file=sys.stderr)
            return 1
        except Exception as exc:
            print(f"DELTA BRIDGE ERROR: {exc}", file=sys.stderr)
            return 1

    try:
        run_ipc_loop()
    except Exception as exc:
        # Fail-closed delivery: an AuditTamperError halts LOUD with non-zero exit
        if type(exc).__name__ == "AuditTamperError":
            print(f"DELTA BRIDGE HALTED: audit ledger tamper — refusing to boot: {exc}",
                  file=sys.stderr)
            return 2
        raise
    return 0


if __name__ == "__main__":
    raise SystemExit(main())


def handle_command(text: str) -> dict[str, Any]:
    """Audit-gap closure: module-level command entry the doctor probe imports.

    Delegates to DeltaBridge().dispatch (Terminal.handle → typed action model).
    Exists so `from delta_os.bridge import handle_command` is READY, not DEGRADED.
    """
    return DeltaBridge().dispatch(text)
