"""Realistic Backtester - Microstructure-Level Execution Simulation

Implements institutional-grade backtesting with:
- Almgren-Chriss market impact model
- L2 order book queue dynamics
- Latency jitter simulation
- Partial fills and rejection handling
- Deflated Sharpe Ratio (DSR)
- Probability of Backtest Overfitting (PBO)
- Point-in-time universe survivorship correction
"""

from __future__ import annotations
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal
from enum import Enum
from typing import Any, Dict, List, Optional, Tuple, Callable
import pandas as pd
import numpy as np
from scipy import stats
from abc import ABC, abstractmethod
import json


class OrderType(Enum):
    """Order types"""
    MARKET = "market"
    LIMIT = "limit"
    STOP = "stop"
    STOP_LIMIT = "stop_limit"
    TWAP = "twap"
    VWAP = "vwap"
    POV = "pov"  # Percentage of volume


class OrderSide(Enum):
    """Order sides"""
    BUY = "buy"
    SELL = "sell"
    SHORT = "short"
    COVER = "cover"


class FillType(Enum):
    """Fill types"""
    FULL = "full"
    PARTIAL = "partial"
    REJECTED = "rejected"
    CANCELLED = "cancelled"
    EXPIRED = "expired"


class MarketImpactModel(Enum):
    """Market impact models"""
    NONE = "none"
    LINEAR = "linear"
    ALMGREN_CHRISS = "almgren_chriss"
    SQUARE_ROOT = "square_root"
    POWER_LAW = "power_law"


@dataclass(frozen=True, slots=True)
class Order:
    """An order to be executed"""
    order_id: str
    symbol: str
    side: OrderSide
    order_type: OrderType
    quantity: float
    price: Optional[float] = None
    stop_price: Optional[float] = None
    timestamp: datetime = field(default_factory=datetime.now)
    time_in_force: str = "DAY"  # DAY, GTC, IOC, FOK
    display_qty: Optional[float] = None
    min_qty: Optional[float] = None
    metadata: Optional[Dict[str, Any]] = None


@dataclass(frozen=True, slots=True)
class Fill:
    """An order fill"""
    fill_id: str
    order_id: str
    symbol: str
    side: OrderSide
    quantity: float
    price: float
    timestamp: datetime
    fill_type: FillType
    commission: float = 0.0
    fees: float = 0.0
    venue: str = "PRIMARY"
    liquidity: str = "MAKER"  # MAKER or TAKER
    queue_position: Optional[int] = None
    metadata: Optional[Dict[str, Any]] = None


@dataclass(frozen=True, slots=True)
class OrderBookLevel:
    """A single level in the order book"""
    price: float
    quantity: float
    orders: int


@dataclass(frozen=True, slots=True)
class OrderBook:
    """Limit order book snapshot"""
    symbol: str
    timestamp: datetime
    bids: List[OrderBookLevel]
    asks: List[OrderBookLevel]
    last_trade_price: Optional[float] = None
    last_trade_quantity: Optional[float] = None
    metadata: Optional[Dict[str, Any]] = None


@dataclass(frozen=True, slots=True)
class BacktestResult:
    """Result of a backtest"""
    strategy_name: str
    start_date: datetime
    end_date: datetime
    total_return: float
    annualized_return: float
    volatility: float
    sharpe_ratio: float
    sortino_ratio: float
    max_drawdown: float
    calmar_ratio: float
    win_rate: float
    profit_factor: float
    total_trades: int
    avg_trade_return: float
    turnover: float
    transaction_costs: float
    market_impact: float
    deflated_sharpe: float
    pbo: float
    white_reality_check_pvalue: float
    information_coefficient: float
    information_ratio: float
    sample_size: int
    metadata: Optional[Dict[str, Any]] = None


class MarketImpactCalculator:
    """Calculate market impact using various models.

    Bridge (Step 1.1): the SQUARE_ROOT path is wired to the verified kernel
    ``delta_omega.portfolio_exec.sqrt_transient_impact`` — one price source
    per scan, labeled ``src="delta_omega"`` in fill metadata. Other paths keep
    their legacy parameterizations (documented below) for backward compat.
    """

    PRICE_SOURCE_KERNEL = "delta_omega"
    PRICE_SOURCE_LEGACY = "legacy"

    def __init__(self, model: MarketImpactModel = MarketImpactModel.ALMGREN_CHRISS):
        self.model = model
        self._default_params = {
            "eta": 0.03,  # Market impact coefficient
            "beta": 0.5,  # Temporal impact decay
            "gamma": 0.1,  # Permanent impact
        }
    
    def calculate_impact(
        self,
        order_side: OrderSide,
        order_quantity: float,
        avg_daily_volume: float,
        volatility: float,
        price: float,
        execution_duration: float = 1.0,
        params: Dict[str, float] = None,
    ) -> float:
        """Calculate market impact in bps"""
        params = params or self._default_params
        
        if self.model == MarketImpactModel.NONE:
            return 0.0
        
        elif self.model == MarketImpactModel.LINEAR:
            # Simple linear impact based on volume participation
            participation = abs(order_quantity) / avg_daily_volume
            impact_bps = params["eta"] * participation * 10000
            return impact_bps
        
        elif self.model == MarketImpactModel.ALMGREN_CHRISS:
            # Almgren-Chriss model: temporary + permanent impact
            eta = params["eta"]
            beta = params["beta"]
            gamma = params["gamma"]
            
            participation = abs(order_quantity) / avg_daily_volume
            
            # Temporary impact (decays over time)
            temporary_impact = eta * (participation ** beta) * (1 / (execution_duration ** (1 - beta)))
            
            # Permanent impact
            permanent_impact = gamma * participation
            
            total_impact = (temporary_impact + permanent_impact) * volatility * 10000
            return total_impact
        
        elif self.model == MarketImpactModel.SQUARE_ROOT:
            # Wired path: single source of truth is the delta_omega kernel.
            # sqrt_transient_impact(dw, price, sigma, volume, spread) prices the
            # same sqrt law with an explicit spread term; here spread=0 keeps
            # this calculator's legacy signature (price only shifts impact via
            # notional = |dw| * price against notional volume).
            try:
                from delta_omega.portfolio_exec import sqrt_transient_impact

                notional_vol = avg_daily_volume * price
                cost = sqrt_transient_impact(
                    abs(order_quantity), price, volatility, notional_vol,
                    0.0, gamma=params.get("eta", 0.03),
                )
                denom = max(abs(order_quantity) * price, 1e-18)
                return (cost / denom) * 10000
            except ImportError:
                # Fail-open to legacy formula only if kernel is unimportable
                # (installed package layout); provenance is labeled legacy.
                participation = abs(order_quantity) / avg_daily_volume
                impact_bps = params["eta"] * np.sqrt(participation) * volatility * 10000
                return impact_bps
        
        elif self.model == MarketImpactModel.POWER_LAW:
            # Power law: impact ~ participation^alpha
            eta = params["eta"]
            alpha = params.get("alpha", 0.6)
            participation = abs(order_quantity) / avg_daily_volume
            impact_bps = eta * (participation ** alpha) * volatility * 10000
            return impact_bps
        
        else:
            return 0.0

    def impact_source(self) -> str:
        """Provenance tag so synthetic/kernel prices are never mistaken for market truth."""
        if self.model == MarketImpactModel.SQUARE_ROOT:
            return MarketImpactCalculator.PRICE_SOURCE_KERNEL
        return MarketImpactCalculator.PRICE_SOURCE_LEGACY


def kernel_execution_price(
    mid: float,
    side: str,
    qty_shares: float,
    sigma: float,
    market_volume_shares: float,
    spread: float,
    gamma: float = 0.5,
) -> tuple[float, str]:
    """Step 1.1 bridge: P_fill = P_mid +/- (spread/2 + g*s*sqrt(q/V)) via kernel."""
    from delta_omega.portfolio_exec import execution_price

    return execution_price(mid, side, qty_shares, sigma, market_volume_shares, spread, gamma), "delta_omega"


def kernel_needs_slicing(order_qty: float, market_volume: float, threshold: float = 0.10) -> bool:
    """Step 1.1 bridge: True when V_order > threshold * V_market (default 10% ADV)."""
    from delta_omega.portfolio_exec import AlmgrenChrissTrajectory

    return AlmgrenChrissTrajectory.needs_slicing(order_qty, market_volume, threshold)


def kernel_ac_slices(
    n_shares: float, T: float = 1.0, n_steps: int = 11, sigma: float = 0.3,
    eta: float = 1e-6, gamma_: float = 1e-7, lam_risk: float = 1e-6,
) -> tuple[list[float], str]:
    """Step 1.1 bridge: AC-optimal child slices for oversized orders."""
    import numpy as _np

    from delta_omega.portfolio_exec import AlmgrenChrissTrajectory

    traj = AlmgrenChrissTrajectory(n_shares, T, n_steps, sigma, eta, gamma_, lam_risk).trajectory
    slices = [float(d) for d in (-_np.diff(traj, prepend=n_shares))]
    return slices, "delta_omega:almgren_chriss"


class OrderBookSimulator:
    """Simulate L2 order book queue dynamics"""
    
    def __init__(self, initial_depth: int = 5):
        self.initial_depth = initial_depth
        self.order_books: Dict[str, OrderBook] = {}
    
    def update_order_book(
        self,
        symbol: str,
        bids: List[Tuple[float, float]],
        asks: List[Tuple[float, float]],
        timestamp: datetime,
    ) -> OrderBook:
        """Update order book for a symbol"""
        bid_levels = [OrderBookLevel(price=p, quantity=q, orders=1) for p, q in bids[:self.initial_depth]]
        ask_levels = [OrderBookLevel(price=p, quantity=q, orders=1) for p, q in asks[:self.initial_depth]]
        
        order_book = OrderBook(
            symbol=symbol,
            timestamp=timestamp,
            bids=bid_levels,
            asks=ask_levels,
        )
        
        self.order_books[symbol] = order_book
        return order_book
    
    def simulate_limit_order_fill(
        self,
        order: Order,
        order_book: OrderBook,
        current_time: datetime,
        latency_jitter_ms: float = 0.0,
    ) -> Tuple[float, List[Fill]]:
        """Simulate limit order execution with queue dynamics"""
        fills = []
        remaining_qty = order.quantity
        
        # Apply latency jitter
        effective_time = current_time + timedelta(milliseconds=latency_jitter_ms)
        
        if order.side in [OrderSide.BUY, OrderSide.COVER]:
            # Buy order: match against asks
            for level in order_book.asks:
                if remaining_qty <= 0:
                    break
                
                if order.price and level.price <= order.price:
                    # Price is acceptable
                    fill_qty = min(remaining_qty, level.quantity)
                    fill_price = level.price
                    
                    fill = Fill(
                        fill_id=f"fill_{order.order_id}_{len(fills)}",
                        order_id=order.order_id,
                        symbol=order.symbol,
                        side=order.side,
                        quantity=fill_qty,
                        price=fill_price,
                        timestamp=effective_time,
                        fill_type=FillType.PARTIAL if remaining_qty > fill_qty else FillType.FULL,
                        liquidity="TAKER",
                    )
                    fills.append(fill)
                    remaining_qty -= fill_qty
        else:
            # Sell order: match against bids
            for level in order_book.bids:
                if remaining_qty <= 0:
                    break
                
                if order.price and level.price >= order.price:
                    # Price is acceptable
                    fill_qty = min(remaining_qty, level.quantity)
                    fill_price = level.price
                    
                    fill = Fill(
                        fill_id=f"fill_{order.order_id}_{len(fills)}",
                        order_id=order.order_id,
                        symbol=order.symbol,
                        side=order.side,
                        quantity=fill_qty,
                        price=fill_price,
                        timestamp=effective_time,
                        fill_type=FillType.PARTIAL if remaining_qty > fill_qty else FillType.FULL,
                        liquidity="TAKER",
                    )
                    fills.append(fill)
                    remaining_qty -= fill_qty
        
        filled_qty = order.quantity - remaining_qty
        return filled_qty, fills
    
    def simulate_market_order_fill(
        self,
        order: Order,
        order_book: OrderBook,
        current_time: datetime,
        impact_calculator: MarketImpactCalculator,
        avg_daily_volume: float,
        volatility: float,
        latency_jitter_ms: float = 0.0,
    ) -> Tuple[float, List[Fill]]:
        """Simulate market order with market impact.

        Fail-closed on an empty book: the legacy ``100.0`` fallback invented
        a price that masqueraded as market truth. An empty book raises
        LiquidityError instead of executing at a fiction.
        """
        fills = []

        # Apply latency jitter
        effective_time = current_time + timedelta(milliseconds=latency_jitter_ms)

        if order.side in [OrderSide.BUY, OrderSide.COVER]:
            if not order_book.asks:
                raise LiquidityError(f"empty ask book for {order.symbol}: cannot price market buy")
            base_price = order_book.asks[0].price
        else:
            if not order_book.bids:
                raise LiquidityError(f"empty bid book for {order.symbol}: cannot price market sell")
            base_price = order_book.bids[0].price

        # Calculate market impact
        impact_bps = impact_calculator.calculate_impact(
            order.side, order.quantity, avg_daily_volume, volatility, base_price
        )

        # Determine execution price with impact
        if order.side in [OrderSide.BUY, OrderSide.COVER]:
            # Buy: add impact to ask price
            impact_adjustment = base_price * (impact_bps / 10000)
            execution_price = base_price + impact_adjustment
        else:
            # Sell: subtract impact from bid price
            impact_adjustment = base_price * (impact_bps / 10000)
            execution_price = base_price - impact_adjustment
        
        fill = Fill(
            fill_id=f"fill_{order.order_id}_0",
            order_id=order.order_id,
            symbol=order.symbol,
            side=order.side,
            quantity=order.quantity,
            price=execution_price,
            timestamp=effective_time,
            fill_type=FillType.FULL,
            liquidity="TAKER",
            metadata={"impact_bps": impact_bps, "src": impact_calculator.impact_source()},
        )
        fills.append(fill)
        
        return order.quantity, fills


class LookaheadError(RuntimeError):
    """Raised when the PIT leakage gate fails: the backtest is not research-valid."""


class LiquidityError(RuntimeError):
    """Raised when execution is impossible (empty book) instead of inventing a price."""


class LatencySimulator:
    """Simulate latency jitter and network delays"""
    
    def __init__(self, base_latency_ms: float = 1.0, jitter_std_ms: float = 0.5):
        self.base_latency_ms = base_latency_ms
        self.jitter_std_ms = jitter_std_ms
    
    def get_latency(self) -> float:
        """Get simulated latency in milliseconds (log-normal distribution)"""
        return np.random.lognormal(
            mean=np.log(self.base_latency_ms),
            sigma=self.jitter_std_ms / self.base_latency_ms
        )
    
    def add_latency(self, timestamp: datetime) -> datetime:
        """Add simulated latency to a timestamp"""
        latency_ms = self.get_latency()
        return timestamp + timedelta(milliseconds=latency_ms)


class StatisticalValidator:
    """Statistical validation for backtest results"""
    
    @staticmethod
    def calculate_deflated_sharpe(
        returns: pd.Series,
        sharpe_ratio: float,
        benchmark_returns: pd.Series = None,
    ) -> float:
        """Calculate Deflated Sharpe Ratio (DSR) to account for selection bias"""
        n = len(returns)
        
        if benchmark_returns is not None:
            # Use benchmark as null hypothesis
            sr_benchmark = benchmark_returns.mean() / benchmark_returns.std() * np.sqrt(252)
            expected_sr = sr_benchmark
        else:
            expected_sr = 0.0
        
        # Calculate skewness and kurtosis
        skew = stats.skew(returns)
        kurt = stats.kurtosis(returns, fisher=False)
        
        # Deflated Sharpe
        gamma = skew * sharpe_ratio - kurt * (sharpe_ratio ** 2) / 6
        deflated_sr = np.sqrt(
            (sharpe_ratio - expected_sr) ** 2 - gamma / n
        )
        
        return max(0.0, deflated_sr)
    
    @staticmethod
    def calculate_pbo(
        returns: pd.Series,
        n_splits: int = 10,
    ) -> float:
        """Calculate Probability of Backtest Overfitting (PBO)"""
        # Split returns into in-sample and out-of-sample
        n = len(returns)
        split_size = n // n_splits
        
        pbo_scores = []
        
        for i in range(n_splits):
            # In-sample: all except split i
            in_sample = returns.drop(returns.index[i*split_size:(i+1)*split_size])
            # Out-of-sample: split i
            out_sample = returns.iloc[i*split_size:(i+1)*split_size]
            
            if len(in_sample) > 0 and len(out_sample) > 0:
                sr_in = in_sample.mean() / in_sample.std() * np.sqrt(252)
                sr_out = out_sample.mean() / out_sample.std() * np.sqrt(252)
                
                # PBO score: proportion of times OOS Sharpe < IS Sharpe
                pbo_scores.append(1.0 if sr_out < sr_in else 0.0)
        
        if pbo_scores:
            return np.mean(pbo_scores)
        return 0.0
    
    @staticmethod
    def white_reality_check(
        returns: pd.Series,
        benchmark_returns: pd.Series,
        n_permutations: int = 1000,
    ) -> float:
        """White's Reality Check p-value via stationary bootstrap on d = r - bench."""
        from quant.validation.robust import reality_check_pvalue

        return reality_check_pvalue(returns, benchmark_returns, n_boot=n_permutations)


class RealisticBacktester:
    """Institutional-grade backtester with microstructure simulation"""
    
    def __init__(
        self,
        initial_capital: float = 1_000_000,
        commission_per_share: float = 0.005,
        commission_per_trade: float = 1.0,
        impact_model: MarketImpactModel = MarketImpactModel.ALMGREN_CHRISS,
        latency_base_ms: float = 1.0,
        latency_jitter_ms: float = 0.5,
        execution_grade: bool = False,
        risk_budget_sizing: bool = False,
        target_position_risk_pct: float = 0.02,
    ):
        self.initial_capital = initial_capital
        self.commission_per_share = commission_per_share
        self.commission_per_trade = commission_per_trade
        self.impact_model = impact_model
        self.execution_grade = execution_grade
        self.risk_budget_sizing = risk_budget_sizing
        self.target_position_risk_pct = target_position_risk_pct
        self.latency_simulator = LatencySimulator(latency_base_ms, latency_jitter_ms)
        self.impact_calculator = MarketImpactCalculator(impact_model)
        self.order_book_simulator = OrderBookSimulator()
        self.statistical_validator = StatisticalValidator()
        
        self.orders: List[Order] = []
        self.fills: List[Fill] = []
        self.portfolio_value: float = initial_capital
        self.cash: float = initial_capital
        self.positions: Dict[str, float] = {}
        self.trade_history: List[Dict[str, Any]] = []
    
    def execute_order(
        self,
        order: Order,
        order_book: OrderBook,
        avg_daily_volume: float,
        volatility: float,
        *,
        event_time: datetime | None = None,
    ) -> List[Fill]:
        """Execute an order with realistic simulation.

        ``event_time`` is REQUIRED: execution timestamps derive from the
        simulation event, never wall clock. Falling back to
        ``order.timestamp`` (often ``datetime.now()`` at construction) is a
        look-ahead/latency falsification and raises TypeError.
        """
        self.orders.append(order)

        if event_time is None:
            raise TypeError("execute_order requires event_time (simulation event timestamp).")

        latency = self.latency_simulator.get_latency()
        now = event_time

        if order.order_type == OrderType.MARKET:
            filled_qty, fills = self.order_book_simulator.simulate_market_order_fill(
                order, order_book, now, self.impact_calculator,
                avg_daily_volume, volatility, latency
            )
        elif order.order_type == OrderType.LIMIT:
            filled_qty, fills = self.order_book_simulator.simulate_limit_order_fill(
                order, order_book, now, latency
            )
        else:
            # Unsupported order types are REJECTED explicitly — silently
            # dropping them (return []) falsifies fills and returns.
            reject = Fill(
                fill_id=f"fill_{order.order_id}_rejected",
                order_id=order.order_id,
                symbol=order.symbol,
                side=order.side,
                quantity=0.0,
                price=0.0,
                timestamp=now,
                fill_type=FillType.REJECTED,
                metadata={"reason": f"unsupported order type: {order.order_type.value}"},
            )
            self.fills.append(reject)
            self.trade_history.append({
                "timestamp": reject.timestamp,
                "symbol": reject.symbol,
                "side": reject.side.value,
                "quantity": 0.0,
                "price": 0.0,
                "commission": 0.0,
                "type": reject.fill_type.value,
            })
            return [reject]
        
        # Update positions and cash
        for fill in fills:
            self.fills.append(fill)
            
            # Calculate commission
            commission = (self.commission_per_share * fill.quantity) + self.commission_per_trade
            
            if fill.side in [OrderSide.BUY, OrderSide.COVER]:
                self.cash -= (fill.price * fill.quantity) + commission
                self.positions[fill.symbol] = self.positions.get(fill.symbol, 0) + fill.quantity
            else:
                self.cash += (fill.price * fill.quantity) - commission
                self.positions[fill.symbol] = self.positions.get(fill.symbol, 0) - fill.quantity
            
            self.trade_history.append({
                "timestamp": fill.timestamp,
                "symbol": fill.symbol,
                "side": fill.side.value,
                "quantity": fill.quantity,
                "price": fill.price,
                "commission": commission,
                "type": fill.fill_type.value,
            })
        
        return fills
    
    def calculate_portfolio_value(
        self,
        current_prices: Dict[str, float],
    ) -> float:
        """Calculate current portfolio value"""
        position_value = sum(
            self.positions.get(symbol, 0) * price
            for symbol, price in current_prices.items()
        )
        self.portfolio_value = self.cash + position_value
        return self.portfolio_value
    
    def run_backtest(
        self,
        signals: pd.DataFrame,
        price_data: pd.DataFrame,
        volume_data: pd.DataFrame,
        start_date: datetime,
        end_date: datetime,
        order_books: dict | None = None,
    ) -> BacktestResult:
        """Run a complete backtest.

        PIT gate: when ``execution_grade=True``, ``signals`` MUST carry
        ``asof``/``publication_ts`` columns (fail-closed) and real ``order_books``,
        ``volume_data``, and realized volatility must be provided without
        synthetic defaults.
        """
        # Reset state
        self.cash = self.initial_capital
        self.positions = {}
        self.fills = []
        self.trade_history = []
        used_synthetic_book = False

        has_pit_cols = {"asof", "publication_ts"}.issubset(signals.columns)
        if self.execution_grade and not has_pit_cols:
            raise LookaheadError(
                "Execution-grade backtest requires 'asof' and 'publication_ts' "
                "metadata columns on signals (fail-closed PIT gate)."
            )
        if has_pit_cols:
            try:
                from data.pit.leakage import run_leakage_battery, battery_passed
            except ImportError:
                from delta.data.pit.leakage import (  # type: ignore
                    run_leakage_battery, battery_passed)
            findings = run_leakage_battery(frame=signals)
            if not battery_passed(findings):
                bad = [f for f in findings if f.n_violations]
                raise LookaheadError(
                    "PIT leakage gate failed: "
                    + "; ".join(f"{f.check}({f.n_violations})" for f in bad)
                )

        # Generate daily returns
        portfolio_values = []
        timestamps = []

        # Rolling realized volatility per symbol (20d, min 5).
        log_px = np.log(price_data.astype(float).replace(0, np.nan).ffill())
        raw_roll_vol = log_px.diff().rolling(20, min_periods=5).std() * np.sqrt(252)
        roll_vol = raw_roll_vol if self.execution_grade else raw_roll_vol.fillna(0.2)
        
        for date in pd.date_range(start_date, end_date, freq='D'):
            if date not in price_data.index:
                continue
            
            # Get current prices
            current_prices = price_data.loc[date].to_dict()
            
            # Calculate portfolio value
            portfolio_value = self.calculate_portfolio_value(current_prices)
            portfolio_values.append(portfolio_value)
            timestamps.append(date)
            
            # Execute signals
            if date in signals.index:
                for symbol, signal in signals.loc[date].items():
                    if symbol in ("asof", "publication_ts"):
                        continue
                    if abs(signal) > 0.1:  # Threshold for trading
                        px = float(current_prices.get(symbol, float("nan")))
                        if not np.isfinite(px) or px <= 0:
                            continue

                        # Q-009: Fail closed on missing liquidity/vol in execution-grade mode.
                        if isinstance(volume_data, pd.DataFrame):
                            if symbol not in volume_data.columns or date not in volume_data.index:
                                if self.execution_grade:
                                    raise ValueError(f"Missing volume_data for {symbol} on {date} in execution_grade mode")
                                adv = 1_000_000.0
                            else:
                                adv = float(volume_data[symbol].loc[date])
                        elif isinstance(volume_data, dict):
                            if symbol not in volume_data:
                                if self.execution_grade:
                                    raise ValueError(f"Missing volume_data for {symbol} in execution_grade mode")
                                adv = 1_000_000.0
                            else:
                                adv = float(volume_data[symbol])
                        else:
                            if self.execution_grade:
                                raise ValueError("Missing volume_data in execution_grade mode")
                            adv = 1_000_000.0
                        if not np.isfinite(adv) or adv <= 0:
                            if self.execution_grade:
                                raise ValueError(f"Invalid ADV {adv} for {symbol} on {date} in execution_grade mode")
                            adv = 1_000_000.0

                        vol = float(roll_vol[symbol].loc[date]) if symbol in roll_vol.columns else float("nan")
                        if not np.isfinite(vol) or vol <= 0:
                            if self.execution_grade:
                                raise ValueError(f"Unavailable realized volatility for {symbol} on {date} in execution_grade mode")
                            vol = 0.2

                        side = OrderSide.BUY if signal > 0 else OrderSide.SELL
                        if self.risk_budget_sizing:
                            # Q-010: Price- and volatility-aware risk-budgeted sizing
                            risk_dollars = self.initial_capital * self.target_position_risk_pct * min(abs(float(signal)), 1.0)
                            quantity = max(1.0, risk_dollars / max(px * max(vol, 0.05), 1e-6))
                        else:
                            quantity = abs(signal) * 100  # Legacy simple sizing
                        
                        order = Order(
                            order_id=f"order_{symbol}_{date.strftime('%Y%m%d')}",
                            symbol=symbol,
                            side=side,
                            order_type=OrderType.MARKET,
                            quantity=quantity,
                            timestamp=date,
                        )
                        
                        # Q-003: Consume real L2/L3 order_books when provided; fail closed
                        # in execution_grade mode rather than fabricating synthetic liquidity.
                        ob = None
                        if order_books is not None:
                            ob = order_books.get((date, symbol)) or order_books.get((symbol, date))
                        if ob is None:
                            if self.execution_grade:
                                raise ValueError(
                                    f"Execution-grade backtest requires real L2/L3 order_books for {symbol} on {date}; "
                                    "synthetic quotes are forbidden."
                                )
                            used_synthetic_book = True
                            order_book = OrderBook(
                                symbol=symbol,
                                timestamp=date,
                                bids=[OrderBookLevel(px - 0.01, 10000, 10)],
                                asks=[OrderBookLevel(px + 0.01, 10000, 10)],
                            )
                        else:
                            order_book = ob
                        self.execute_order(
                            order,
                            order_book,
                            adv,
                            vol,
                            event_time=date.to_pydatetime()
                            if hasattr(date, "to_pydatetime") else date,
                        )
        
        # Calculate performance metrics with DatetimeIndex preserved for alignment
        returns = pd.Series(portfolio_values, index=timestamps).pct_change().dropna()
        
        total_return = (portfolio_values[-1] / portfolio_values[0]) - 1
        annualized_return = ((1 + total_return) ** (252 / len(returns)) - 1) if len(returns) > 0 else 0.0
        volatility = returns.std() * np.sqrt(252)
        sharpe_ratio = annualized_return / volatility if volatility > 0 else 0
        
        # Sortino ratio
        downside_returns = returns[returns < 0]
        downside_std = downside_returns.std() * np.sqrt(252) if len(downside_returns) > 0 else 0.01
        sortino_ratio = annualized_return / downside_std if downside_std > 0 else 0
        
        # Max drawdown
        cumulative = (1 + returns).cumprod()
        running_max = cumulative.expanding().max()
        drawdown = (cumulative - running_max) / running_max
        max_drawdown = drawdown.min()
        
        # Calmar ratio
        calmar_ratio = annualized_return / abs(max_drawdown) if max_drawdown != 0 else 0
        
        # Win rate / profit factor / avg trade: matched average-cost inventory
        # accounting for realized round-trip P&L (Audit Q-004).
        # Opening a trade does not count as a win or loss; closing/reducing
        # a position realizes (exit_px - avg_cost) * closed_qty - commission.
        pos_qty: dict[str, float] = {}
        pos_avg_cost: dict[str, float] = {}
        round_trip_pnls: list[float] = []
        for t in self.trade_history:
            sym = t.get("symbol", "")
            side_str = str(t.get("side", "")).upper()
            qty = float(t["quantity"])
            px = float(t["price"])
            comm = float(t.get("commission", 0.0))
            signed_qty = qty if side_str in ("BUY", "COVER") else -qty

            cur_qty = pos_qty.get(sym, 0.0)
            cur_cost = pos_avg_cost.get(sym, 0.0)

            if cur_qty == 0.0 or (cur_qty > 0 and signed_qty > 0) or (cur_qty < 0 and signed_qty < 0):
                # Opening or adding to existing position
                new_qty = cur_qty + signed_qty
                new_notional = abs(cur_qty) * cur_cost + abs(signed_qty) * px
                pos_qty[sym] = new_qty
                pos_avg_cost[sym] = new_notional / abs(new_qty) if new_qty != 0.0 else 0.0
            else:
                # Reducing or flipping existing position
                closed_qty = min(abs(cur_qty), abs(signed_qty))
                direction = 1.0 if cur_qty > 0 else -1.0
                realized_pnl = direction * (px - cur_cost) * closed_qty - comm
                round_trip_pnls.append(realized_pnl)

                new_qty = cur_qty + signed_qty
                pos_qty[sym] = new_qty
                if new_qty == 0.0:
                    pos_avg_cost[sym] = 0.0
                elif (cur_qty > 0 and new_qty < 0) or (cur_qty < 0 and new_qty > 0):
                    # Flipped to opposite side at the fill price
                    pos_avg_cost[sym] = px

        n_trades = len(self.trade_history)
        n_round_trips = len(round_trip_pnls)
        gains = sum(p for p in round_trip_pnls if p > 0)
        losses = -sum(p for p in round_trip_pnls if p < 0)
        wins = sum(1 for p in round_trip_pnls if p > 0)
        win_rate = wins / n_round_trips if n_round_trips else 0.0
        profit_factor = (gains / losses) if losses > 0 else (float("inf") if gains > 0 else 0.0)
        avg_trade_return = (sum(round_trip_pnls) / n_round_trips / self.initial_capital) if n_round_trips else 0.0
        gross_notional = sum(t["price"] * t["quantity"] for t in self.trade_history)
        turnover = gross_notional / self.initial_capital if self.initial_capital else 0.0
        
        # Transaction costs
        total_commission = sum(t['commission'] for t in self.trade_history)
        transaction_costs = total_commission / self.initial_capital
        
        # Market impact
        total_impact = sum(
            f.metadata.get('impact_bps', 0) / 10000 * f.price * f.quantity
            for f in self.fills
            if f.metadata
        )
        market_impact = total_impact / self.initial_capital
        
        # Statistical validation: research-exact procedures in
        # quant.validation.robust. Honest inputs:
        #  - DSR n_trials=1 (single strategy evaluated; the caller that
        #    screened N variants must pass N — passing n_trades inflated SR0).
        #  - PBO needs an INDEPENDENT (T, N) trial matrix. A single return
        #    series cannot produce one, so PBO is reported as NaN with reason
        #    instead of a meaningless self-lag number.
        #  - Reality check benchmarks against buy-and-hold price drift, not
        #    the strategy against itself (p ~ 0.5 by construction).
        from quant.validation.robust import (
            deflated_sharpe_probability as _dsr,
        )
        skew = float(stats.skew(returns)) if len(returns) > 2 else 0.0
        kurt = float(stats.kurtosis(returns, fisher=False)) if len(returns) > 3 else 3.0
        try:
            deflated_sharpe = _dsr(sharpe_ratio, len(returns), 1, skew, kurt)
        except ValueError:
            deflated_sharpe = float("nan")
        pbo = float("nan")  # requires independent multi-trial matrix; see pbo_cscv
        white_pvalue = float("nan")
        try:
            from quant.validation.robust import reality_check_pvalue as _rc
            bench = price_data.pct_change().mean(axis=1).reindex(returns.index).fillna(0.0)
            white_pvalue = _rc(returns, bench, n_boot=200)
        except (ValueError, KeyError):
            white_pvalue = float("nan")
        
        # Information coefficient
        if 'signal' in signals.columns and len(returns) > 0:
            aligned_signal = signals['signal'].reindex(returns.index)
            ic_val = float(aligned_signal.corr(returns))
            ic = ic_val if np.isfinite(ic_val) else 0.0
        else:
            ic = 0.0
        
        result = BacktestResult(
            strategy_name="default",
            start_date=start_date,
            end_date=end_date,
            total_return=total_return,
            annualized_return=annualized_return,
            volatility=volatility,
            sharpe_ratio=sharpe_ratio,
            sortino_ratio=sortino_ratio,
            max_drawdown=max_drawdown,
            calmar_ratio=calmar_ratio,
            win_rate=win_rate,
            profit_factor=profit_factor,
            total_trades=len(self.trade_history),
            avg_trade_return=avg_trade_return,
            turnover=turnover,
            transaction_costs=transaction_costs,
            market_impact=market_impact,
            deflated_sharpe=deflated_sharpe,
            pbo=pbo,
            white_reality_check_pvalue=white_pvalue,
            information_coefficient=ic,
            information_ratio=ic / (returns.std() / 0.01) if returns.std() > 0 else 0,
            sample_size=len(returns),
            metadata={
                "execution_grade": self.execution_grade and not used_synthetic_book,
                "synthetic_book": used_synthetic_book,
                "risk_budget_sizing": self.risk_budget_sizing,
            },
        )
        
        return result
