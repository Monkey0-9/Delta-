#pragma once

#include <cstddef>
#include <cstdint>

#if defined(_WIN32) || defined(__CYGWIN__)
  #ifdef DELTA_CPP_EXPORTS
    #define DELTA_CPP_API __declspec(dllexport)
  #else
    #define DELTA_CPP_API __declspec(dllimport)
  #endif
#else
  #define DELTA_CPP_API __attribute__((visibility("default")))
#endif

extern "C" {

/// Compute population mean and standard deviation using Welford's algorithm.
/// Returns 0 on success, -1 on null/empty input, -2 if any element is non-finite.
DELTA_CPP_API int32_t delta_cpp_welford_stats(
    const double* x,
    size_t n,
    double* out_mean,
    double* out_std
);

/// Numerically stable rolling z-score: (x[i] - mean_w) / std_w.
/// Prefix (< w - 1) and windows with non-finite values or zero std output NaN.
/// Returns 0 on success, -1 on invalid pointers or w == 0.
DELTA_CPP_API int32_t delta_cpp_rolling_zscore(
    const double* x,
    size_t n,
    size_t w,
    double* out_z
);

/// Deterministic L2 order-book sweep simulator (zero heap allocations).
/// Walks `levels` of (price, size) pairs to fill `order_qty`.
/// Outputs: `out_vwap`, `out_filled_qty`, `out_slippage_bps` (vs levels[0] top-of-book).
/// Returns 0 on full fill, 1 on partial fill, -1 on invalid arguments / non-finite input.
DELTA_CPP_API int32_t delta_cpp_l2_impact(
    const double* level_prices,
    const double* level_sizes,
    size_t levels,
    double order_qty,
    double* out_vwap,
    double* out_filled_qty,
    double* out_slippage_bps
);

/// Sub-microsecond fail-closed pre-trade risk gate (zero heap allocations).
/// Returns 0 if APPROVED, or a non-zero bitmask of refusal reasons:
///   bit 0 (1): kill_switch_active
///   bit 1 (2): invalid_or_nonfinite_input
///   bit 2 (4): stale_market_data
///   bit 3 (8): max_order_notional_breach
///   bit 4 (16): max_position_breach
DELTA_CPP_API int32_t delta_cpp_risk_check(
    int32_t kill_active,
    double qty,
    double ref_price,
    double current_position,
    double data_age_s,
    double max_order_notional,
    double max_abs_position,
    double stale_ttl_s
);

} // extern "C"
