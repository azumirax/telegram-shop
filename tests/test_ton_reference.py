"""استعلام و برآورد هزینه با دو منبع ساختگی و اعداد قابل بازسازی."""

import asyncio
import json
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal, localcontext
from fractions import Fraction
from typing import Any
from unittest.mock import AsyncMock

import pytest
from test_omniston import _COVER, _SAMPLE, _TIME, Stream, _wire

from app import swapwallet, ton_reference
from app.omniston import USDT_JETTON, Omniston
from app.swapwallet import Observation as DisplayPrice
from app.swapwallet import SwapObserver
from app.ton_pricing import NANO, Pricing
from app.ton_reference import Limits, Reference
from app.ton_replacement import ManualPurchase, estimate, gross_micro
from app.ton_sales import Stock

_TIME_MS = int(_TIME.timestamp()) * 1000
_DISPLAY = DisplayPrice(Decimal(290789), _TIME + timedelta(milliseconds=200), _TIME)
_POLICY = Pricing(
    min_nano=NANO,
    max_nano=200 * NANO,
    markup_bps=500,
    min_profit_toman=1000,
    max_fee_toman=60_000,
    quote_seconds=60,
    max_age_seconds=300,
)
_MANUAL = ManualPurchase(
    direct_ton_verified=True,
    jetton=USDT_JETTON,
    gross_micro=74_640_000,
    principal_toman=21_757_560,
    step_micro=10_000,
    trade_fee_micro=186_600,
    trade_fee_toman=0,
    withdrawal_micro=0,
    withdrawal_toman=2_300,
    min_withdrawal_micro=5_000_000,
    extra_toman=90,
)
_STOCK = Stock(200 * NANO, 38_000_000, 0)
_ARGS: dict[str, Any] = {
    "stock": _STOCK,
    "fee_nano": 235_000_000,
    "reserve_nano": NANO,
    "gas_available_nano": 260_000_000,
}


class Market:
    def __init__(self, patch: pytest.MonkeyPatch):
        self.ws = Stream(patch)
        self.fetch = AsyncMock(return_value=_DISPLAY)
        patch.setattr(swapwallet, "fetch_usdt_toman", self.fetch)
        self.observer = SwapObserver(
            clock=lambda: self.ws.now - timedelta(milliseconds=100)
        )
        patch.setattr(ton_reference, "_now", lambda: self.ws.now)
        self.ws.ws.send.side_effect = self.send
        self.requests: list[dict[str, Any]] = []
        self.final = _wire()
        self.final["quote_id"] = "independent"
        self.ref = Reference(Omniston(), observer=self.observer)

    async def send(self, raw: str) -> None:
        message = json.loads(raw)
        if message["id"] == 2:
            return
        params = message["params"]
        self.requests.append(params)
        if len(self.requests) == 1:
            if "output_units" in params:
                first = _wire(_SAMPLE[2])
            else:
                first = _wire((101, _MANUAL.net_micro, 101 * NANO, 100_495_000_000, 40))
            self.ws.open(first)
        else:
            self.ws.open(self.final)


@pytest.fixture(autouse=True)
def market(monkeypatch: pytest.MonkeyPatch) -> Market:
    return Market(monkeypatch)


@pytest.mark.parametrize("by_budget", [False, True])
def test_independent_final_volume_and_reference(
    market: Market, by_budget: bool
) -> None:
    selector: dict[str, Any] = (
        {"budget": 23_000_000} if by_budget else {"target_nano": 100 * NANO}
    )
    with localcontext() as ctx:
        ctx.prec = 6
        observation = asyncio.run(
            market.ref.observe(_MANUAL, _POLICY, **_ARGS, **selector)
        )
    first, second = market.requests
    if by_budget:
        assert first["input_units"] == str(_MANUAL.net_micro)
    else:
        assert first["output_units"] == str(100 * NANO)
    assert second["output_units"] == str(101 * NANO)
    assert market.fetch.call_count == 1
    assert not observation.financial_ready and observation.display == _DISPLAY
    assert observation.offer.input_micro == _COVER[1]
    value = observation.estimate
    assert value.target_nano == 100 * NANO
    assert value.reference_toman == Decimal("21704490.96")
    # The actual premium of 711 is neither capped at 450 nor added twice.
    assert value.delta_per_usdt == 711
    assert value.actual_toman == value.replacement_toman == 21_759_950
    assert (value.goods_toman, value.fee_toman) == (21_708_935, 51_016)
    assert value.total_toman == 22_794_381 and value.profit_floor_toman == 1_034_430
    assert market.ref.previous == (_TIME_MS + 200, Decimal(290789))


def test_cash_fee_withdrawal_last_trade_and_negative_delta(market: Market) -> None:
    offer = asyncio.run(
        market.ref.observe(_MANUAL, _POLICY, target_nano=100 * NANO, **_ARGS)
    ).offer
    manual = replace(
        _MANUAL,
        principal_toman=21_600_000,
        trade_fee_toman=10_000,
        trade_fee_micro=0,
        withdrawal_micro=186_600,
        withdrawal_toman=0,
    )
    value = estimate(offer, _DISPLAY, manual, _POLICY, target_nano=100 * NANO, **_ARGS)
    assert value.delta_per_usdt < 0
    assert value.reference_toman == Decimal("21704490.96")
    assert value.actual_toman == 21_610_090 and value.replacement_toman == 21_714_581
    assert value.delta_per_usdt == Fraction(Decimal("-104490.96")) / Fraction(
        Decimal("74.64")
    )
    high = replace(_STOCK, cost=48_000_000)
    fixed = _POLICY.model_copy(update={"markup_bps": 0, "markup_toman": 100_000})
    data = {**_ARGS, "stock": high}
    value = estimate(offer, _DISPLAY, manual, fixed, target_nano=100 * NANO, **data)
    assert (value.goods_toman, value.total_toman, value.fee_toman) == (
        24_000_000,
        24_100_000,
        56_400,
    )
    assert value.profit_floor_toman == 43_600


def test_gross_rounding_and_withdrawal() -> None:
    assert (
        gross_micro(_COVER[1], withdrawal_micro=0, trade_pips=2500, step_micro=10_000)
        == 74_640_000
    )
    assert (
        gross_micro(10_000_000, withdrawal_micro=0, trade_pips=2500, step_micro=10_000)
        == 10_030_000
    )
    assert (
        gross_micro(
            10_000_000, withdrawal_micro=700_000, trade_pips=2500, step_micro=10_000
        )
        == 10_730_000
    )
    with pytest.raises(ValueError):
        gross_micro(1, withdrawal_micro=0, trade_pips=1_000_000, step_micro=1)


@pytest.mark.parametrize(
    "fields",
    [
        {"direct_ton_verified": False},
        {"jetton": "USDT"},
        {"step_micro": 0},
        {"trade_fee_toman": 1},
        {"withdrawal_micro": 1},
        {"extra_toman": None},
        {"min_withdrawal_micro": 75_000_000},
        {"withdrawal_micro": -1},
        {"principal_toman": False},
    ],
)
def test_missing_or_ambiguous_costs(fields: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        replace(_MANUAL, **fields)


@pytest.mark.parametrize(
    "reason,changes",
    [
        ("conversion_gas", {"gas_available_nano": 259_999_999}),
        ("stock", {"stock": replace(_STOCK, held=100 * NANO)}),
        ("Insufficient profit", {"locked_toman": 21_760_950}),
        (
            "Fee exceeds",
            {"policy": _POLICY.model_copy(update={"max_fee_toman": 51_015})},
        ),
        (
            "different_purchase_volume",
            {"manual": replace(_MANUAL, gross_micro=74_650_000)},
        ),
        ("budget", {"budget": 22_794_380, "target_nano": None}),
        ("missing_supply", {"manual": None}),
        ("unknown_cost", {"fee_nano": None}),
    ],
)
def test_unsafe_cost_rejected(
    market: Market, reason: str, changes: dict[str, Any]
) -> None:
    args = {
        **_ARGS,
        "target_nano": 100 * NANO,
        "manual": _MANUAL,
        "policy": _POLICY,
        **changes,
    }
    with pytest.raises(ValueError, match=reason):
        asyncio.run(market.ref.observe(**args))
    if reason in {"missing_supply", "unknown_cost"}:
        assert not market.requests and not market.fetch.called


@pytest.mark.parametrize(
    "reason",
    [
        "jump",
        "stale",
        "market_time",
        "invalid_reference",
        "insufficient_output",
        "reused_quote",
    ],
)
def test_unusable_final_market_blocks_report(market: Market, reason: str) -> None:
    if reason == "jump":
        market.ref = Reference(
            Omniston(),
            observer=market.observer,
            previous=(_TIME_MS - 300, Decimal(280000)),
        )
    elif reason == "stale":
        market.fetch.return_value = replace(
            _DISPLAY, response_date=_TIME + timedelta(seconds=1)
        )
    elif reason == "market_time":
        market.ref = Reference(Omniston(), Limits(skew_ms=99), observer=market.observer)
    elif reason == "invalid_reference":
        market.fetch.return_value = replace(_DISPLAY, price=Decimal(0))
    elif reason == "insufficient_output":
        market.final["gas_budget"] = "260000836"
    elif reason == "reused_quote":
        market.final["quote_id"] = "quote-1"
    with pytest.raises(ValueError, match=reason):
        asyncio.run(
            market.ref.observe(_MANUAL, _POLICY, target_nano=100 * NANO, **_ARGS)
        )
    if reason == "jump":
        assert market.ref.halted
        with pytest.raises(ValueError, match="jump_review"):
            asyncio.run(
                market.ref.observe(_MANUAL, _POLICY, target_nano=100 * NANO, **_ARGS)
            )
        assert not market.requests


def test_display_expiring_after_first_stream_stops_calculation(market: Market) -> None:
    async def change(raw: str) -> None:
        await market.send(raw)
        if len(market.requests) == 2:
            market.ws.now += timedelta(minutes=5)

    market.ws.ws.send.side_effect = change
    with pytest.raises(ValueError):
        asyncio.run(
            market.ref.observe(_MANUAL, _POLICY, target_nano=100 * NANO, **_ARGS)
        )
    assert market.fetch.call_count == 1


def test_interrupted_display_request_releases_lock_without_reusing_rate(
    market: Market,
) -> None:
    async def scenario() -> None:
        ready = asyncio.Event()

        async def blocked(**kwargs: object) -> DisplayPrice:
            ready.set()
            await asyncio.Event().wait()
            return _DISPLAY

        market.fetch.side_effect = blocked
        task = asyncio.create_task(
            market.ref.observe(_MANUAL, _POLICY, target_nano=100 * NANO, **_ARGS)
        )
        await ready.wait()
        with pytest.raises(ValueError, match="busy"):
            await market.ref.observe(_MANUAL, _POLICY, target_nano=100 * NANO, **_ARGS)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        with pytest.raises(swapwallet.SwapUnavailable):
            market.observer.current()
        assert not market.requests

    asyncio.run(scenario())


def test_locked_offer_rechecked_at_its_own_quantity(market: Market) -> None:
    with pytest.raises(ValueError, match="locked_terms"):
        asyncio.run(
            market.ref.observe(
                _MANUAL, _POLICY, budget=23_000_000, locked_toman=21_760_951, **_ARGS
            )
        )
    assert not market.requests
    report = asyncio.run(
        market.ref.observe(
            _MANUAL, _POLICY, target_nano=100 * NANO, locked_toman=21_760_951, **_ARGS
        )
    )
    assert report.estimate.profit_floor_toman == _POLICY.min_profit_toman


def test_stricter_limits_only() -> None:
    with pytest.raises(ValueError):
        Limits(skew_ms=1001)
    with pytest.raises(ValueError):
        Limits(spread_bps=51)
    with pytest.raises(ValueError):
        Limits(timeout_ms=False)
