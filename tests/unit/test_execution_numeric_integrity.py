from dataclasses import replace
from decimal import Decimal
from uuid import uuid4

import pytest

from execution.reconciliation.engine import ExternalFill, InternalOrder, ReconciliationEngine, ReconciliationStatus
from risk.pre_trade.validation import TradeIntent, RiskVerdict
from risk.firewall.firewall import RiskFirewall


def test_ledger_only_entry_cannot_disappear():
    result, = ReconciliationEngine().reconcile({}, {}, ledger={'a': InternalOrder('a', 'AAPL', 1)})
    assert result.status == ReconciliationStatus.LEDGER_MISMATCH
    assert result.action == 'HALT'


@pytest.mark.parametrize('field,value', [('quantity', float('inf')), ('quantity', float('nan')),
                                        ('price', float('nan')), ('price', float('inf')),
                                        ('order_id', 'another')])
def test_invalid_fill_cannot_reconcile_as_matched(field, value):
    fill = replace(ExternalFill('a', 'AAPL', 1, 100), **{field: value})
    result, = ReconciliationEngine().reconcile({'a': InternalOrder('a', 'AAPL', 1)}, {'a': fill})
    assert result.action == 'HALT'
    assert result.status != ReconciliationStatus.MATCHED


def test_ledger_price_checked_against_market_fill_without_limit():
    result, = ReconciliationEngine().reconcile(
        {'a': InternalOrder('a', 'AAPL', 1)}, {'a': ExternalFill('a', 'AAPL', 1, 100)},
        ledger={'a': InternalOrder('a', 'AAPL', 1, 120)})
    assert result.action == 'HALT'
    assert result.status == ReconciliationStatus.LEDGER_MISMATCH


@pytest.mark.parametrize('value', [float('nan'), float('inf'), -float('inf')])
def test_nonfinite_tolerance_is_rejected(value):
    with pytest.raises(ValueError):
        ReconciliationEngine().reconcile({}, {}, price_tolerance=value)


def _intent(**changes):
    base = TradeIntent(uuid4(), uuid4(), 'buy', Decimal('1'), idempotency_key='unique',
                       authorized=True, price_source='paper')
    return replace(base, **changes)


@pytest.mark.parametrize('changes', [{'quantity': Decimal('NaN')}, {'quantity': Decimal('Infinity')},
                                     {'limit_price': Decimal('sNaN')}, {'side': 'invalid'},
                                     {'idempotency_key': ' '}, {'authorized': 'yes'}])
def test_invalid_intent_blocks_without_exception_or_key_reservation(changes):
    firewall = RiskFirewall()
    result = firewall.check(_intent(**changes), ref_price=Decimal('100'), current_position=Decimal('0'), data_age_s=0)
    assert result.verdict == RiskVerdict.BLOCK
    assert not firewall._seen_keys


@pytest.mark.parametrize('field', ['ref_price', 'current_position', 'current_position_notional',
                                   'portfolio_gross', 'portfolio_equity', 'portfolio_var'])
def test_nonfinite_risk_context_blocks(field):
    inputs = {'ref_price': Decimal('100'), 'current_position': Decimal('0'), 'data_age_s': 0}
    inputs[field] = Decimal('NaN')
    result = RiskFirewall().check(_intent(), **inputs)
    assert result.verdict == RiskVerdict.BLOCK


@pytest.mark.parametrize('field', ['quantity', 'price', 'fee', 'slippage'])
def test_fill_contract_rejects_infinity(field):
    from execution.fills.fill import Fill
    inputs = dict(order_id=uuid4(), instrument_id=uuid4(), quantity=Decimal('1'), price=Decimal('100'))
    inputs[field] = Decimal('Infinity')
    with pytest.raises(ValueError, match='finite'):
        Fill(**inputs)
