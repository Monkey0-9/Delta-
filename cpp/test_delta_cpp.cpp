#include "delta_cpp.hpp"

#include <cassert>
#include <cmath>
#include <iostream>
#include <limits>

int main() {
    // 1. Welford stability on large-offset, small-variance data
    {
        const double base = 1e9;
        const double x[4] = {base + 1.0, base + 2.0, base + 3.0, base + 4.0};
        double mean = 0.0, sd = 0.0;
        assert(delta_cpp_welford_stats(x, 4, &mean, &sd) == 0);
        assert(std::abs(mean - (base + 2.5)) < 1e-6);
        assert(std::abs(sd - std::sqrt(1.25)) < 1e-10);
    }

    // 2. Non-finite rejection (never silently zeroed)
    {
        const double x[3] = {1.0, std::numeric_limits<double>::quiet_NaN(), 3.0};
        double mean = 0.0, sd = 0.0;
        assert(delta_cpp_welford_stats(x, 3, &mean, &sd) == -2);
        assert(std::isnan(mean) && std::isnan(sd));
    }

    // 3. Rolling z-score
    {
        const double x[5] = {1.0, 2.0, 3.0, 4.0, 5.0};
        double z[5] = {};
        assert(delta_cpp_rolling_zscore(x, 5, 3, z) == 0);
        assert(std::isnan(z[0]) && std::isnan(z[1]));
        assert(std::abs(z[2] - 1.0 / std::sqrt(2.0 / 3.0)) < 1e-12);
    }

    // 4. L2 order-book sweep impact
    {
        const double px[3] = {100.0, 100.5, 101.0};
        const double sz[3] = {50.0, 50.0, 100.0};
        double vwap = 0.0, filled = 0.0, slip = 0.0;
        assert(delta_cpp_l2_impact(px, sz, 3, 100.0, &vwap, &filled, &slip) == 0);
        assert(std::abs(filled - 100.0) < 1e-12);
        assert(std::abs(vwap - 100.25) < 1e-12);
        assert(std::abs(slip - 25.0) < 1e-9);
    }

    // 5. Fail-closed C++ risk gate
    {
        assert(delta_cpp_risk_check(0, 10.0, 100.0, 0.0, 0.5, 5000.0, 100.0, 5.0) == 0);
        assert((delta_cpp_risk_check(1, 10.0, 100.0, 0.0, 0.5, 5000.0, 100.0, 5.0) & 1) != 0);
        assert((delta_cpp_risk_check(0, 10.0, 100.0, 0.0, 6.0, 5000.0, 100.0, 5.0) & 4) != 0);
        assert((delta_cpp_risk_check(0, 100.0, 100.0, 0.0, 0.5, 5000.0, 200.0, 5.0) & 8) != 0);
        assert((delta_cpp_risk_check(0, 10.0, 100.0, 95.0, 0.5, 5000.0, 100.0, 5.0) & 16) != 0);
        assert((delta_cpp_risk_check(0, std::numeric_limits<double>::quiet_NaN(), 100.0, 0.0, 0.5, 5000.0, 100.0, 5.0) & 2) != 0);
    }

    std::cout << "delta_cpp_unit_tests: ALL PASSED\n";
    return 0;
}
