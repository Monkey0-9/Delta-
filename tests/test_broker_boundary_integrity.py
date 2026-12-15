from unittest.mock import Mock
import pytest
from execution.adapters.ibkr import IBKRClientPortalAdapter, IBKRError
from risk.kill_switch.kill_switch import KillSwitchBoard

@pytest.mark.parametrize("age", [None, -0.1, float("nan"), float("inf")])
def test_submit_rejects_invalid_age_before_network(monkeypatch, age):
    monkeypatch.setenv("DELTA_LIVE", "ARMED")
    post = Mock()
    monkeypatch.setattr("httpx.post", post)
    adapter = IBKRClientPortalAdapter(account_id="test", kill_board=KillSwitchBoard())
    with pytest.raises(IBKRError):
        adapter.submit("AAPL", "BUY", 1, 100, idempotency_key="key", data_age_s=age)
    post.assert_not_called()

@pytest.mark.parametrize("quantity", [float("nan"), float("inf"), -1, 0])
def test_submit_rejects_invalid_quantity_before_network(monkeypatch, quantity):
    monkeypatch.setenv("DELTA_LIVE", "ARMED")
    post = Mock()
    monkeypatch.setattr("httpx.post", post)
    adapter = IBKRClientPortalAdapter(account_id="test", kill_board=KillSwitchBoard())
    with pytest.raises(IBKRError):
        adapter.submit("AAPL", "BUY", quantity, 100, idempotency_key="key", data_age_s=0)
    post.assert_not_called()

def test_submit_requires_idempotency_key(monkeypatch):
    monkeypatch.setenv("DELTA_LIVE", "ARMED")
    post = Mock()
    monkeypatch.setattr("httpx.post", post)
    adapter = IBKRClientPortalAdapter(account_id="test", kill_board=KillSwitchBoard())
    with pytest.raises(IBKRError):
        adapter.submit("AAPL", "BUY", 1, 100, data_age_s=0)
    post.assert_not_called()
