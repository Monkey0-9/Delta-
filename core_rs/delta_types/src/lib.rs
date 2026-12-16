//! Canonical fixed-point primitives, timestamps, market events, orders, fills, and risk limits.

use serde::{Deserialize, Serialize};
use std::fmt;

/// Fixed-point scaling factor: 10^8 (8 decimal places, matching satoshi/sub-pip precision).
pub const SCALE: i64 = 100_000_000;
pub const SCALE_I128: i128 = 100_000_000;
pub const SCALE_F64: f64 = 100_000_000.0;
const MAX_I64_F64_BOUND: f64 = 9_223_372_036_854_775_808.0;

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
pub enum RejectReason {
    KillSwitchActive,
    NoMarketData,
    StaleMarketData { age_ns: i64, max_ns: i64 },
    DrawdownBreached { current_bps: i64, max_bps: i64 },
    RateLimitExceeded { max_per_sec: u32 },
    MaxPositionExceeded,
    MaxOrderNotionalExceeded,
    MaxGrossExposureExceeded,
}

impl fmt::Display for RejectReason {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::KillSwitchActive => write!(f, "kill_switch_active"),
            Self::NoMarketData => write!(f, "no market data observed prior to order"),
            Self::StaleMarketData { age_ns, max_ns } => {
                write!(f, "stale market data: age={age_ns}ns > max={max_ns}ns")
            }
            Self::DrawdownBreached { current_bps, max_bps } => {
                write!(f, "max drawdown breached: {current_bps}bps > {max_bps}bps")
            }
            Self::RateLimitExceeded { max_per_sec } => {
                write!(f, "order rate limit exceeded: >= {max_per_sec} orders/sec")
            }
            Self::MaxPositionExceeded => write!(f, "projected position exceeds max"),
            Self::MaxOrderNotionalExceeded => write!(f, "order notional exceeds max"),
            Self::MaxGrossExposureExceeded => write!(f, "projected gross exposure exceeds max"),
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
pub enum DeltaError {
    InvalidFloat(&'static str),
    NegativeValue(&'static str),
    NonPositiveValue(&'static str),
    ArithmeticOverflow(&'static str),
    OutOfOrderTimestamp { prev_ns: i64, got_ns: i64 },
    DuplicateOrderId(u64),
    RiskRejected(RejectReason),
    InvalidConfig(&'static str),
    BookEmpty,
}

impl fmt::Display for DeltaError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::InvalidFloat(ctx) => write!(f, "invalid floating-point input (NaN/Inf): {ctx}"),
            Self::NegativeValue(ctx) => write!(f, "negative value not allowed: {ctx}"),
            Self::NonPositiveValue(ctx) => write!(f, "non-positive value not allowed: {ctx}"),
            Self::ArithmeticOverflow(ctx) => write!(f, "fixed-point arithmetic overflow: {ctx}"),
            Self::OutOfOrderTimestamp { prev_ns, got_ns } => {
                write!(f, "out-of-order timestamp: prev={prev_ns}ns, got={got_ns}ns")
            }
            Self::DuplicateOrderId(id) => write!(f, "duplicate client_order_id: {id}"),
            Self::RiskRejected(reason) => write!(f, "pre-trade risk rejected: {reason}"),
            Self::InvalidConfig(ctx) => write!(f, "invalid configuration: {ctx}"),
            Self::BookEmpty => write!(f, "order book has no liquidity on requested side"),
        }
    }
}

impl std::error::Error for DeltaError {}

/// Nanoseconds since Unix epoch.
pub type TimestampNs = i64;
pub type SymbolId = u32;
pub type ClientOrderId = u64;

/// Fixed-point price scaled by `SCALE` (10^8).
#[derive(Debug, Clone, Copy, PartialEq, Eq, PartialOrd, Ord, Hash, Serialize, Deserialize, Default)]
#[repr(transparent)]
pub struct Price(pub i64);

impl Price {
    pub const ZERO: Self = Self(0);

    pub fn from_f64(val: f64) -> Result<Self, DeltaError> {
        if !val.is_finite() {
            return Err(DeltaError::InvalidFloat("price"));
        }
        if val < 0.0 {
            return Err(DeltaError::NegativeValue("price"));
        }
        let scaled = (val * SCALE_F64).round();
        if scaled >= MAX_I64_F64_BOUND || scaled < i64::MIN as f64 {
            return Err(DeltaError::ArithmeticOverflow("price::from_f64"));
        }
        Ok(Self(scaled as i64))
    }

    pub fn from_f64_positive(val: f64) -> Result<Self, DeltaError> {
        let p = Self::from_f64(val)?;
        if p.0 <= 0 {
            return Err(DeltaError::NonPositiveValue("price"));
        }
        Ok(p)
    }

    #[inline]
    pub fn to_f64(self) -> f64 {
        self.0 as f64 / SCALE_F64
    }

    #[inline]
    pub fn raw(self) -> i64 {
        self.0
    }
}

/// Signed fixed-point quantity scaled by `SCALE` (10^8). Positive = long/buy, negative = short/sell.
#[derive(Debug, Clone, Copy, PartialEq, Eq, PartialOrd, Ord, Hash, Serialize, Deserialize, Default)]
#[repr(transparent)]
pub struct Qty(pub i64);

impl Qty {
    pub const ZERO: Self = Self(0);

    pub fn from_f64(val: f64) -> Result<Self, DeltaError> {
        if !val.is_finite() {
            return Err(DeltaError::InvalidFloat("qty"));
        }
        let scaled = (val * SCALE_F64).round();
        if scaled >= MAX_I64_F64_BOUND || scaled < i64::MIN as f64 {
            return Err(DeltaError::ArithmeticOverflow("qty::from_f64"));
        }
        Ok(Self(scaled as i64))
    }

    pub fn from_f64_non_negative(val: f64) -> Result<Self, DeltaError> {
        let q = Self::from_f64(val)?;
        if q.0 < 0 {
            return Err(DeltaError::NegativeValue("qty"));
        }
        Ok(q)
    }

    pub fn from_f64_positive(val: f64) -> Result<Self, DeltaError> {
        let q = Self::from_f64(val)?;
        if q.0 <= 0 {
            return Err(DeltaError::NonPositiveValue("qty"));
        }
        Ok(q)
    }

    #[inline]
    pub fn to_f64(self) -> f64 {
        self.0 as f64 / SCALE_F64
    }

    #[inline]
    pub fn abs(self) -> Self {
        Self(self.0.saturating_abs())
    }

    #[inline]
    pub fn checked_add(self, rhs: Self) -> Result<Self, DeltaError> {
        self.0
            .checked_add(rhs.0)
            .map(Self)
            .ok_or(DeltaError::ArithmeticOverflow("qty::checked_add"))
    }

    #[inline]
    pub fn checked_sub(self, rhs: Self) -> Result<Self, DeltaError> {
        self.0
            .checked_sub(rhs.0)
            .map(Self)
            .ok_or(DeltaError::ArithmeticOverflow("qty::checked_sub"))
    }
}

/// High-precision 128-bit fixed-point monetary amount scaled by `SCALE` (10^8).
#[derive(Debug, Clone, Copy, PartialEq, Eq, PartialOrd, Ord, Hash, Serialize, Deserialize, Default)]
#[repr(transparent)]
pub struct Money(pub i128);

impl Money {
    pub const ZERO: Self = Self(0);

    pub fn from_f64(val: f64) -> Result<Self, DeltaError> {
        if !val.is_finite() {
            return Err(DeltaError::InvalidFloat("money"));
        }
        let scaled = (val * SCALE_F64).round();
        Ok(Self(scaled as i128))
    }

    #[inline]
    pub fn from_price_qty(price: Price, qty: Qty) -> Result<Self, DeltaError> {
        let prod = (price.0 as i128)
            .checked_mul(qty.0 as i128)
            .ok_or(DeltaError::ArithmeticOverflow("money::from_price_qty"))?;
        Ok(Self(prod / SCALE_I128))
    }

    #[inline]
    pub fn apply_bps(self, bps: i64) -> Result<Self, DeltaError> {
        let num = self
            .0
            .checked_mul(bps as i128)
            .ok_or(DeltaError::ArithmeticOverflow("money::apply_bps"))?;
        Ok(Self(num / 10_000))
    }

    #[inline]
    pub fn to_f64(self) -> f64 {
        self.0 as f64 / SCALE_F64
    }

    #[inline]
    pub fn checked_add(self, rhs: Self) -> Result<Self, DeltaError> {
        self.0
            .checked_add(rhs.0)
            .map(Self)
            .ok_or(DeltaError::ArithmeticOverflow("money::checked_add"))
    }

    #[inline]
    pub fn checked_sub(self, rhs: Self) -> Result<Self, DeltaError> {
        self.0
            .checked_sub(rhs.0)
            .map(Self)
            .ok_or(DeltaError::ArithmeticOverflow("money::checked_sub"))
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
pub enum Side {
    Buy,
    Sell,
}

impl Side {
    #[inline]
    pub fn sign(self) -> i64 {
        match self {
            Self::Buy => 1,
            Self::Sell => -1,
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
pub enum OrderType {
    Market,
    Limit,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
pub enum TimeInForce {
    Gtc,
    Ioc,
    Fok,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
pub enum OrderStatus {
    New,
    PartiallyFilled,
    Filled,
    Canceled,
    Rejected,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
pub struct FeeSchedule {
    pub maker_bps: i64,
    pub taker_bps: i64,
}

impl Default for FeeSchedule {
    fn default() -> Self {
        Self {
            maker_bps: 2,
            taker_bps: 5,
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
pub struct Tick {
    pub symbol_id: SymbolId,
    pub ts_ns: TimestampNs,
    pub price: Price,
    pub size: Qty,
    pub side: Side,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
pub struct Bar {
    pub symbol_id: SymbolId,
    pub open_ts_ns: TimestampNs,
    pub close_ts_ns: TimestampNs,
    pub open: Price,
    pub high: Price,
    pub low: Price,
    pub close: Price,
    pub volume: Qty,
    pub dollar_volume: Money,
    pub trade_count: u64,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
pub struct BookUpdate {
    pub symbol_id: SymbolId,
    pub ts_ns: TimestampNs,
    pub side: Side,
    pub price: Price,
    pub size: Qty,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
pub enum MarketEvent {
    Tick(Tick),
    Bar(Bar),
    BookUpdate(BookUpdate),
}

impl MarketEvent {
    #[inline]
    pub fn ts_ns(&self) -> TimestampNs {
        match self {
            Self::Tick(t) => t.ts_ns,
            Self::Bar(b) => b.close_ts_ns,
            Self::BookUpdate(u) => u.ts_ns,
        }
    }

    #[inline]
    pub fn symbol_id(&self) -> SymbolId {
        match self {
            Self::Tick(t) => t.symbol_id,
            Self::Bar(b) => b.symbol_id,
            Self::BookUpdate(u) => u.symbol_id,
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
pub struct Order {
    pub client_order_id: ClientOrderId,
    pub symbol_id: SymbolId,
    pub ts_ns: TimestampNs,
    pub side: Side,
    pub order_type: OrderType,
    pub tif: TimeInForce,
    pub qty: Qty,
    pub limit_price: Option<Price>,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
pub struct Fill {
    pub client_order_id: ClientOrderId,
    pub symbol_id: SymbolId,
    pub ts_ns: TimestampNs,
    pub side: Side,
    pub qty: Qty,
    pub fill_price: Price,
    pub fee: Money,
    pub slippage: Money,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize, Default)]
pub struct Position {
    pub symbol_id: SymbolId,
    pub qty: Qty,
    pub avg_entry_price: Price,
    pub realized_pnl: Money,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
pub struct RiskLimits {
    pub max_position_qty: Qty,
    pub max_order_notional: Money,
    pub max_gross_exposure: Money,
    pub max_drawdown_bps: i64,
    pub max_orders_per_sec: u32,
    pub max_staleness_ns: i64,
}

impl Default for RiskLimits {
    fn default() -> Self {
        Self {
            max_position_qty: Qty(10_000 * SCALE),
            max_order_notional: Money(1_000_000 * SCALE_I128),
            max_gross_exposure: Money(5_000_000 * SCALE_I128),
            max_drawdown_bps: 1_500, // 15%
            max_orders_per_sec: 50,
            max_staleness_ns: 5_000_000_000, // 5 seconds
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn rejects_nan_inf_and_negative_price() {
        assert!(matches!(Price::from_f64(f64::NAN), Err(DeltaError::InvalidFloat(_))));
        assert!(matches!(Price::from_f64(f64::INFINITY), Err(DeltaError::InvalidFloat(_))));
        assert!(matches!(Price::from_f64(-1.0), Err(DeltaError::NegativeValue(_))));
        assert!(matches!(Price::from_f64_positive(0.0), Err(DeltaError::NonPositiveValue(_))));
    }

    #[test]
    fn fixed_point_money_exactness() {
        let p = Price::from_f64(123.45).unwrap();
        let q = Qty::from_f64(10.5).unwrap();
        let notional = Money::from_price_qty(p, q).unwrap();
        assert!((notional.to_f64() - 1296.225).abs() < 1e-9);
        let fee = notional.apply_bps(10).unwrap(); // 10 bps = 0.1%
        assert!((fee.to_f64() - 1.296225).abs() < 1e-6);
    }

    #[test]
    fn rejects_i64_max_float_saturation_boundary() {
        let edge = 9_223_372_036_854_775_808.0_f64 / SCALE_F64;
        assert!(matches!(Price::from_f64(edge), Err(DeltaError::ArithmeticOverflow(_))));
        assert!(matches!(Qty::from_f64(edge), Err(DeltaError::ArithmeticOverflow(_))));
    }
}
