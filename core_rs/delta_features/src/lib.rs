//! Streaming/rolling indicators and batch feature kernels with zero steady-state heap allocation.

use delta_types::DeltaError;

/// Fixed-capacity ring buffer pre-allocated once at construction; zero heap allocation on push.
#[derive(Debug, Clone)]
pub struct RingBuffer {
    buf: Vec<f64>,
    head: usize,
    len: usize,
}

impl RingBuffer {
    pub fn new(capacity: usize) -> Result<Self, DeltaError> {
        if capacity == 0 {
            return Err(DeltaError::NonPositiveValue("ring_buffer.capacity"));
        }
        Ok(Self {
            buf: vec![0.0; capacity],
            head: 0,
            len: 0,
        })
    }

    #[inline]
    pub fn capacity(&self) -> usize {
        self.buf.len()
    }

    #[inline]
    pub fn len(&self) -> usize {
        self.len
    }

    #[inline]
    pub fn is_empty(&self) -> bool {
        self.len == 0
    }

    #[inline]
    pub fn is_full(&self) -> bool {
        self.len == self.buf.len()
    }

    /// Push a value and return the evicted oldest value if the buffer was full.
    #[inline]
    pub fn push(&mut self, value: f64) -> Option<f64> {
        let cap = self.buf.len();
        if self.len < cap {
            let idx = (self.head + self.len) % cap;
            self.buf[idx] = value;
            self.len += 1;
            None
        } else {
            let evicted = self.buf[self.head];
            self.buf[self.head] = value;
            self.head = (self.head + 1) % cap;
            Some(evicted)
        }
    }
}

/// O(1) streaming rolling mean, variance, standard deviation, and z-score.
#[derive(Debug, Clone)]
pub struct RollingStats {
    ring: RingBuffer,
    sum: f64,
    sum_sq: f64,
}

impl RollingStats {
    pub fn new(window: usize) -> Result<Self, DeltaError> {
        Ok(Self {
            ring: RingBuffer::new(window)?,
            sum: 0.0,
            sum_sq: 0.0,
        })
    }

    #[inline]
    pub fn update(&mut self, value: f64) -> Result<(), DeltaError> {
        if !value.is_finite() {
            return Err(DeltaError::InvalidFloat("rolling_stats.value"));
        }
        if let Some(evicted) = self.ring.push(value) {
            self.sum -= evicted;
            self.sum_sq -= evicted * evicted;
        }
        self.sum += value;
        self.sum_sq += value * value;
        if self.sum_sq < 0.0 {
            self.sum_sq = 0.0;
        }
        Ok(())
    }

    #[inline]
    pub fn count(&self) -> usize {
        self.ring.len()
    }

    #[inline]
    pub fn is_ready(&self) -> bool {
        self.ring.is_full()
    }

    #[inline]
    pub fn mean(&self) -> Option<f64> {
        let n = self.ring.len();
        if n == 0 {
            None
        } else {
            Some(self.sum / n as f64)
        }
    }

    #[inline]
    pub fn variance(&self) -> Option<f64> {
        let n = self.ring.len();
        if n < 2 {
            return None;
        }
        let n_f = n as f64;
        let mean = self.sum / n_f;
        let var = (self.sum_sq - n_f * mean * mean) / (n_f - 1.0);
        Some(var.max(0.0))
    }

    #[inline]
    pub fn std(&self) -> Option<f64> {
        self.variance().map(f64::sqrt)
    }

    #[inline]
    pub fn zscore(&self, value: f64) -> Option<f64> {
        let mean = self.mean()?;
        let std = self.std()?;
        if std <= 1e-12 {
            Some(0.0)
        } else {
            Some((value - mean) / std)
        }
    }
}

/// Streaming Exponential Moving Average (EMA).
#[derive(Debug, Clone)]
pub struct Ema {
    alpha: f64,
    value: Option<f64>,
}

impl Ema {
    pub fn new(period: usize) -> Result<Self, DeltaError> {
        if period == 0 {
            return Err(DeltaError::NonPositiveValue("ema.period"));
        }
        Ok(Self {
            alpha: 2.0 / (period as f64 + 1.0),
            value: None,
        })
    }

    #[inline]
    pub fn update(&mut self, x: f64) -> Result<f64, DeltaError> {
        if !x.is_finite() {
            return Err(DeltaError::InvalidFloat("ema.x"));
        }
        let next = match self.value {
            None => x,
            Some(prev) => self.alpha * x + (1.0 - self.alpha) * prev,
        };
        self.value = Some(next);
        Ok(next)
    }

    #[inline]
    pub fn current(&self) -> Option<f64> {
        self.value
    }
}

/// Streaming Wilder's Relative Strength Index (RSI) in [0.0, 100.0].
#[derive(Debug, Clone)]
pub struct Rsi {
    period: usize,
    prev_close: Option<f64>,
    count: usize,
    avg_gain: f64,
    avg_loss: f64,
    current: Option<f64>,
}

impl Rsi {
    pub fn new(period: usize) -> Result<Self, DeltaError> {
        if period == 0 {
            return Err(DeltaError::NonPositiveValue("rsi.period"));
        }
        Ok(Self {
            period,
            prev_close: None,
            count: 0,
            avg_gain: 0.0,
            avg_loss: 0.0,
            current: None,
        })
    }

    pub fn update(&mut self, close: f64) -> Result<Option<f64>, DeltaError> {
        if !close.is_finite() {
            return Err(DeltaError::InvalidFloat("rsi.close"));
        }
        let Some(prev) = self.prev_close else {
            self.prev_close = Some(close);
            return Ok(None);
        };
        self.prev_close = Some(close);

        let delta = close - prev;
        let gain = if delta > 0.0 { delta } else { 0.0 };
        let loss = if delta < 0.0 { -delta } else { 0.0 };

        self.count += 1;
        let p = self.period as f64;
        if self.count < self.period {
            self.avg_gain += gain;
            self.avg_loss += loss;
            return Ok(None);
        } else if self.count == self.period {
            self.avg_gain = (self.avg_gain + gain) / p;
            self.avg_loss = (self.avg_loss + loss) / p;
        } else {
            self.avg_gain = (self.avg_gain * (p - 1.0) + gain) / p;
            self.avg_loss = (self.avg_loss * (p - 1.0) + loss) / p;
        }

        let rsi = if self.avg_loss <= 1e-12 {
            if self.avg_gain <= 1e-12 {
                50.0
            } else {
                100.0
            }
        } else {
            let rs = self.avg_gain / self.avg_loss;
            100.0 - (100.0 / (1.0 + rs))
        };
        self.current = Some(rsi);
        Ok(Some(rsi))
    }

    #[inline]
    pub fn value(&self) -> Option<f64> {
        self.current
    }
}

/// Batch contiguous SMA calculation (causal: index `i` uses only `0..=i`).
pub fn compute_sma_batch(prices: &[f64], window: usize) -> Result<Vec<f64>, DeltaError> {
    if window == 0 {
        return Err(DeltaError::NonPositiveValue("sma.window"));
    }
    let mut out = Vec::with_capacity(prices.len());
    let mut stats = RollingStats::new(window)?;
    for &p in prices {
        stats.update(p)?;
        out.push(if stats.is_ready() { stats.mean().unwrap_or(f64::NAN) } else { f64::NAN });
    }
    Ok(out)
}

/// Batch contiguous RSI calculation (causal: index `i` uses only `0..=i`).
pub fn compute_rsi_batch(prices: &[f64], period: usize) -> Result<Vec<f64>, DeltaError> {
    let mut rsi = Rsi::new(period)?;
    let mut out = Vec::with_capacity(prices.len());
    for &p in prices {
        out.push(rsi.update(p)?.unwrap_or(f64::NAN));
    }
    Ok(out)
}

/// Batch contiguous EMA calculation (causal: index `i` uses only `0..=i`).
pub fn compute_ema_batch(prices: &[f64], period: usize) -> Result<Vec<f64>, DeltaError> {
    let mut ema = Ema::new(period)?;
    let mut out = Vec::with_capacity(prices.len());
    for &p in prices {
        out.push(ema.update(p)?);
    }
    Ok(out)
}

/// Batch contiguous rolling z-score calculation (causal: index `i` uses only `0..=i`).
pub fn compute_zscore_batch(prices: &[f64], window: usize) -> Result<Vec<f64>, DeltaError> {
    let mut stats = RollingStats::new(window)?;
    let mut out = Vec::with_capacity(prices.len());
    for &p in prices {
        stats.update(p)?;
        out.push(if stats.is_ready() {
            stats.zscore(p).unwrap_or(0.0)
        } else {
            f64::NAN
        });
    }
    Ok(out)
}

/// Batch contiguous simple returns: `(p[i] - p[i-1]) / p[i-1]`.
pub fn compute_returns_batch(prices: &[f64]) -> Result<Vec<f64>, DeltaError> {
    let mut out = Vec::with_capacity(prices.len());
    let mut prev: Option<f64> = None;
    for &p in prices {
        if !p.is_finite() {
            return Err(DeltaError::InvalidFloat("returns.price"));
        }
        match prev {
            None => out.push(0.0),
            Some(pr) if pr.abs() <= 1e-12 => out.push(0.0),
            Some(pr) => out.push((p - pr) / pr),
        }
        prev = Some(p);
    }
    Ok(out)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn rolling_stats_matches_exact_window() {
        let mut rs = RollingStats::new(3).unwrap();
        for x in [10.0, 20.0, 30.0, 40.0] {
            rs.update(x).unwrap();
        }
        assert!(rs.is_ready());
        assert!((rs.mean().unwrap() - 30.0).abs() < 1e-12);
        assert!((rs.std().unwrap() - 10.0).abs() < 1e-12);
    }

    #[test]
    fn rsi_bounds_and_uptrend() {
        let mut rsi = Rsi::new(5).unwrap();
        let mut last = None;
        for i in 1..=15 {
            last = rsi.update(100.0 + i as f64).unwrap();
        }
        assert!((last.unwrap() - 100.0).abs() < 1e-9);
    }
}
