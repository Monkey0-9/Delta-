//! Thin, safe PyO3 bindings exposing delta_types, delta_book, delta_features, and delta_engine.

use delta_book::{BarAggregator, BarRule, OrderBook};
use delta_engine::{
    run_multi_asset_backtest as rs_run_multi_asset_backtest,
    run_signal_backtest as rs_run_signal_backtest, ExecutionSimulator,
};
use delta_features::{
    compute_ema_batch as rs_ema_batch, compute_returns_batch as rs_returns_batch,
    compute_rsi_batch as rs_rsi_batch, compute_sma_batch as rs_sma_batch,
    compute_zscore_batch as rs_zscore_batch, RollingStats, Rsi,
};
use delta_types::{
    BookUpdate, DeltaError, Money, Order, OrderType, Price, Qty, RiskLimits, Side, Tick,
    TimeInForce,
};
use pyo3::buffer::{Element, PyBuffer};
use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;

/// Borrow a C-contiguous NumPy/buffer object zero-copy, or fall back to extracting a Vec.
enum ContiguousInput<T: Element> {
    Owned(Vec<T>), // fallback only when not buffer/non-contiguous
    Borrowed(PyBuffer<T>),
}

impl<'py, T: Element + Copy> ContiguousInput<T>
where
    for<'a> Vec<T>: FromPyObject<'a, 'py>,
    for<'a> <Vec<T> as FromPyObject<'a, 'py>>::Error: Into<PyErr>,
{
    fn from_py(obj: &Bound<'py, PyAny>) -> PyResult<Self> {
        if let Ok(buf) = PyBuffer::<T>::get(obj) {
            if buf.is_c_contiguous() {
                return Ok(Self::Borrowed(buf));
            }
        }
        let vec: Vec<T> = obj.extract().map_err(Into::into)?;
        Ok(Self::Owned(vec))
    }

    fn as_slice(&self, py: Python<'py>) -> PyResult<&[T]> {
        match self {
            Self::Borrowed(buf) => {
                let cells = buf
                    .as_slice(py)
                    .ok_or_else(|| PyValueError::new_err("buffer is not C-contiguous"))?;
                // SAFETY: PyBuffer<T> guarantees ReadOnlyCell<T> has identical layout to T,
                // and we hold a shared immutable slice for the duration of `py`.
                let ptr = cells.as_ptr() as *const T;
                Ok(unsafe { std::slice::from_raw_parts(ptr, cells.len()) })
            }
            Self::Owned(vec) => Ok(vec.as_slice()),
        }
    }
}

fn to_py_err(err: DeltaError) -> PyErr {
    PyValueError::new_err(err.to_string())
}

fn parse_side(side: &str) -> PyResult<Side> {
    match side.to_ascii_lowercase().as_str() {
        "buy" | "b" | "bid" => Ok(Side::Buy),
        "sell" | "s" | "ask" => Ok(Side::Sell),
        _ => Err(PyValueError::new_err(format!("invalid side: {side}"))),
    }
}

#[pyclass(name = "OrderBook")]
pub struct PyOrderBook {
    inner: OrderBook,
}

#[pymethods]
impl PyOrderBook {
    #[new]
    fn new(symbol_id: u32) -> Self {
        Self {
            inner: OrderBook::new(symbol_id),
        }
    }

    fn apply_update(&mut self, ts_ns: i64, side: &str, price: f64, size: f64) -> PyResult<()> {
        let s = parse_side(side)?;
        let p = Price::from_f64_positive(price).map_err(to_py_err)?;
        let q = Qty::from_f64_non_negative(size).map_err(to_py_err)?;
        self.inner
            .apply_update(BookUpdate {
                symbol_id: self.inner.symbol_id,
                ts_ns,
                side: s,
                price: p,
                size: q,
            })
            .map_err(to_py_err)
    }

    fn best_bid(&self) -> Option<(f64, f64)> {
        self.inner.best_bid().map(|(p, q)| (p.to_f64(), q.to_f64()))
    }

    fn best_ask(&self) -> Option<(f64, f64)> {
        self.inner.best_ask().map(|(p, q)| (p.to_f64(), q.to_f64()))
    }

    fn mid_price(&self) -> Option<f64> {
        self.inner.mid_price()
    }

    fn spread(&self) -> Option<f64> {
        self.inner.spread()
    }

    fn imbalance(&self) -> Option<f64> {
        self.inner.imbalance()
    }

    fn microprice(&self) -> Option<f64> {
        self.inner.microprice()
    }

    fn estimate_fill_price(&self, side: &str, qty: f64) -> PyResult<f64> {
        let s = parse_side(side)?;
        let q = Qty::from_f64_positive(qty).map_err(to_py_err)?;
        self.inner
            .estimate_fill_price(s, q)
            .map(|p| p.to_f64())
            .map_err(to_py_err)
    }
}

type BarTuple = (i64, i64, f64, f64, f64, f64, f64, f64, u64);

#[pyclass(name = "BarAggregator")]
pub struct PyBarAggregator {
    inner: BarAggregator,
}

#[pymethods]
impl PyBarAggregator {
    #[new]
    fn new(symbol_id: u32, rule: &str, threshold: f64) -> PyResult<Self> {
        let r = match rule.to_ascii_lowercase().as_str() {
            "time_ns" => {
                if !threshold.is_finite() || threshold <= 0.0 || threshold >= 9_223_372_036_854_775_808.0 {
                    return Err(PyValueError::new_err("time_ns threshold must be finite positive i64"));
                }
                BarRule::TimeNs(threshold as i64)
            }
            "volume" => BarRule::Volume(Qty::from_f64_positive(threshold).map_err(to_py_err)?),
            "dollar" => BarRule::Dollar(Money::from_f64(threshold).map_err(to_py_err)?),
            "imbalance" => {
                if !threshold.is_finite() || threshold <= 0.0 || threshold >= 9_223_372_036_854_775_808.0 {
                    return Err(PyValueError::new_err("imbalance threshold must be finite positive i64"));
                }
                BarRule::TickImbalance(threshold as i64)
            }
            _ => return Err(PyValueError::new_err(format!("unknown bar rule: {rule}"))),
        };
        Ok(Self {
            inner: BarAggregator::new(symbol_id, r).map_err(to_py_err)?,
        })
    }

    fn update(
        &mut self,
        ts_ns: i64,
        price: f64,
        size: f64,
        side: &str,
    ) -> PyResult<Option<BarTuple>> {
        let tick = Tick {
            symbol_id: self.inner.symbol_id,
            ts_ns,
            price: Price::from_f64_positive(price).map_err(to_py_err)?,
            size: Qty::from_f64_positive(size).map_err(to_py_err)?,
            side: parse_side(side)?,
        };
        let bar = self.inner.update(tick).map_err(to_py_err)?;
        Ok(bar.map(|b| {
            (
                b.open_ts_ns,
                b.close_ts_ns,
                b.open.to_f64(),
                b.high.to_f64(),
                b.low.to_f64(),
                b.close.to_f64(),
                b.volume.to_f64(),
                b.dollar_volume.to_f64(),
                b.trade_count,
            )
        }))
    }
}

#[pyclass(name = "RollingStats")]
pub struct PyRollingStats {
    inner: RollingStats,
}

#[pymethods]
impl PyRollingStats {
    #[new]
    fn new(window: usize) -> PyResult<Self> {
        Ok(Self {
            inner: RollingStats::new(window).map_err(to_py_err)?,
        })
    }

    fn update(&mut self, value: f64) -> PyResult<()> {
        self.inner.update(value).map_err(to_py_err)
    }

    fn mean(&self) -> Option<f64> {
        self.inner.mean()
    }

    fn std(&self) -> Option<f64> {
        self.inner.std()
    }

    fn zscore(&self, value: f64) -> Option<f64> {
        self.inner.zscore(value)
    }
}

#[pyclass(name = "Rsi")]
pub struct PyRsi {
    inner: Rsi,
}

#[pymethods]
impl PyRsi {
    #[new]
    fn new(period: usize) -> PyResult<Self> {
        Ok(Self {
            inner: Rsi::new(period).map_err(to_py_err)?,
        })
    }

    fn update(&mut self, close: f64) -> PyResult<Option<f64>> {
        self.inner.update(close).map_err(to_py_err)
    }
}

#[pyclass(name = "Engine")]
pub struct PyEngine {
    inner: ExecutionSimulator,
}

#[pymethods]
impl PyEngine {
    #[new]
    #[pyo3(signature = (initial_cash, fee_bps=5, slippage_bps=2, max_position_qty=10000.0, max_order_notional=1000000.0, max_gross_exposure=5000000.0, max_drawdown_bps=1500))]
    fn new(
        initial_cash: f64,
        fee_bps: i64,
        slippage_bps: i64,
        max_position_qty: f64,
        max_order_notional: f64,
        max_gross_exposure: f64,
        max_drawdown_bps: i64,
    ) -> PyResult<Self> {
        let limits = RiskLimits {
            max_position_qty: Qty::from_f64_positive(max_position_qty).map_err(to_py_err)?,
            max_order_notional: Money::from_f64(max_order_notional).map_err(to_py_err)?,
            max_gross_exposure: Money::from_f64(max_gross_exposure).map_err(to_py_err)?,
            max_drawdown_bps,
            ..RiskLimits::default()
        };
        let sim = ExecutionSimulator::new(
            Money::from_f64(initial_cash).map_err(to_py_err)?,
            limits,
            fee_bps,
            slippage_bps,
        )
        .map_err(to_py_err)?;
        Ok(Self { inner: sim })
    }

    fn on_market_price(&mut self, symbol_id: u32, ts_ns: i64, price: f64) -> PyResult<()> {
        let px = Price::from_f64_positive(price).map_err(to_py_err)?;
        self.inner
            .on_market_price(symbol_id, ts_ns, px)
            .map_err(to_py_err)
    }

    fn submit_market_order(
        &mut self,
        client_order_id: u64,
        symbol_id: u32,
        ts_ns: i64,
        side: &str,
        qty: f64,
    ) -> PyResult<Option<(u64, f64, f64, f64)>> {
        let order = Order {
            client_order_id,
            symbol_id,
            ts_ns,
            side: parse_side(side)?,
            order_type: OrderType::Market,
            tif: TimeInForce::Ioc,
            qty: Qty::from_f64_positive(qty).map_err(to_py_err)?,
            limit_price: None,
        };
        let fill = self.inner.submit_order(order).map_err(to_py_err)?;
        Ok(fill.map(|f| {
            (
                f.client_order_id,
                f.fill_price.to_f64(),
                f.fee.to_f64(),
                f.slippage.to_f64(),
            )
        }))
    }

    fn trigger_kill_switch(&mut self, reason: &str) {
        self.inner.risk_gate.trigger_kill_switch(reason);
    }

    fn is_halted(&self) -> bool {
        self.inner.risk_gate.halted
    }

    fn equity(&self) -> PyResult<f64> {
        self.inner.ledger.equity().map(|m| m.to_f64()).map_err(to_py_err)
    }

    fn cash(&self) -> f64 {
        self.inner.ledger.cash.to_f64()
    }

    fn position_qty(&self, symbol_id: u32) -> f64 {
        self.inner.ledger.position_qty(symbol_id).to_f64()
    }

    fn drawdown_bps(&self) -> PyResult<i64> {
        self.inner.ledger.drawdown_bps().map_err(to_py_err)
    }

    fn gross_exposure(&self) -> PyResult<f64> {
        self.inner
            .ledger
            .gross_exposure()
            .map(|m| m.to_f64())
            .map_err(to_py_err)
    }

    fn net_exposure(&self) -> PyResult<f64> {
        self.inner
            .ledger
            .net_exposure()
            .map(|m| m.to_f64())
            .map_err(to_py_err)
    }

    fn unrealized_pnl(&self) -> PyResult<f64> {
        self.inner
            .ledger
            .unrealized_pnl()
            .map(|m| m.to_f64())
            .map_err(to_py_err)
    }
}

#[pyfunction]
fn compute_sma_batch(py: Python<'_>, prices: &Bound<'_, PyAny>, window: usize) -> PyResult<Vec<f64>> {
    let inp = ContiguousInput::<f64>::from_py(prices)?;
    let slice = inp.as_slice(py)?;
    py.detach(|| rs_sma_batch(slice, window)).map_err(to_py_err)
}

#[pyfunction]
fn compute_rsi_batch(py: Python<'_>, prices: &Bound<'_, PyAny>, period: usize) -> PyResult<Vec<f64>> {
    let inp = ContiguousInput::<f64>::from_py(prices)?;
    let slice = inp.as_slice(py)?;
    py.detach(|| rs_rsi_batch(slice, period)).map_err(to_py_err)
}

#[pyfunction]
fn compute_returns_batch(py: Python<'_>, prices: &Bound<'_, PyAny>) -> PyResult<Vec<f64>> {
    let inp = ContiguousInput::<f64>::from_py(prices)?;
    let slice = inp.as_slice(py)?;
    py.detach(|| rs_returns_batch(slice)).map_err(to_py_err)
}

#[pyfunction]
fn compute_ema_batch(py: Python<'_>, prices: &Bound<'_, PyAny>, period: usize) -> PyResult<Vec<f64>> {
    let inp = ContiguousInput::<f64>::from_py(prices)?;
    let slice = inp.as_slice(py)?;
    py.detach(|| rs_ema_batch(slice, period)).map_err(to_py_err)
}

#[pyfunction]
fn compute_zscore_batch(py: Python<'_>, prices: &Bound<'_, PyAny>, window: usize) -> PyResult<Vec<f64>> {
    let inp = ContiguousInput::<f64>::from_py(prices)?;
    let slice = inp.as_slice(py)?;
    py.detach(|| rs_zscore_batch(slice, window)).map_err(to_py_err)
}

#[pyfunction]
#[pyo3(signature = (timestamps_ns, closes, target_positions, initial_cash=100000.0, fee_bps=5, slippage_bps=2, max_position_qty=10000.0, max_order_notional=1000000.0, max_gross_exposure=5000000.0, max_drawdown_bps=1500))]
#[allow(clippy::too_many_arguments)]
fn run_signal_backtest(
    py: Python<'_>,
    timestamps_ns: &Bound<'_, PyAny>,
    closes: &Bound<'_, PyAny>,
    target_positions: &Bound<'_, PyAny>,
    initial_cash: f64,
    fee_bps: i64,
    slippage_bps: i64,
    max_position_qty: f64,
    max_order_notional: f64,
    max_gross_exposure: f64,
    max_drawdown_bps: i64,
) -> PyResult<(Vec<f64>, f64, f64, f64, usize, i64)> {
    let ts_inp = ContiguousInput::<i64>::from_py(timestamps_ns)?;
    let px_inp = ContiguousInput::<f64>::from_py(closes)?;
    let tgt_inp = ContiguousInput::<f64>::from_py(target_positions)?;
    let ts_slice = ts_inp.as_slice(py)?;
    let px_slice = px_inp.as_slice(py)?;
    let tgt_slice = tgt_inp.as_slice(py)?;

    let limits = RiskLimits {
        max_position_qty: Qty::from_f64_positive(max_position_qty).map_err(to_py_err)?,
        max_order_notional: Money::from_f64(max_order_notional).map_err(to_py_err)?,
        max_gross_exposure: Money::from_f64(max_gross_exposure).map_err(to_py_err)?,
        max_drawdown_bps,
        ..RiskLimits::default()
    };
    let res = py
        .detach(|| {
            rs_run_signal_backtest(
                ts_slice,
                px_slice,
                tgt_slice,
                initial_cash,
                fee_bps,
                slippage_bps,
                limits,
            )
        })
        .map_err(to_py_err)?;
    Ok((
        res.equity_curve,
        res.final_equity,
        res.total_fees,
        res.total_slippage,
        res.fill_count,
        res.max_drawdown_bps,
    ))
}

#[pyfunction]
#[pyo3(signature = (timestamps_ns, symbol_ids, closes, target_positions, initial_cash=100000.0, fee_bps=5, slippage_bps=2, max_position_qty=10000.0, max_order_notional=1000000.0, max_gross_exposure=5000000.0, max_drawdown_bps=1500))]
#[allow(clippy::too_many_arguments)]
fn run_multi_asset_backtest(
    py: Python<'_>,
    timestamps_ns: &Bound<'_, PyAny>,
    symbol_ids: &Bound<'_, PyAny>,
    closes: &Bound<'_, PyAny>,
    target_positions: &Bound<'_, PyAny>,
    initial_cash: f64,
    fee_bps: i64,
    slippage_bps: i64,
    max_position_qty: f64,
    max_order_notional: f64,
    max_gross_exposure: f64,
    max_drawdown_bps: i64,
) -> PyResult<(Vec<f64>, f64, f64, f64, usize, i64)> {
    let ts_inp = ContiguousInput::<i64>::from_py(timestamps_ns)?;
    let sym_inp = ContiguousInput::<u32>::from_py(symbol_ids)?;
    let px_inp = ContiguousInput::<f64>::from_py(closes)?;
    let tgt_inp = ContiguousInput::<f64>::from_py(target_positions)?;
    let ts_slice = ts_inp.as_slice(py)?;
    let sym_slice = sym_inp.as_slice(py)?;
    let px_slice = px_inp.as_slice(py)?;
    let tgt_slice = tgt_inp.as_slice(py)?;

    let limits = RiskLimits {
        max_position_qty: Qty::from_f64_positive(max_position_qty).map_err(to_py_err)?,
        max_order_notional: Money::from_f64(max_order_notional).map_err(to_py_err)?,
        max_gross_exposure: Money::from_f64(max_gross_exposure).map_err(to_py_err)?,
        max_drawdown_bps,
        ..RiskLimits::default()
    };
    let res = py
        .detach(|| {
            rs_run_multi_asset_backtest(
                ts_slice,
                sym_slice,
                px_slice,
                tgt_slice,
                initial_cash,
                fee_bps,
                slippage_bps,
                limits,
            )
        })
        .map_err(to_py_err)?;
    Ok((
        res.equity_curve,
        res.final_equity,
        res.total_fees,
        res.total_slippage,
        res.fill_count,
        res.max_drawdown_bps,
    ))
}

#[pymodule]
fn delta_py(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_class::<PyOrderBook>()?;
    m.add_class::<PyBarAggregator>()?;
    m.add_class::<PyRollingStats>()?;
    m.add_class::<PyRsi>()?;
    m.add_class::<PyEngine>()?;
    m.add_function(wrap_pyfunction!(compute_sma_batch, m)?)?;
    m.add_function(wrap_pyfunction!(compute_rsi_batch, m)?)?;
    m.add_function(wrap_pyfunction!(compute_ema_batch, m)?)?;
    m.add_function(wrap_pyfunction!(compute_zscore_batch, m)?)?;
    m.add_function(wrap_pyfunction!(compute_returns_batch, m)?)?;
    m.add_function(wrap_pyfunction!(run_signal_backtest, m)?)?;
    m.add_function(wrap_pyfunction!(run_multi_asset_backtest, m)?)?;
    Ok(())
}
