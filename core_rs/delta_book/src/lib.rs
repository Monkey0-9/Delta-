//! Deterministic L1/L2 Order Book and Streaming Bar Aggregators (Time, Volume, Dollar, Imbalance).

use delta_types::{Bar, BookUpdate, DeltaError, Money, Price, Qty, Side, SymbolId, Tick, TimestampNs, SCALE_I128};
use std::collections::BTreeMap;

/// Deterministic L2 Order Book with O(1) cached top-of-book and O(log N) level updates.
#[derive(Debug, Clone)]
pub struct OrderBook {
    pub symbol_id: SymbolId,
    bids: BTreeMap<i64, Qty>,
    asks: BTreeMap<i64, Qty>,
    best_bid_cache: Option<(i64, Qty)>,
    best_ask_cache: Option<(i64, Qty)>,
    last_ts_ns: Option<TimestampNs>,
}

impl OrderBook {
    pub fn new(symbol_id: SymbolId) -> Self {
        Self {
            symbol_id,
            bids: BTreeMap::new(),
            asks: BTreeMap::new(),
            best_bid_cache: None,
            best_ask_cache: None,
            last_ts_ns: None,
        }
    }

    pub fn apply_update(&mut self, update: BookUpdate) -> Result<(), DeltaError> {
        if let Some(prev) = self.last_ts_ns {
            if update.ts_ns < prev {
                return Err(DeltaError::OutOfOrderTimestamp {
                    prev_ns: prev,
                    got_ns: update.ts_ns,
                });
            }
        }
        if update.price.raw() <= 0 {
            return Err(DeltaError::NonPositiveValue("book_update.price"));
        }
        if update.size.0 < 0 {
            return Err(DeltaError::NegativeValue("book_update.size"));
        }

        self.last_ts_ns = Some(update.ts_ns);
        let key = update.price.raw();
        match update.side {
            Side::Buy => {
                if update.size.0 == 0 {
                    self.bids.remove(&key);
                    if self.best_bid_cache.is_some_and(|(bp, _)| bp == key) {
                        self.best_bid_cache = self.bids.iter().next_back().map(|(&p, &q)| (p, q));
                    }
                } else {
                    self.bids.insert(key, update.size);
                    if self.best_bid_cache.is_none_or(|(bp, _)| key >= bp) {
                        self.best_bid_cache = Some((key, update.size));
                    }
                }
            }
            Side::Sell => {
                if update.size.0 == 0 {
                    self.asks.remove(&key);
                    if self.best_ask_cache.is_some_and(|(ap, _)| ap == key) {
                        self.best_ask_cache = self.asks.iter().next().map(|(&p, &q)| (p, q));
                    }
                } else {
                    self.asks.insert(key, update.size);
                    if self.best_ask_cache.is_none_or(|(ap, _)| key <= ap) {
                        self.best_ask_cache = Some((key, update.size));
                    }
                }
            }
        }
        Ok(())
    }

    #[inline]
    pub fn best_bid(&self) -> Option<(Price, Qty)> {
        self.best_bid_cache.map(|(p, q)| (Price(p), q))
    }

    #[inline]
    pub fn best_ask(&self) -> Option<(Price, Qty)> {
        self.best_ask_cache.map(|(p, q)| (Price(p), q))
    }

    pub fn mid_price(&self) -> Option<f64> {
        let (bid, _) = self.best_bid()?;
        let (ask, _) = self.best_ask()?;
        Some((bid.to_f64() + ask.to_f64()) * 0.5)
    }

    pub fn spread(&self) -> Option<f64> {
        let (bid, _) = self.best_bid()?;
        let (ask, _) = self.best_ask()?;
        Some(ask.to_f64() - bid.to_f64())
    }

    /// Order book imbalance at top-1 level in [-1.0, 1.0].
    pub fn imbalance(&self) -> Option<f64> {
        let (_, bid_q) = self.best_bid()?;
        let (_, ask_q) = self.best_ask()?;
        let sum = (bid_q.0 as f64) + (ask_q.0 as f64);
        if sum <= 0.0 {
            return None;
        }
        Some(((bid_q.0 as f64) - (ask_q.0 as f64)) / sum)
    }

    /// Microprice weighted by opposite-side top-of-book size.
    pub fn microprice(&self) -> Option<f64> {
        let (bid_p, bid_q) = self.best_bid()?;
        let (ask_p, ask_q) = self.best_ask()?;
        let total = (bid_q.0 as f64) + (ask_q.0 as f64);
        if total <= 0.0 {
            return None;
        }
        Some((bid_p.to_f64() * (ask_q.0 as f64) + ask_p.to_f64() * (bid_q.0 as f64)) / total)
    }

    pub fn is_crossed(&self) -> bool {
        match (self.best_bid(), self.best_ask()) {
            (Some((b, _)), Some((a, _))) => b.0 >= a.0,
            _ => false,
        }
    }

    /// Simulate market impact VWAP fill price across L2 book depth without mutating book state.
    pub fn estimate_fill_price(&self, side: Side, qty: Qty) -> Result<Price, DeltaError> {
        if qty.0 <= 0 {
            return Err(DeltaError::NonPositiveValue("estimate_fill_price.qty"));
        }
        let mut remaining = qty.0 as i128;
        let mut cost: i128 = 0;

        match side {
            Side::Buy => {
                for (&p, &q) in self.asks.iter() {
                    let take = remaining.min(q.0 as i128);
                    cost = cost
                        .checked_add((p as i128).checked_mul(take).ok_or(DeltaError::ArithmeticOverflow("fill_cost"))?)
                        .ok_or(DeltaError::ArithmeticOverflow("fill_cost_sum"))?;
                    remaining -= take;
                    if remaining == 0 {
                        break;
                    }
                }
            }
            Side::Sell => {
                for (&p, &q) in self.bids.iter().rev() {
                    let take = remaining.min(q.0 as i128);
                    cost = cost
                        .checked_add((p as i128).checked_mul(take).ok_or(DeltaError::ArithmeticOverflow("fill_cost"))?)
                        .ok_or(DeltaError::ArithmeticOverflow("fill_cost_sum"))?;
                    remaining -= take;
                    if remaining == 0 {
                        break;
                    }
                }
            }
        }

        if remaining > 0 {
            return Err(DeltaError::BookEmpty);
        }
        let avg_price = cost / (qty.0 as i128);
        Ok(Price(avg_price as i64))
    }

    pub fn depth_levels(&self) -> (usize, usize) {
        (self.bids.len(), self.asks.len())
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum BarRule {
    TimeNs(i64),
    Volume(Qty),
    Dollar(Money),
    TickImbalance(i64),
}

/// Streaming bar aggregator enforcing strict monotonic tick timestamps.
#[derive(Debug, Clone)]
pub struct BarAggregator {
    pub symbol_id: SymbolId,
    pub rule: BarRule,
    last_ts_ns: Option<TimestampNs>,
    current: Option<Bar>,
    signed_imbalance: i64,
}

impl BarAggregator {
    pub fn new(symbol_id: SymbolId, rule: BarRule) -> Result<Self, DeltaError> {
        match rule {
            BarRule::TimeNs(ns) if ns <= 0 => return Err(DeltaError::NonPositiveValue("time_ns")),
            BarRule::Volume(q) if q.0 <= 0 => return Err(DeltaError::NonPositiveValue("volume")),
            BarRule::Dollar(m) if m.0 <= 0 => return Err(DeltaError::NonPositiveValue("dollar")),
            BarRule::TickImbalance(t) if t <= 0 => return Err(DeltaError::NonPositiveValue("tick_imbalance")),
            _ => {}
        }
        Ok(Self {
            symbol_id,
            rule,
            last_ts_ns: None,
            current: None,
            signed_imbalance: 0,
        })
    }

    pub fn update(&mut self, tick: Tick) -> Result<Option<Bar>, DeltaError> {
        if tick.price.raw() <= 0 {
            return Err(DeltaError::NonPositiveValue("tick.price"));
        }
        if tick.size.0 <= 0 {
            return Err(DeltaError::NonPositiveValue("tick.size"));
        }
        if let Some(prev) = self.last_ts_ns {
            if tick.ts_ns < prev {
                return Err(DeltaError::OutOfOrderTimestamp {
                    prev_ns: prev,
                    got_ns: tick.ts_ns,
                });
            }
        }
        self.last_ts_ns = Some(tick.ts_ns);

        let dv = Money::from_price_qty(tick.price, tick.size)?;
        let mut emitted: Option<Bar> = None;

        if let BarRule::TimeNs(interval_ns) = self.rule {
            if let Some(bar) = self.current {
                let bucket_start = (tick.ts_ns / interval_ns) * interval_ns;
                let cur_bucket = (bar.open_ts_ns / interval_ns) * interval_ns;
                if bucket_start > cur_bucket {
                    emitted = Some(bar);
                    self.current = None;
                    self.signed_imbalance = 0;
                }
            }
        }

        let bar = match self.current.as_mut() {
            Some(b) => {
                b.high = Price(b.high.0.max(tick.price.0));
                b.low = Price(b.low.0.min(tick.price.0));
                b.close = tick.price;
                b.close_ts_ns = tick.ts_ns;
                b.volume = b.volume.checked_add(tick.size)?;
                b.dollar_volume = b.dollar_volume.checked_add(dv)?;
                b.trade_count += 1;
                b
            }
            None => {
                self.current = Some(Bar {
                    symbol_id: self.symbol_id,
                    open_ts_ns: tick.ts_ns,
                    close_ts_ns: tick.ts_ns,
                    open: tick.price,
                    high: tick.price,
                    low: tick.price,
                    close: tick.price,
                    volume: tick.size,
                    dollar_volume: dv,
                    trade_count: 1,
                });
                self.current.as_mut().unwrap()
            }
        };

        self.signed_imbalance += tick.side.sign();

        let should_emit = match self.rule {
            BarRule::TimeNs(_) => false,
            BarRule::Volume(threshold) => bar.volume.0 >= threshold.0,
            BarRule::Dollar(threshold) => bar.dollar_volume.0 >= threshold.0,
            BarRule::TickImbalance(threshold) => self.signed_imbalance.abs() >= threshold,
        };

        if should_emit {
            emitted = self.current.take();
            self.signed_imbalance = 0;
        }

        let _ = SCALE_I128;
        Ok(emitted)
    }

    pub fn flush(&mut self) -> Option<Bar> {
        self.signed_imbalance = 0;
        self.current.take()
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn order_book_l2_mid_spread_and_impact() {
        let mut book = OrderBook::new(1);
        book.apply_update(BookUpdate {
            symbol_id: 1,
            ts_ns: 100,
            side: Side::Buy,
            price: Price::from_f64(100.0).unwrap(),
            size: Qty::from_f64(10.0).unwrap(),
        })
        .unwrap();
        book.apply_update(BookUpdate {
            symbol_id: 1,
            ts_ns: 101,
            side: Side::Sell,
            price: Price::from_f64(100.5).unwrap(),
            size: Qty::from_f64(5.0).unwrap(),
        })
        .unwrap();
        book.apply_update(BookUpdate {
            symbol_id: 1,
            ts_ns: 102,
            side: Side::Sell,
            price: Price::from_f64(101.0).unwrap(),
            size: Qty::from_f64(5.0).unwrap(),
        })
        .unwrap();

        assert!((book.mid_price().unwrap() - 100.25).abs() < 1e-9);
        assert!((book.spread().unwrap() - 0.5).abs() < 1e-9);
        let avg_buy = book.estimate_fill_price(Side::Buy, Qty::from_f64(10.0).unwrap()).unwrap();
        assert!((avg_buy.to_f64() - 100.75).abs() < 1e-9);
    }

    #[test]
    fn bar_aggregator_rejects_out_of_order() {
        let mut agg = BarAggregator::new(1, BarRule::Volume(Qty::from_f64(10.0).unwrap())).unwrap();
        agg.update(Tick {
            symbol_id: 1,
            ts_ns: 200,
            price: Price::from_f64(50.0).unwrap(),
            size: Qty::from_f64(5.0).unwrap(),
            side: Side::Buy,
        })
        .unwrap();
        let err = agg.update(Tick {
            symbol_id: 1,
            ts_ns: 199,
            price: Price::from_f64(50.0).unwrap(),
            size: Qty::from_f64(5.0).unwrap(),
            side: Side::Buy,
        });
        assert!(matches!(err, Err(DeltaError::OutOfOrderTimestamp { .. })));
    }

    #[test]
    fn order_book_arbitrary_add_modify_cancel_maintains_invariants() {
        let mut book = OrderBook::new(7);
        let mut state: u64 = 0x9E37_79B9_7F4A_7C15;
        let mut next_u64 = || {
            state ^= state << 13;
            state ^= state >> 7;
            state ^= state << 17;
            state
        };

        for step in 0..500_i64 {
            let side = if (next_u64() & 1) == 0 { Side::Buy } else { Side::Sell };
            let offset = (next_u64() % 20) as f64 + 1.0;
            let px = match side {
                Side::Buy => 100.0 - offset,
                Side::Sell => 101.0 + offset,
            };
            let sz = if (next_u64() % 5) == 0 { 0.0 } else { ((next_u64() % 50) + 1) as f64 };
            book.apply_update(BookUpdate {
                symbol_id: 7,
                ts_ns: step * 1000,
                side,
                price: Price::from_f64_positive(px).unwrap(),
                size: Qty::from_f64_non_negative(sz).unwrap(),
            })
            .unwrap();
            assert!(!book.is_crossed());
            if let (Some((b, _)), Some((a, _))) = (book.best_bid(), book.best_ask()) {
                assert!(b.0 < a.0);
            }
        }
    }
}
