import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

from app.orders import Stage
from app.ton_allocation import _FIELDS, _allocate, allocate
from app.ton_dispatch import Dispatcher


def test_remaining_weighted_cost_and_network_are_conserved() -> None:
    initial = dict(zip(_FIELDS, (103, 5, 9, 2, 8), strict=True))
    parts = initial.copy()
    # خرید مستقیم و تتر در یک کیف، شامل اختلاف منفی و بدون جمع دوباره اختلاف
    usdt, baseline = 73, 87
    for cost, fee in ((0, 1), (37, 2), (15, 6), (64, 2)):
        item = _allocate(parts, usdt, baseline, cost, fee)
        assert item["network_toman"] == fee
        for prefix, expected in (("", cost), ("network_", fee)):
            assert sum(item[prefix + k] for k in _FIELDS) == expected
            bought = item.get(prefix + "usdt_purchase_toman", 0)
            reference = item.get(prefix + "reference_toman", 0)
            assert item.get(prefix + "difference_toman", 0) == bought - reference
            assert 0 <= bought <= item[prefix + "purchase_toman"]
            usdt -= bought
            baseline -= reference
            for k in _FIELDS:
                parts[k] -= item[prefix + k]
                assert parts[k] >= 0
    assert not any(parts.values()) and usdt == baseline == 0


def test_direct_ton_has_no_implied_usdt_price() -> None:
    parts = dict(zip(_FIELDS, (2**62, 0, 7, 0, 3), strict=True))
    result = _allocate(parts, 0, 0, 2**62, 10)
    assert "reference_toman" not in result and "difference_toman" not in result
    assert not any(k.startswith("network_usdt") for k in result)
    assert all(result[k] + result["network_" + k] == parts[k] for k in _FIELDS)
    with pytest.raises(ValueError):
        _allocate(parts, 0, 0, 2**62, 11)


def test_no_estimate_for_legacy_or_inconsistent_stock() -> None:
    db = MagicMock()
    outcome = MagicMock()
    db.execute = AsyncMock(return_value=outcome)
    row = dict.fromkeys(_FIELDS, 10)
    row.update(usdt=10, baseline=8, remaining=50)
    wallet = uuid4()
    for complete, remaining in ((False, 50), (True, 51), (True, 50)):
        outcome.mappings.return_value.one.return_value = {
            **row,
            "complete": complete,
            "remaining": remaining,
        }
        result = asyncio.run(allocate(db, wallet, 25, 5))
        assert db.execute.await_args.args[1] == {"wallet": wallet}
        if not complete or remaining == 51:
            assert result == {}
        else:
            assert result["difference_toman"] == 1
            assert all(result[k] == 5 and result["network_" + k] == 1 for k in _FIELDS)


def test_emergency_before_claim_keeps_reservation() -> None:
    engine, sales, transport = MagicMock(), MagicMock(), MagicMock()
    sales.read = AsyncMock(
        return_value=SimpleNamespace(order=SimpleNamespace(state=Stage.RESERVED))
    )
    worker = Dispatcher(engine, sales, transport, 1)
    with (
        patch("app.ton_dispatch.orders.worker_account", AsyncMock()),
        patch(
            "app.ton_dispatch.fragment_policy.emergency", AsyncMock(return_value=True)
        ),
        patch("app.ton_dispatch.orders.mark_dispatch", AsyncMock()) as dispatch,
    ):
        assert asyncio.run(worker._claim(uuid4(), MagicMock())) is False
        dispatch.assert_not_awaited()


def test_emergency_after_claim_never_broadcasts_and_only_reconciles() -> None:
    engine, sales, transport = MagicMock(), MagicMock(), MagicMock()
    sale = SimpleNamespace(order=SimpleNamespace(state=Stage.RESERVED))
    sales.read = AsyncMock(return_value=sale)
    prepared = MagicMock()
    transport.prepare = AsyncMock(return_value=prepared)
    transport.broadcast_once = AsyncMock()
    transport.lookup = AsyncMock(return_value=None)
    engine.begin.return_value.__aenter__.return_value.scalar = AsyncMock(
        return_value=prepared.message
    )
    worker = Dispatcher(engine, sales, transport, 1)
    key = uuid4()
    with (
        patch("app.ton_dispatch.orders.worker_account", AsyncMock()),
        patch(
            "app.ton_dispatch.fragment_policy.emergency", AsyncMock(return_value=True)
        ),
        patch.object(Dispatcher, "_claim", AsyncMock(return_value=True)) as claim,
    ):
        assert asyncio.run(worker.process(key)) == Stage.UNKNOWN
        sale.order.state = Stage.UNKNOWN
        assert asyncio.run(worker.process(key)) == Stage.UNKNOWN
        claim.assert_awaited_once()
        transport.broadcast_once.assert_not_awaited()
        transport.lookup.assert_awaited_once_with(sale, prepared.message)


def test_ton_admin_wire_preserves_exact_component_values() -> None:
    from dataclasses import asdict
    from datetime import UTC, datetime

    from app.ton_admin import OrderRow
    from app.ton_api import _wire

    row = OrderRow(
        id=uuid4(),
        state="delivered",
        at=datetime.now(UTC),
        nano=100,
        total=2**62 + 100,
        payment_id=uuid4(),
        paid=2**62 + 100,
        cost=2**62,
        fee=3,
        fee_nano=1,
        profit=97,
        receipt=None,
        breakdown={"purchase_toman": 2**62, "network_toman": 3, "difference_toman": -5},
    )
    assert _wire(asdict(row))["breakdown"] == {
        "purchase_toman": str(2**62),
        "network_toman": "3",
        "difference_toman": "-5",
    }
