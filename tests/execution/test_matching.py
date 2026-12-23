"""Execution: price-time priority, partial fills, book microstructure."""
from decimal import Decimal
from uuid import uuid4

from execution.matching.engine import PriceTimeMatcher
from market_data.order_book import BookLevel, OrderBook


def test_price_time_priority_fifo():
    m = PriceTimeMatcher()
    assert m.add("s1", "sell", Decimal("100"), Decimal("5")) == []
    assert m.add("s2", "sell", Decimal("100"), Decimal("5")) == []
    fills = m.add("b1", "buy", Decimal("100"), Decimal("7"))
    assert [f.sell_id for f in fills] == ["s1", "s2"]
    assert sum(f.quantity for f in fills) == Decimal("7")
    assert fills[0].price == Decimal("100")


def test_book_imbalance_microprice_spread():
    book = OrderBook(
        instrument_id=uuid4(),
        bids=(BookLevel(Decimal("99"), Decimal("10")), BookLevel(Decimal("98"), Decimal("5"))),
        asks=(BookLevel(Decimal("101"), Decimal("10")),),
    )
    assert book.spread == Decimal("2")
    assert book.mid == Decimal("100")
    assert book.imbalance() == Decimal("5") / Decimal("25")
    assert book.microprice() is not None
    book2 = book.apply_delta(asks=(BookLevel(Decimal("101"), Decimal("0")),))
    assert book2.best_ask is None


def test_derivatives_bsm_parity_sanity():
    from quant.derivatives.bsm import OptionSpec, bsm_price, greeks

    call = OptionSpec(spot=100.0, strike=100.0, rate=0.05, vol=0.2, t_years=1.0, is_call=True)
    put = OptionSpec(spot=100.0, strike=100.0, rate=0.05, vol=0.2, t_years=1.0, is_call=False)
    c, p = bsm_price(call), bsm_price(put)
    # put-call parity: C - P = S*exp(-qT) - K*exp(-rT)
    import math

    assert abs((c - p) - (100.0 - 100.0 * math.exp(-0.05))) < 1e-9
    g = greeks(call)
    assert 0.0 < g.delta < 1.0 and g.gamma > 0 and g.vega_per_point > 0


def test_bsm_greeks_match_finite_differences_with_dividend_yield():
    import math
    from dataclasses import replace

    from quant.derivatives.bsm import OptionSpec, bsm_price, greeks

    spec = OptionSpec(spot=103.0, strike=100.0, rate=0.04, vol=0.27,
                      t_years=0.8, is_call=True, dividend_yield=0.015)
    g = greeks(spec)
    h = 1e-3
    up = bsm_price(replace(spec, spot=spec.spot + h))
    down = bsm_price(replace(spec, spot=spec.spot - h))
    delta_fd = (up - down) / (2 * h)
    gamma_fd = (up - 2 * bsm_price(spec) + down) / (h * h)
    vol_up = bsm_price(replace(spec, vol=spec.vol + h))
    vol_down = bsm_price(replace(spec, vol=spec.vol - h))
    vega_per_point_fd = (vol_up - vol_down) / (2 * h) / 100
    day_theta_fd = (bsm_price(replace(spec, t_years=spec.t_years - 1 / 365))
                    - bsm_price(spec))
    assert math.isclose(g.delta, delta_fd, rel_tol=1e-6)
    assert math.isclose(g.gamma, gamma_fd, rel_tol=2e-5)
    assert math.isclose(g.vega_per_point, vega_per_point_fd, rel_tol=1e-6)
    assert math.isclose(g.theta_per_day, day_theta_fd, rel_tol=2e-3, abs_tol=1e-5)


def test_bsm_deterministic_limit_and_invalid_domain():
    import math

    import pytest
    from quant.derivatives.bsm import OptionSpec, bsm_price, greeks

    call = OptionSpec(spot=100, strike=95, rate=0.03, vol=0, t_years=1,
                      is_call=True, dividend_yield=0.01)
    expected = math.exp(-0.03) * max(100 * math.exp(0.02) - 95, 0)
    assert bsm_price(call) == pytest.approx(expected)
    for bad in (OptionSpec(-1, 100, .02, .2, 1),
                OptionSpec(100, 100, .02, .2, -1),
                OptionSpec(100, 100, .02, float("nan"), 1)):
        with pytest.raises(ValueError):
            bsm_price(bad)
    with pytest.raises(ValueError, match="positive"):
        greeks(call)
