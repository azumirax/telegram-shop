import asyncio
from datetime import UTC, datetime, timedelta
from decimal import Decimal, localcontext
from fractions import Fraction
from math import ceil
from typing import Literal

import pytest

from app.ton_pricing import (
    NANO,
    Pricing,
    Quote,
    Rate,
    RateBook,
    Rates,
    check_cost,
    quote,
)

NOW = datetime(2026, 1, 1, tzinfo=UTC)
POLICY = Pricing(
    min_nano=1,
    max_nano=10 * NANO,
    markup_bps=500,
    max_fee_toman=708,
    min_profit_toman=0,
    quote_seconds=420,
    max_age_seconds=600,
)


def market(now: datetime = NOW, ton: str = "2.4", usdt: str = "295000") -> Rates:
    def rate(source: Literal["wallet", "swap_wallet"], price: str) -> Rate:
        return Rate(
            source=source,
            pair="TON/USDT" if source == "wallet" else "USDT/TOMAN",
            value=Decimal(price),
            as_of=now,
            received_at=now,
            valid_until=now + timedelta(hours=1),
        )

    return Rates(
        wallet=rate("wallet", ton),
        swap=rate("swap_wallet", usdt),
        max_nano=8 * NANO,
    )


def test_exact_prices_and_shop_fee() -> None:
    rates = market()
    assert rates.base == 708_000
    assert rates.selling_price(POLICY) == 743_400
    order = quote(rates, POLICY, NOW, nano=NANO, fee_nano=1_000_000)
    assert (order.nano, order.cost, order.total) == (NANO, 708_000, 743_400)
    assert (order.fee, order.profit) == (708, 34_692)
    by_budget = quote(rates, POLICY, NOW, budget=743_400, fee_nano=0)
    assert by_budget.nano == order.nano and by_budget.total == order.total
    assert by_budget.profit == 35_400


@pytest.mark.parametrize("fixed", [True, False])
def test_fractional_rates_and_inverse_maximize_within_budget(fixed: bool) -> None:
    policy = POLICY
    if fixed:
        policy = Pricing.model_validate(
            {**POLICY.model_dump(), "markup_bps": 0, "markup_toman": 1234}
        )
    with localcontext() as context:
        context.prec = 3
        rates = market(ton="2.400000000009", usdt="295000.000000001")
        price = Fraction(2_400_000_000_009, 10**12) * Fraction(
            295_000_000_000_001, 10**9
        )
        if not fixed:
            price *= Fraction(105, 100)
        for budget in [policy.markup_toman + 1, 10_000, 743_400, 1_234_567]:
            order = quote(rates, policy, NOW, budget=budget, fee_nano=0)
            assert order.total == ceil(price * order.nano / NANO) + policy.markup_toman
            assert order.total <= budget
            assert price * (order.nano + 1) / NANO + policy.markup_toman > budget
            assert Quote.model_validate_json(order.model_dump_json()) == order
            assert Quote.model_validate(order.model_dump(mode="json")) == order


def test_expiry_and_revalidation_are_independent() -> None:
    rates = market()
    order = quote(rates, POLICY, NOW, nano=NANO, fee_nano=0)
    order.require_live(NOW + timedelta(minutes=6))
    rates.require_live(order.expires_at, POLICY)
    with pytest.raises(ValueError):
        order.require_live(order.expires_at)
    with pytest.raises(ValueError):
        order.require_live(NOW - timedelta(microseconds=1))
    with pytest.raises(ValueError):
        quote(rates, POLICY, NOW + timedelta(minutes=10), nano=NANO, fee_nano=0)
    with pytest.raises(ValueError):
        quote(rates, POLICY, NOW.replace(tzinfo=None), nano=NANO, fee_nano=0)
    # A fresh quote is not permission to increase the accepted total.
    with pytest.raises(ValueError, match="Insufficient profit"):
        check_cost(order.total, market(ton="3").cost(order.nano), 0, POLICY)
    with pytest.raises(ValueError, match="Fee exceeds"):
        check_cost(order.total, order.cost, 709, POLICY)


@pytest.mark.parametrize(
    "updates",
    [
        {"max_nano": 0},
        {"min_nano": 99, "max_nano": 98},
        {"min_profit_toman": -1},
        {"max_fee_toman": True},
        {"markup_bps": 0},
        {"markup_toman": 1},
        {"markup_bps": 1.5},
        {"refresh_minutes": 0},
        {"max_age_seconds": -5},
        {"quote_seconds": 0},
    ],
)
def test_invalid_policy(updates: dict[str, object]) -> None:
    with pytest.raises(ValueError):
        Pricing.model_validate({**POLICY.model_dump(), **updates})


@pytest.mark.parametrize(
    "value",
    [2.4, True, "0", "-1", "1e-13", "1e+18", "NaN", Decimal("Infinity"), None],
)
def test_invalid_rates(value: object) -> None:
    with pytest.raises(ValueError):
        Rate.model_validate({**market().wallet.model_dump(), "value": value})


def test_reject_wrong_pair_old_duplicate_or_expired_sources() -> None:
    rates = market()
    invalid: list[dict[str, object]] = [
        {"source": "swap_wallet"},
        {"pair": "USDT/TOMAN"},
        {"pair": "TON/IRR"},
        {"as_of": NOW + timedelta(seconds=1)},
        {"as_of": 123},
        {"as_of": "0001-01-01T00:00:00+03:30"},
        {"valid_until": NOW},
    ]
    for values in invalid:
        with pytest.raises(ValueError):
            Rate.model_validate({**rates.wallet.model_dump(), **values})
    with pytest.raises(ValueError):
        Rates(wallet=rates.swap, swap=rates.swap, max_nano=NANO)
    unsafe = rates.wallet.model_copy(update={"pair": "TON/IRR"})
    with pytest.raises(ValueError):
        Rates(wallet=unsafe, swap=rates.swap, max_nano=NANO)
    for field in ("wallet", "swap"):
        data = rates.model_dump()
        data[field]["valid_until"] = NOW + timedelta(seconds=5)
        expired = Rates.model_validate(data)
        with pytest.raises(ValueError):
            quote(expired, POLICY, NOW + timedelta(seconds=5), nano=NANO, fee_nano=0)
        with pytest.raises(ValueError):
            quote(expired, POLICY, NOW - timedelta(seconds=1), nano=NANO, fee_nano=0)


@pytest.mark.parametrize(
    "nano,budget,fee",
    [
        (None, None, 0),
        (NANO, 100, 0),
        (True, None, 0),
        (0, None, 0),
        (None, -1, 0),
        (None, 2**63, 0),
        (8 * NANO + 1, None, 0),
        (None, 7_000_000, 0),
        (1, None, 1),
        (NANO, None, 1_000_001),
        (NANO, None, -1),
    ],
)
def test_unsafe_quote(nano: int | None, budget: int | None, fee: int) -> None:
    with pytest.raises(ValueError):
        quote(market(), POLICY, NOW, nano=nano, budget=budget, fee_nano=fee)


def test_minimum_profit_and_snapshot_integrity() -> None:
    policy = Pricing.model_validate({**POLICY.model_dump(), "min_profit_toman": 35_400})
    order = quote(market(), policy, NOW, budget=743_400, fee_nano=0)
    with pytest.raises(ValueError, match="Insufficient profit"):
        quote(market(), policy, NOW, budget=743_400, fee_nano=1)
    assert order.profit == 35_400
    for field in ["profit", "budget", "fee", "cost", "total", "nano", "expires_at"]:
        with pytest.raises(ValueError):
            Quote.model_validate(
                {**order.model_dump(), field: NOW if field == "expires_at" else 1}
            )


class Feed:
    def __init__(self) -> None:
        self.now = NOW
        self.rates = market(self.now)
        self.broken = ""
        self.calls = 0
        self.book = RateBook(
            self.wallet, self.swap, lambda: self.now, timeout_seconds=5
        )

    async def wallet(self) -> tuple[Rate, int]:
        self.calls += 1
        if self.broken == "wallet":
            raise ConnectionError
        return self.rates.wallet, self.rates.max_nano

    async def swap(self) -> Rate:
        if self.broken == "swap":
            raise TimeoutError
        return self.rates.swap


@pytest.mark.parametrize("source", ["wallet", "swap"])
def test_dynamic_refresh_and_failure_invalidate_both_sources(source: str) -> None:
    async def exercise() -> None:
        feed = Feed()
        book = feed.book
        first = await book.refresh_if_due(POLICY)
        feed.now += timedelta(minutes=5, microseconds=-1)
        assert await book.refresh_if_due(POLICY) == first
        assert feed.calls == 1
        feed.now += timedelta(microseconds=1)
        feed.broken = source
        with pytest.raises(ValueError, match="unavailable"):
            await book.refresh_if_due(POLICY)
        with pytest.raises(ValueError):
            book.current(POLICY)
        feed.broken = ""
        feed.now += timedelta(minutes=1)
        feed.rates = market(feed.now, "2.5")
        fast = Pricing.model_validate({**POLICY.model_dump(), "refresh_minutes": 1})
        assert not book.due(POLICY)
        assert await book.refresh_if_due(fast) == feed.rates
        assert feed.calls == 3
        feed.now += timedelta(minutes=1)
        with pytest.raises(ValueError, match="Old response"):
            await book.refresh_if_due(fast)
        with pytest.raises(ValueError):
            book.current(POLICY)

    asyncio.run(exercise())


def test_late_response_cannot_overwrite_newer_cycle() -> None:
    async def exercise() -> None:
        feed = Feed()
        started, release = asyncio.Event(), asyncio.Event()

        async def slow_wallet() -> tuple[Rate, int]:
            result = await feed.wallet()
            if feed.calls == 1:
                started.set()
                await release.wait()
            return result

        book = RateBook(slow_wallet, feed.swap, lambda: feed.now, timeout_seconds=5)
        late = asyncio.create_task(book.refresh_if_due(POLICY))
        await started.wait()
        feed.now += timedelta(minutes=5)
        feed.rates = market(feed.now, "2.6")
        await book.refresh_if_due(POLICY)
        release.set()
        with pytest.raises(ValueError, match="Obsolete"):
            await late
        assert book.current(POLICY) == feed.rates
        feed.now += timedelta(minutes=5)
        old = market(feed.now).model_dump()
        old["wallet"]["as_of"] = NOW + timedelta(minutes=4)
        feed.rates = Rates.model_validate(old)
        with pytest.raises(ValueError, match="moved backwards"):
            await book.refresh_if_due(POLICY)
        with pytest.raises(ValueError):
            book.current(POLICY)

    asyncio.run(exercise())


def test_cancelled_refresh_cannot_reopen_old_price() -> None:
    async def exercise() -> None:
        feed = Feed()
        started = asyncio.Event()

        async def wallet() -> tuple[Rate, int]:
            result = await feed.wallet()
            if feed.calls == 2:
                started.set()
                await asyncio.Event().wait()
            return result

        book = RateBook(wallet, feed.swap, lambda: feed.now, timeout_seconds=5)
        await book.refresh_if_due(POLICY)
        feed.now += timedelta(minutes=5)
        task = asyncio.create_task(book.refresh_if_due(POLICY))
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        with pytest.raises(ValueError):
            book.current(POLICY)
        feed.now += timedelta(minutes=5)
        feed.rates = market(feed.now)
        assert await book.refresh_if_due(POLICY) == feed.rates

    asyncio.run(exercise())
