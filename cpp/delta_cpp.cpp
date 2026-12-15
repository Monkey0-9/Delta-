#define DELTA_CPP_EXPORTS
#include "delta_cpp.hpp"

#include <cmath>
#include <limits>

namespace {

inline double nan_val() noexcept {
    return std::numeric_limits<double>::quiet_NaN();
}

} // namespace

extern "C" {

DELTA_CPP_API int32_t delta_cpp_welford_stats(
    const double* x,
    size_t n,
    double* out_mean,
    double* out_std
) {
    if (!x || !out_mean || !out_std || n == 0) {
        return -1;
    }
    double mean = 0.0;
    double m2 = 0.0;
    for (size_t i = 0; i < n; ++i) {
        const double v = x[i];
        if (!std::isfinite(v)) {
            *out_mean = nan_val();
            *out_std = nan_val();
            return -2;
        }
        const double delta = v - mean;
        mean += delta / static_cast<double>(i + 1);
        const double delta2 = v - mean;
        m2 += delta * delta2;
    }
    *out_mean = mean;
    *out_std = std::sqrt(m2 / static_cast<double>(n));
    return 0;
}

DELTA_CPP_API int32_t delta_cpp_rolling_zscore(
    const double* x,
    size_t n,
    size_t w,
    double* out_z
) {
    if (!x || !out_z || n == 0 || w == 0) {
        return -1;
    }
    const double wf = static_cast<double>(w);
    for (size_t i = 0; i < n; ++i) {
        if (i + 1 < w) {
            out_z[i] = nan_val();
            continue;
        }
        const size_t start = i + 1 - w;
        bool valid = true;
        double sum = 0.0;
        for (size_t j = start; j <= i; ++j) {
            const double v = x[j];
            if (!std::isfinite(v)) {
                valid = false;
                break;
            }
            sum += v;
        }
        if (!valid) {
            out_z[i] = nan_val();
            continue;
        }
        const double mu = sum / wf;
        double m2 = 0.0;
        for (size_t j = start; j <= i; ++j) {
            const double d = x[j] - mu;
            m2 += d * d;
        }
        const double sd = std::sqrt(m2 / wf);
        if (sd <= 0.0 || !std::isfinite(sd)) {
            out_z[i] = nan_val();
        } else {
            out_z[i] = (x[i] - mu) / sd;
        }
    }
    return 0;
}

DELTA_CPP_API int32_t delta_cpp_l2_impact(
    const double* level_prices,
    const double* level_sizes,
    size_t levels,
    double order_qty,
    double* out_vwap,
    double* out_filled_qty,
    double* out_slippage_bps
) {
    if (!level_prices || !level_sizes || !out_vwap || !out_filled_qty || !out_slippage_bps ||
        levels == 0 || !std::isfinite(order_qty) || order_qty <= 0.0) {
        return -1;
    }
    const double top_px = level_prices[0];
    if (!std::isfinite(top_px) || top_px <= 0.0) {
        return -1;
    }
    double remaining = order_qty;
    double filled = 0.0;
    double notional = 0.0;

    for (size_t i = 0; i < levels && remaining > 0.0; ++i) {
        const double px = level_prices[i];
        const double sz = level_sizes[i];
        if (!std::isfinite(px) || !std::isfinite(sz) || px <= 0.0 || sz < 0.0) {
            return -1;
        }
        if (sz == 0.0) {
            continue;
        }
        const double take = (remaining < sz) ? remaining : sz;
        filled += take;
        notional += take * px;
        remaining -= take;
    }

    if (filled <= 0.0) {
        *out_vwap = nan_val();
        *out_filled_qty = 0.0;
        *out_slippage_bps = nan_val();
        return 1;
    }

    const double vwap = notional / filled;
    *out_vwap = vwap;
    *out_filled_qty = filled;
    *out_slippage_bps = std::abs(vwap - top_px) / top_px * 10000.0;
    return (remaining > 1e-12) ? 1 : 0;
}

DELTA_CPP_API int32_t delta_cpp_risk_check(
    int32_t kill_active,
    double qty,
    double ref_price,
    double current_position,
    double data_age_s,
    double max_order_notional,
    double max_abs_position,
    double stale_ttl_s
) {
    int32_t mask = 0;
    if (kill_active != 0) {
        mask |= 1;
    }
    if (!std::isfinite(qty) || !std::isfinite(ref_price) || !std::isfinite(current_position) ||
        !std::isfinite(data_age_s) || !std::isfinite(max_order_notional) ||
        !std::isfinite(max_abs_position) || !std::isfinite(stale_ttl_s) ||
        qty == 0.0 || ref_price <= 0.0 || data_age_s < 0.0 ||
        max_order_notional <= 0.0 || max_abs_position <= 0.0 || stale_ttl_s < 0.0) {
        mask |= 2;
        return mask;
    }
    if (data_age_s > stale_ttl_s) {
        mask |= 4;
    }
    const double order_notional = std::abs(qty) * ref_price;
    if (order_notional > max_order_notional) {
        mask |= 8;
    }
    const double projected_pos = std::abs(current_position + qty);
    if (projected_pos > max_abs_position) {
        mask |= 16;
    }
    return mask;
}

} // extern "C"
