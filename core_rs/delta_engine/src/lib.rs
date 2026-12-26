//! Deterministic event loop, fill/slippage simulator, portfolio ledger, and pre-trade risk gate.

use delta_book::OrderBook;
use delta_types::{
    ClientOrderId, DeltaError, FeeSchedule, Fill, Money, Order, OrderStatus, OrderType, Position,
    Price, Qty, RejectReason, RiskLimits, Side, SymbolId, TimestampNs, SCALE_I128,
};
use std::collections::{HashMap, HashSet, VecDeque};

/// Fail-closed pre-trade risk firewall.
#[derive(Debug, Clone)]
pub struct RiskGate {
    pub limits: RiskLimits,
    pub halted: bool,
    pub halt_reason: Option<String>,
    recent_order_ts_ns: VecDeque<TimestampNs>,
}

impl RiskGate {
    pub fn new(limits: RiskLimits) -> Self {
        Self {
            limits,
            halted: false,
            halt_reason: None,
            recent_order_ts_ns: VecDeque::with_capacity(256),
        }
    }

    pub fn trigger_kill_switch(&mut self, reason: impl Into<String>) {
        self.halted = true;
        self.halt_reason = Some(reason.into());
    }

    pub fn reset_kill_switch(&mut self) {
        self.halted = false;
        self.halt_reason = None;
    }

    /// Validate an order against all risk limits before any fill or network hop.
    pub fn check_order(
        &mut self,
        order: &Order,
        ref_price: Price,
        last_market_ts_ns: Option<TimestampNs>,
        current_pos_qty: Qty,
        current_gross_exposure: Money,
        current_drawdown_bps: i64,
    ) -> Result<(), DeltaError> {
        if self.halted {
            return Err(DeltaError::RiskRejected(RejectReason::KillSwitchActive));
        }

        if order.qty.0 <= 0 {
            return Err(DeltaError::NonPositiveValue("order.qty"));
        }
        if ref_price.0 <= 0 {
            return Err(DeltaError::NonPositiveValue("ref_price"));
        }
        if order.order_type == OrderType::Limit
            && !matches!(order.limit_price, Some(price) if price.0 > 0)
        {
            return Err(DeltaError::InvalidConfig("limit order requires positive limit_price"));
        }
        if let Some(&prev_ns) = self.recent_order_ts_ns.back() {
            if order.ts_ns < prev_ns {
                return Err(DeltaError::OutOfOrderTimestamp { prev_ns, got_ns: order.ts_ns });
            }
        }

        // Stale-data circuit breaker
        if let Some(mkt_ts) = last_market_ts_ns {
            if order.ts_ns < mkt_ts {
                return Err(DeltaError::OutOfOrderTimestamp {
                    prev_ns: mkt_ts,
                    got_ns: order.ts_ns,
                });
            }
            let age = order.ts_ns.saturating_sub(mkt_ts);
            if age > self.limits.max_staleness_ns {
                return Err(DeltaError::RiskRejected(RejectReason::StaleMarketData {
                    age_ns: age,
                    max_ns: self.limits.max_staleness_ns,
                }));
            }
        } else {
            return Err(DeltaError::RiskRejected(RejectReason::NoMarketData));
        }

        // Drawdown circuit breaker
        if current_drawdown_bps > self.limits.max_drawdown_bps {
            self.trigger_kill_switch("max_drawdown_breached");
            return Err(DeltaError::RiskRejected(RejectReason::DrawdownBreached {
                current_bps: current_drawdown_bps,
                max_bps: self.limits.max_drawdown_bps,
            }));
        }

        // Sliding 1-second rate limiter
        let window_start = order.ts_ns.saturating_sub(1_000_000_000);
        while let Some(&front) = self.recent_order_ts_ns.front() {
            if front < window_start {
                self.recent_order_ts_ns.pop_front();
            } else {
                break;
            }
        }
        if self.recent_order_ts_ns.len() >= self.limits.max_orders_per_sec as usize {
            return Err(DeltaError::RiskRejected(RejectReason::RateLimitExceeded {
                max_per_sec: self.limits.max_orders_per_sec,
            }));
        }

        // Max position check
        let signed_delta = Qty(order.qty.0.saturating_mul(order.side.sign()));
        let projected_pos = current_pos_qty.checked_add(signed_delta)?;
        if projected_pos.abs().0 > self.limits.max_position_qty.0 {
            return Err(DeltaError::RiskRejected(RejectReason::MaxPositionExceeded));
        }

        // Max order notional check
        let order_notional = Money::from_price_qty(ref_price, order.qty)?;
        if order_notional.0 > self.limits.max_order_notional.0 {
            return Err(DeltaError::RiskRejected(RejectReason::MaxOrderNotionalExceeded));
        }

        // Max gross exposure check (position-reducing/closing orders do not increase gross exposure)
        let delta_abs_qty = projected_pos.abs().0.saturating_sub(current_pos_qty.abs().0);
        let gross_increase = if delta_abs_qty > 0 {
            Money::from_price_qty(ref_price, Qty(delta_abs_qty))?
        } else {
            Money(0)
        };
        let projected_gross = current_gross_exposure.checked_add(gross_increase)?;
        if projected_gross.0 > self.limits.max_gross_exposure.0 {
            return Err(DeltaError::RiskRejected(RejectReason::MaxGrossExposureExceeded));
        }

        self.recent_order_ts_ns.push_back(order.ts_ns);
        Ok(())
    }
}

const DENSE_SYMBOL_LIMIT: usize = 4096;

#[derive(Debug, Clone, Copy, Default)]
struct SymbolSlot {
    position: Position,
    last_price: Option<Price>,
    cached_mv: i128,
    cached_gross: i128,
}

impl SymbolSlot {
    #[inline]
    fn recompute_mv(&mut self) -> (i128, i128) {
        let q = self.position.qty.0;
        if q == 0 {
            let dm = -self.cached_mv;
            let dg = -self.cached_gross;
            self.cached_mv = 0;
            self.cached_gross = 0;
            return (dm, dg);
        }
        let px = self.last_price.unwrap_or(self.position.avg_entry_price);
        let new_mv = Money::from_price_qty(px, self.position.qty)
            .map(|m| m.0)
            .unwrap_or(self.cached_mv);
        let new_gross = Money::from_price_qty(px, self.position.qty.abs())
            .map(|m| m.0)
            .unwrap_or(self.cached_gross);
        let dm = new_mv - self.cached_mv;
        let dg = new_gross - self.cached_gross;
        self.cached_mv = new_mv;
        self.cached_gross = new_gross;
        (dm, dg)
    }
}

/// Exact fixed-point portfolio ledger tracking cash, positions, realized/unrealized PnL, and drawdown.
#[derive(Debug, Clone)]
pub struct PortfolioLedger {
    pub initial_cash: Money,
    pub cash: Money,
    pub total_fees: Money,
    pub total_slippage: Money,
    dense_slots: Vec<SymbolSlot>,
    sparse_slots: HashMap<SymbolId, SymbolSlot>,
    total_net_mv: i128,
    total_gross_mv: i128,
    pub high_water_mark: Money,
}

impl PortfolioLedger {
    pub fn new(initial_cash: Money) -> Result<Self, DeltaError> {
        if initial_cash.0 <= 0 {
            return Err(DeltaError::NonPositiveValue("initial_cash"));
        }
        Ok(Self {
            initial_cash,
            cash: initial_cash,
            total_fees: Money::ZERO,
            total_slippage: Money::ZERO,
            dense_slots: Vec::with_capacity(16),
            sparse_slots: HashMap::new(),
            total_net_mv: 0,
            total_gross_mv: 0,
            high_water_mark: initial_cash,
        })
    }

    #[inline]
    fn get_slot(&self, symbol_id: SymbolId) -> Option<&SymbolSlot> {
        let idx = symbol_id as usize;
        if idx < DENSE_SYMBOL_LIMIT {
            self.dense_slots.get(idx)
        } else {
            self.sparse_slots.get(&symbol_id)
        }
    }

    #[inline]
    fn get_slot_mut(&mut self, symbol_id: SymbolId) -> &mut SymbolSlot {
        let idx = symbol_id as usize;
        if idx < DENSE_SYMBOL_LIMIT {
            if idx >= self.dense_slots.len() {
                self.dense_slots.resize_with(idx + 1, SymbolSlot::default);
                for (i, slot) in self.dense_slots.iter_mut().enumerate() {
                    slot.position.symbol_id = i as SymbolId;
                }
            }
            &mut self.dense_slots[idx]
        } else {
            self.sparse_slots.entry(symbol_id).or_insert_with(|| SymbolSlot {
                position: Position {
                    symbol_id,
                    ..Position::default()
                },
                ..SymbolSlot::default()
            })
        }
    }

    #[inline]
    pub fn last_price(&self, symbol_id: SymbolId) -> Option<Price> {
        self.get_slot(symbol_id).and_then(|s| s.last_price)
    }

    #[inline]
    pub fn mark_price(&mut self, symbol_id: SymbolId, price: Price) -> Result<(), DeltaError> {
        if price.raw() <= 0 {
            return Err(DeltaError::NonPositiveValue("mark_price"));
        }
        let (dm, dg) = {
            let slot = self.get_slot_mut(symbol_id);
            slot.last_price = Some(price);
            if slot.position.qty.0 == 0 && slot.cached_mv == 0 && slot.cached_gross == 0 {
                (0, 0)
            } else {
                slot.recompute_mv()
            }
        };
        if dm != 0 || dg != 0 {
            self.total_net_mv += dm;
            self.total_gross_mv += dg;
            let eq = self.equity()?;
            if eq.0 > self.high_water_mark.0 {
                self.high_water_mark = eq;
            }
        }
        Ok(())
    }

    #[inline]
    pub fn position_qty(&self, symbol_id: SymbolId) -> Qty {
        self.get_slot(symbol_id)
            .map(|s| s.position.qty)
            .unwrap_or(Qty::ZERO)
    }

    pub fn apply_fill(&mut self, fill: &Fill) -> Result<(), DeltaError> {
        let notional = Money::from_price_qty(fill.fill_price, fill.qty)?;
        match fill.side {
            Side::Buy => {
                self.cash = self.cash.checked_sub(notional)?.checked_sub(fill.fee)?;
            }
            Side::Sell => {
                self.cash = self.cash.checked_add(notional)?.checked_sub(fill.fee)?;
            }
        }
        self.total_fees = self.total_fees.checked_add(fill.fee)?;
        self.total_slippage = self.total_slippage.checked_add(fill.slippage)?;

        let (dm, dg) = {
            let slot = self.get_slot_mut(fill.symbol_id);
            if slot.last_price.is_none() {
                slot.last_price = Some(fill.fill_price);
            }
            let pos = &mut slot.position;
            let signed_qty = fill.qty.0.saturating_mul(fill.side.sign());
            let old_qty = pos.qty.0;
            let new_qty = old_qty + signed_qty;

            if old_qty == 0 || (old_qty > 0 && signed_qty > 0) || (old_qty < 0 && signed_qty < 0) {
                let abs_old = old_qty.abs() as i128;
                let abs_add = signed_qty.abs() as i128;
                let abs_new = abs_old + abs_add;
                if abs_new > 0 {
                    let weighted = (pos.avg_entry_price.0 as i128) * abs_old
                        + (fill.fill_price.0 as i128) * abs_add;
                    pos.avg_entry_price = Price((weighted / abs_new) as i64);
                }
            } else {
                let closed = old_qty.abs().min(signed_qty.abs());
                let dir = if old_qty > 0 { 1_i128 } else { -1_i128 };
                let price_diff = (fill.fill_price.0 as i128) - (pos.avg_entry_price.0 as i128);
                let pnl_raw = (price_diff * (closed as i128) * dir) / SCALE_I128;
                pos.realized_pnl = pos.realized_pnl.checked_add(Money(pnl_raw))?;

                if new_qty == 0 {
                    pos.avg_entry_price = Price::ZERO;
                } else if (old_qty > 0 && new_qty < 0) || (old_qty < 0 && new_qty > 0) {
                    pos.avg_entry_price = fill.fill_price;
                }
            }
            pos.qty = Qty(new_qty);
            slot.recompute_mv()
        };

        self.total_net_mv += dm;
        self.total_gross_mv += dg;

        let eq = self.equity()?;
        if eq.0 > self.high_water_mark.0 {
            self.high_water_mark = eq;
        }
        Ok(())
    }

    #[inline]
    pub fn gross_exposure(&self) -> Result<Money, DeltaError> {
        Ok(Money(self.total_gross_mv))
    }

    #[inline]
    pub fn net_exposure(&self) -> Result<Money, DeltaError> {
        Ok(Money(self.total_net_mv))
    }

    pub fn unrealized_pnl(&self) -> Result<Money, DeltaError> {
        let mut total = Money::ZERO;
        for slot in self.dense_slots.iter().chain(self.sparse_slots.values()) {
            let pos = &slot.position;
            if pos.qty.0 == 0 {
                continue;
            }
            let px = slot.last_price.unwrap_or(pos.avg_entry_price);
            let diff = (px.0 as i128) - (pos.avg_entry_price.0 as i128);
            let upnl = diff
                .checked_mul(pos.qty.0 as i128)
                .ok_or(DeltaError::ArithmeticOverflow("unrealized_pnl"))?
                / SCALE_I128;
            total = total.checked_add(Money(upnl))?;
        }
        Ok(total)
    }

    #[inline]
    pub fn equity(&self) -> Result<Money, DeltaError> {
        self.cash.checked_add(Money(self.total_net_mv))
    }

    #[inline]
    pub fn drawdown_bps(&self) -> Result<i64, DeltaError> {
        if self.high_water_mark.0 <= 0 {
            return Ok(0);
        }
        let eq = self.equity()?;
        if eq.0 >= self.high_water_mark.0 {
            return Ok(0);
        }
        let dd = ((self.high_water_mark.0 - eq.0) * 10_000) / self.high_water_mark.0;
        Ok(dd as i64)
    }
}

/// Deterministic execution simulator enforcing strict causality and order idempotency.
#[derive(Debug, Clone)]
pub struct ExecutionSimulator {
    pub fee_schedule: FeeSchedule,
    pub slippage_bps: i64,
    pub cancel_replace_latency_ns: i64,
    pub borrow_rate_bps_per_day: i64,
    pub risk_gate: RiskGate,
    pub ledger: PortfolioLedger,
    seen_order_ids: HashSet<ClientOrderId>,
    order_statuses: HashMap<ClientOrderId, OrderStatus>,
    dense_last_ts: Vec<Option<TimestampNs>>,
    sparse_last_ts: HashMap<SymbolId, TimestampNs>,
    global_last_ts_ns: Option<TimestampNs>,
    pub fills: Vec<Fill>,
}

impl ExecutionSimulator {
    pub fn new(
        initial_cash: Money,
        limits: RiskLimits,
        fee_bps: i64,
        slippage_bps: i64,
    ) -> Result<Self, DeltaError> {
        if fee_bps < 0 || slippage_bps < 0 {
            return Err(DeltaError::NegativeValue("fee_bps_or_slippage_bps"));
        }
        Ok(Self {
            fee_schedule: FeeSchedule {
                maker_bps: fee_bps,
                taker_bps: fee_bps,
            },
            slippage_bps,
            cancel_replace_latency_ns: 0,
            borrow_rate_bps_per_day: 0,
            risk_gate: RiskGate::new(limits),
            ledger: PortfolioLedger::new(initial_cash)?,
            seen_order_ids: HashSet::new(),
            order_statuses: HashMap::new(),
            dense_last_ts: Vec::with_capacity(16),
            sparse_last_ts: HashMap::new(),
            global_last_ts_ns: None,
            fills: Vec::new(),
        })
    }

    pub fn with_microstructure_params(
        mut self,
        cancel_replace_latency_ns: i64,
        borrow_rate_bps_per_day: i64,
    ) -> Result<Self, DeltaError> {
        if cancel_replace_latency_ns < 0 || borrow_rate_bps_per_day < 0 {
            return Err(DeltaError::NegativeValue("microstructure_params"));
        }
        self.cancel_replace_latency_ns = cancel_replace_latency_ns;
        self.borrow_rate_bps_per_day = borrow_rate_bps_per_day;
        Ok(self)
    }

    /// Accrue daily short-borrow fee on short notional exposure.
    pub fn accrue_borrow_cost(&mut self, short_notional: Money) -> Result<Money, DeltaError> {
        if short_notional.0 <= 0 || self.borrow_rate_bps_per_day <= 0 {
            return Ok(Money::ZERO);
        }
        let fee = short_notional.apply_bps(self.borrow_rate_bps_per_day)?;
        self.ledger.cash = self.ledger.cash.checked_sub(fee)?;
        self.ledger.total_fees = self.ledger.total_fees.checked_add(fee)?;
        Ok(fee)
    }

    pub fn order_status(&self, client_order_id: ClientOrderId) -> Option<OrderStatus> {
        self.order_statuses.get(&client_order_id).copied()
    }

    #[inline]
    pub fn on_market_price(
        &mut self,
        symbol_id: SymbolId,
        ts_ns: TimestampNs,
        price: Price,
    ) -> Result<(), DeltaError> {
        if price.0 <= 0 {
            return Err(DeltaError::NonPositiveValue("market_price"));
        }
        if let Some(prev) = self.global_last_ts_ns {
            if ts_ns < prev {
                return Err(DeltaError::OutOfOrderTimestamp {
                    prev_ns: prev,
                    got_ns: ts_ns,
                });
            }
        }
        self.global_last_ts_ns = Some(ts_ns);
        let idx = symbol_id as usize;
        if idx < DENSE_SYMBOL_LIMIT {
            if idx >= self.dense_last_ts.len() {
                self.dense_last_ts.resize(idx + 1, None);
            }
            self.dense_last_ts[idx] = Some(ts_ns);
        } else {
            self.sparse_last_ts.insert(symbol_id, ts_ns);
        }
        self.ledger.mark_price(symbol_id, price)
    }

    pub fn submit_order(&mut self, order: Order) -> Result<Option<Fill>, DeltaError> {
        self.submit_order_with_book(order, None)
    }

    /// Submit order with optional L2 OrderBook for impact VWAP and partial-fill simulation.
    pub fn submit_order_with_book(
        &mut self,
        order: Order,
        book: Option<&OrderBook>,
    ) -> Result<Option<Fill>, DeltaError> {
        if !self.seen_order_ids.insert(order.client_order_id) {
            return Err(DeltaError::DuplicateOrderId(order.client_order_id));
        }
        let mkt_px = self
            .ledger
            .last_price(order.symbol_id)
            .ok_or_else(|| {
                self.order_statuses
                    .insert(order.client_order_id, OrderStatus::Rejected);
                DeltaError::RiskRejected(RejectReason::NoMarketData)
            })?;
        let idx = order.symbol_id as usize;
        let last_ts = if idx < DENSE_SYMBOL_LIMIT {
            self.dense_last_ts.get(idx).copied().flatten()
        } else {
            self.sparse_last_ts.get(&order.symbol_id).copied()
        };
        let cur_qty = self.ledger.position_qty(order.symbol_id);
        let gross = self.ledger.gross_exposure()?;
        let dd_bps = self.ledger.drawdown_bps()?;

        if let Err(e) = self
            .risk_gate
            .check_order(&order, mkt_px, last_ts, cur_qty, gross, dd_bps)
        {
            self.order_statuses
                .insert(order.client_order_id, OrderStatus::Rejected);
            return Err(e);
        }

        // Limit order price check against current market price
        let is_maker = if order.order_type == OrderType::Limit {
            if let Some(limit_px) = order.limit_price {
                let marketable = match order.side {
                    Side::Buy => limit_px.0 >= mkt_px.0,
                    Side::Sell => limit_px.0 <= mkt_px.0,
                };
                if !marketable {
                    self.order_statuses
                        .insert(order.client_order_id, OrderStatus::New);
                    return Ok(None);
                }
                false
            } else {
                self.order_statuses
                    .insert(order.client_order_id, OrderStatus::Rejected);
                return Err(DeltaError::InvalidConfig("limit order missing limit_price"));
            }
        } else {
            false
        };

        // Determine fill price and fillable quantity (L2 book impact if supplied, else bps slippage)
        let (fill_qty, fill_price, slippage_cost) = if let Some(ob) = book {
            match ob.estimate_fill_price(order.side, order.qty) {
                Ok(vwap_px) => {
                    let slip = Money(
                        ((vwap_px.0 as i128 - mkt_px.0 as i128).abs() * order.qty.0 as i128) / SCALE_I128,
                    );
                    (order.qty, vwap_px, slip)
                }
                Err(DeltaError::BookEmpty) => {
                    self.order_statuses
                        .insert(order.client_order_id, OrderStatus::Canceled);
                    return Ok(None);
                }
                Err(e) => return Err(e),
            }
        } else {
            let slip_delta = (mkt_px.0 as i128 * self.slippage_bps as i128) / 10_000;
            let fill_px_raw = match order.side {
                Side::Buy => (mkt_px.0 as i128) + slip_delta,
                Side::Sell => ((mkt_px.0 as i128) - slip_delta).max(1),
            };
            let fill_px_raw = i64::try_from(fill_px_raw)
                .map_err(|_| DeltaError::ArithmeticOverflow("slippage fill price"))?;
            (
                order.qty,
                Price(fill_px_raw),
                Money((slip_delta * order.qty.0 as i128) / SCALE_I128),
            )
        };

        // A marketable reference quote does not authorize a worse execution
        // price than the client's limit (including modeled impact/slippage).
        if order.order_type == OrderType::Limit {
            if let Some(limit) = order.limit_price {
                let beyond_limit = match order.side {
                    Side::Buy => fill_price.0 > limit.0,
                    Side::Sell => fill_price.0 < limit.0,
                };
                if beyond_limit {
                    self.order_statuses.insert(order.client_order_id, OrderStatus::Canceled);
                    return Ok(None);
                }
            }
        }

        let execution_notional = Money::from_price_qty(fill_price, fill_qty)?;
        let signed_fill_delta = Qty(fill_qty.0.saturating_mul(order.side.sign()));
        let projected_fill_pos = cur_qty.checked_add(signed_fill_delta)?;
        let fill_delta_abs = projected_fill_pos.abs().0.saturating_sub(cur_qty.abs().0);
        let gross_increase = if fill_delta_abs > 0 {
            Money::from_price_qty(fill_price, Qty(fill_delta_abs))?
        } else {
            Money(0)
        };
        let rejection = if execution_notional.0 > self.risk_gate.limits.max_order_notional.0 {
            Some(RejectReason::MaxOrderNotionalExceeded)
        } else if gross.checked_add(gross_increase)?.0 > self.risk_gate.limits.max_gross_exposure.0 {
            Some(RejectReason::MaxGrossExposureExceeded)
        } else {
            None
        };
        if let Some(reason) = rejection {
            self.order_statuses.insert(order.client_order_id, OrderStatus::Rejected);
            return Err(DeltaError::RiskRejected(reason));
        }

        let fee_bps = if is_maker {
            self.fee_schedule.maker_bps
        } else {
            self.fee_schedule.taker_bps
        };
        let notional = Money::from_price_qty(fill_price, fill_qty)?;
        let fee = notional.apply_bps(fee_bps)?;

        let fill = Fill {
            client_order_id: order.client_order_id,
            symbol_id: order.symbol_id,
            ts_ns: order.ts_ns,
            side: order.side,
            qty: fill_qty,
            fill_price,
            fee,
            slippage: slippage_cost,
        };

        self.ledger.apply_fill(&fill)?;
        self.order_statuses
            .insert(order.client_order_id, OrderStatus::Filled);
        self.fills.push(fill);
        Ok(Some(fill))
    }
}

#[derive(Debug, Clone)]
pub struct BatchBacktestResult {
    pub equity_curve: Vec<f64>,
    pub final_equity: f64,
    pub total_fees: f64,
    pub total_slippage: f64,
    pub fill_count: usize,
    pub max_drawdown_bps: i64,
}

/// High-throughput causal batch backtest over contiguous multi-symbol slices.
#[allow(clippy::too_many_arguments)]
pub fn run_multi_asset_backtest(
    timestamps_ns: &[i64],
    symbol_ids: &[u32],
    closes: &[f64],
    target_positions: &[f64],
    initial_cash: f64,
    fee_bps: i64,
    slippage_bps: i64,
    limits: RiskLimits,
) -> Result<BatchBacktestResult, DeltaError> {
    if timestamps_ns.len() != symbol_ids.len()
        || timestamps_ns.len() != closes.len()
        || closes.len() != target_positions.len()
    {
        return Err(DeltaError::InvalidConfig(
            "timestamps_ns, symbol_ids, closes, and target_positions must have equal length",
        ));
    }
    let mut sim = ExecutionSimulator::new(
        Money::from_f64(initial_cash)?,
        limits,
        fee_bps,
        slippage_bps,
    )?;
    let mut equity_curve = Vec::with_capacity(closes.len());
    let mut max_dd_bps: i64 = 0;
    let mut next_order_id: u64 = 1;

    for i in 0..closes.len() {
        let ts = timestamps_ns[i];
        let sym = symbol_ids[i];
        let px = Price::from_f64_positive(closes[i])?;
        let target = Qty::from_f64(target_positions[i])?;

        sim.on_market_price(sym, ts, px)?;
        let cur_qty = sim.ledger.position_qty(sym);
        let delta = target.checked_sub(cur_qty)?;

        if delta.0 != 0 && !sim.risk_gate.halted {
            let side = if delta.0 > 0 { Side::Buy } else { Side::Sell };
            let order = Order {
                client_order_id: next_order_id,
                symbol_id: sym,
                ts_ns: ts,
                side,
                order_type: OrderType::Market,
                tif: delta_types::TimeInForce::Ioc,
                qty: delta.abs(),
                limit_price: None,
            };
            next_order_id += 1;
            let _ = sim.submit_order(order);
        }

        let eq = sim.ledger.equity()?;
        if eq.0 < sim.ledger.high_water_mark.0 && sim.ledger.high_water_mark.0 > 0 {
            let dd = ((sim.ledger.high_water_mark.0 - eq.0) * 10_000)
                / sim.ledger.high_water_mark.0;
            if dd as i64 > max_dd_bps {
                max_dd_bps = dd as i64;
            }
        }
        equity_curve.push(eq.to_f64());
    }

    Ok(BatchBacktestResult {
        final_equity: sim.ledger.equity()?.to_f64(),
        total_fees: sim.ledger.total_fees.to_f64(),
        total_slippage: sim.ledger.total_slippage.to_f64(),
        fill_count: sim.fills.len(),
        max_drawdown_bps: max_dd_bps,
        equity_curve,
    })
}

/// High-throughput causal batch backtest over contiguous single-symbol slices.
pub fn run_signal_backtest(
    timestamps_ns: &[i64],
    closes: &[f64],
    target_positions: &[f64],
    initial_cash: f64,
    fee_bps: i64,
    slippage_bps: i64,
    limits: RiskLimits,
) -> Result<BatchBacktestResult, DeltaError> {
    if timestamps_ns.len() != closes.len() || closes.len() != target_positions.len() {
        return Err(DeltaError::InvalidConfig(
            "timestamps_ns, closes, and target_positions must have equal length",
        ));
    }
    let mut sim = ExecutionSimulator::new(
        Money::from_f64(initial_cash)?,
        limits,
        fee_bps,
        slippage_bps,
    )?;
    let mut equity_curve = Vec::with_capacity(closes.len());
    let mut max_dd_bps: i64 = 0;
    let mut next_order_id: u64 = 1;

    for i in 0..closes.len() {
        let ts = timestamps_ns[i];
        let px = Price::from_f64_positive(closes[i])?;
        let target = Qty::from_f64(target_positions[i])?;

        sim.on_market_price(0, ts, px)?;
        let cur_qty = sim.ledger.position_qty(0);
        let delta = target.checked_sub(cur_qty)?;

        if delta.0 != 0 && !sim.risk_gate.halted {
            let side = if delta.0 > 0 { Side::Buy } else { Side::Sell };
            let order = Order {
                client_order_id: next_order_id,
                symbol_id: 0,
                ts_ns: ts,
                side,
                order_type: OrderType::Market,
                tif: delta_types::TimeInForce::Ioc,
                qty: delta.abs(),
                limit_price: None,
            };
            next_order_id += 1;
            let _ = sim.submit_order(order);
        }

        let eq = sim.ledger.equity()?;
        if eq.0 < sim.ledger.high_water_mark.0 && sim.ledger.high_water_mark.0 > 0 {
            let dd = ((sim.ledger.high_water_mark.0 - eq.0) * 10_000)
                / sim.ledger.high_water_mark.0;
            if dd as i64 > max_dd_bps {
                max_dd_bps = dd as i64;
            }
        }
        equity_curve.push(eq.to_f64());
    }

    Ok(BatchBacktestResult {
        final_equity: sim.ledger.equity()?.to_f64(),
        total_fees: sim.ledger.total_fees.to_f64(),
        total_slippage: sim.ledger.total_slippage.to_f64(),
        fill_count: sim.fills.len(),
        max_drawdown_bps: max_dd_bps,
        equity_curve,
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn duplicate_order_id_rejected() {
        let mut sim =
            ExecutionSimulator::new(Money::from_f64(100_000.0).unwrap(), RiskLimits::default(), 5, 2)
                .unwrap();
        sim.on_market_price(0, 1_000, Price::from_f64(100.0).unwrap())
            .unwrap();
        let order = Order {
            client_order_id: 42,
            symbol_id: 0,
            ts_ns: 1_001,
            side: Side::Buy,
            order_type: OrderType::Market,
            tif: delta_types::TimeInForce::Ioc,
            qty: Qty::from_f64(10.0).unwrap(),
            limit_price: None,
        };
        assert!(sim.submit_order(order).unwrap().is_some());
        assert!(matches!(
            sim.submit_order(order),
            Err(DeltaError::DuplicateOrderId(42))
        ));
    }

    #[test]
    fn kill_switch_blocks_orders() {
        let mut sim =
            ExecutionSimulator::new(Money::from_f64(100_000.0).unwrap(), RiskLimits::default(), 5, 2)
                .unwrap();
        sim.on_market_price(0, 1_000, Price::from_f64(100.0).unwrap())
            .unwrap();
        sim.risk_gate.trigger_kill_switch("manual halt");
        let order = Order {
            client_order_id: 1,
            symbol_id: 0,
            ts_ns: 1_001,
            side: Side::Buy,
            order_type: OrderType::Market,
            tif: delta_types::TimeInForce::Ioc,
            qty: Qty::from_f64(1.0).unwrap(),
            limit_price: None,
        };
        assert!(matches!(
            sim.submit_order(order),
            Err(DeltaError::RiskRejected(_))
        ));
    }

    #[test]
    fn risk_gate_enforces_rate_limit_staleness_and_multi_asset() {
        let limits = RiskLimits {
            max_orders_per_sec: 3,
            max_staleness_ns: 1_000,
            ..RiskLimits::default()
        };
        let mut sim =
            ExecutionSimulator::new(Money::from_f64(1_000_000.0).unwrap(), limits, 5, 2).unwrap();
        sim.on_market_price(0, 10_000, Price::from_f64(100.0).unwrap())
            .unwrap();

        for i in 1..=3_u64 {
            let o = Order {
                client_order_id: i,
                symbol_id: 0,
                ts_ns: 10_100 + i as i64,
                side: Side::Buy,
                order_type: OrderType::Market,
                tif: delta_types::TimeInForce::Ioc,
                qty: Qty::from_f64(1.0).unwrap(),
                limit_price: None,
            };
            assert!(sim.submit_order(o).unwrap().is_some());
        }
        // 4th order within 1 second must be rejected
        let o4 = Order {
            client_order_id: 4,
            symbol_id: 0,
            ts_ns: 10_200,
            side: Side::Buy,
            order_type: OrderType::Market,
            tif: delta_types::TimeInForce::Ioc,
            qty: Qty::from_f64(1.0).unwrap(),
            limit_price: None,
        };
        assert!(matches!(sim.submit_order(o4), Err(DeltaError::RiskRejected(_))));
        assert_eq!(sim.order_status(4), Some(OrderStatus::Rejected));

        // Stale timestamp must be rejected
        let o_stale = Order {
            client_order_id: 5,
            symbol_id: 0,
            ts_ns: 2_000_000_000,
            side: Side::Buy,
            order_type: OrderType::Market,
            tif: delta_types::TimeInForce::Ioc,
            qty: Qty::from_f64(1.0).unwrap(),
            limit_price: None,
        };
        assert!(matches!(
            sim.submit_order(o_stale),
            Err(DeltaError::RiskRejected(_))
        ));

        // Multi-asset backtest across 2 symbols
        let ts = [100_i64, 100, 200, 200];
        let syms = [0_u32, 1, 0, 1];
        let px = [100.0, 200.0, 102.0, 198.0];
        let tgt = [10.0, -5.0, 10.0, -5.0];
        let res = run_multi_asset_backtest(&ts, &syms, &px, &tgt, 100_000.0, 5, 2, RiskLimits::default())
            .unwrap();
        assert_eq!(res.fill_count, 2);
        assert!(res.final_equity > 100_000.0);
    }

    #[test]
    fn risk_gate_100k_rejections_and_negative_position_parity() {
        let mut gate = RiskGate::new(RiskLimits::default());
        gate.trigger_kill_switch("storm_test");
        let order = Order {
            client_order_id: 1,
            symbol_id: 0,
            ts_ns: 1_000,
            side: Side::Buy,
            order_type: OrderType::Market,
            tif: delta_types::TimeInForce::Ioc,
            qty: Qty::from_f64(1.0).unwrap(),
            limit_price: None,
        };
        let px = Price::from_f64(100.0).unwrap();
        for _ in 0..100_000 {
            assert!(matches!(
                gate.check_order(&order, px, Some(999), Qty::ZERO, Money::ZERO, 0),
                Err(DeltaError::RiskRejected(RejectReason::KillSwitchActive))
            ));
        }
        // Negative position MV parity with Money::from_price_qty
        let mut slot = SymbolSlot::default();
        slot.position.qty = Qty::from_f64(-12.3456).unwrap();
        slot.last_price = Some(Price::from_f64(99.99).unwrap());
        let (dm, dg) = slot.recompute_mv();
        let expected = Money::from_price_qty(slot.last_price.unwrap(), slot.position.qty).unwrap().0;
        assert_eq!(dm, expected);
        assert_eq!(dg, expected.abs());
    }

    #[test]
    fn risk_gate_allows_position_closing_order_at_gross_limit() {
        let limits = RiskLimits {
            max_gross_exposure: Money::from_f64(10_000.0).unwrap(),
            ..Default::default()
        };
        let mut gate = RiskGate::new(limits);
        let px = Price::from_f64(100.0).unwrap();
        let cur_pos = Qty::from_f64(100.0).unwrap();
        let cur_gross = Money::from_f64(10_000.0).unwrap();

        // Position-closing sell at gross limit must succeed
        let close_order = Order {
            client_order_id: 1,
            symbol_id: 0,
            ts_ns: 1_000,
            side: Side::Sell,
            order_type: OrderType::Market,
            tif: delta_types::TimeInForce::Ioc,
            qty: Qty::from_f64(100.0).unwrap(),
            limit_price: None,
        };
        assert!(gate.check_order(&close_order, px, Some(999), cur_pos, cur_gross, 0).is_ok());

        // Exposure-increasing buy at gross limit must still be rejected
        let open_order = Order {
            client_order_id: 2,
            symbol_id: 0,
            ts_ns: 2_000,
            side: Side::Buy,
            order_type: OrderType::Market,
            tif: delta_types::TimeInForce::Ioc,
            qty: Qty::from_f64(1.0).unwrap(),
            limit_price: None,
        };
        assert!(matches!(
            gate.check_order(&open_order, px, Some(1_999), cur_pos, cur_gross, 0),
            Err(DeltaError::RiskRejected(RejectReason::MaxGrossExposureExceeded))
        ));
    }
}
