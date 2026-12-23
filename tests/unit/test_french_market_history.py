import pytest

from scripts.build_french_market_history import parse_market_returns

HEADER = ",Mkt-RF,SMB,HML,RF\n"


def test_market_reconstructs_total_return_from_percent_excess_and_risk_free():
    assert parse_market_returns("Notes\n" + HEADER + "19260701,1.2,0,0,0.01\n") == [("1926-07-01", .0121)]


@pytest.mark.parametrize("rows", [
    "19260701,-99.99,0,0,0\n",
    "19260701,nan,0,0,0\n",
    "19260701,-100,0,0,0\n",
    "19260701,1,0,0,0\n19260701,1,0,0,0\n",
])
def test_invalid_history_rejected(rows):
    with pytest.raises(ValueError):
        parse_market_returns(HEADER + rows)
