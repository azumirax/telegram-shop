"""قیمت قطعی با دو منبع مستقل، بدون محاسبه ممیز شناور یا ارتباط با شبکه."""

import asyncio
import re
from collections.abc import Callable, Coroutine
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from fractions import Fraction
from math import ceil
from typing import Annotated, Any, Literal, Protocol, Self

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, model_validator

NANO = 10**9
_MAX = 2**63 - 1
Positive = Annotated[int, Field(gt=0, le=_MAX)]
Nonnegative = Annotated[int, Field(ge=0, le=_MAX)]
Seconds = Annotated[int, Field(gt=0, le=2**31 - 1)]


def _utc(value: object) -> datetime:
    if isinstance(value, str) and "T" in value:
        value = datetime.fromisoformat(value)
    if not isinstance(value, datetime) or value.utcoffset() is None:
        raise ValueError("Timezone required")
    try:
        return value.astimezone(UTC)
    except OverflowError as error:
        raise ValueError("Invalid timestamp") from error


Instant = Annotated[datetime, BeforeValidator(_utc)]


def _decimal(value: object) -> Decimal:
    # JSON stores the exact rate as text. Never convert a binary float.
    if isinstance(value, str) and re.fullmatch(
        r"[0-9]{1,30}(?:\.[0-9]{1,12})?(?:[eE][+-]?[0-9]{1,2})?", value
    ):
        value = Decimal(value)
    if not isinstance(value, Decimal) or not value.is_finite() or value <= 0:
        raise ValueError("Positive decimal rate required")
    exponent = value.as_tuple().exponent
    if not isinstance(exponent, int) or exponent < -12 or value.adjusted() >= 18:
        raise ValueError("Rate outside supported precision")
    return value


class _Snapshot(BaseModel):
    model_config = ConfigDict(
        strict=True,
        frozen=True,
        extra="forbid",
        hide_input_in_errors=True,
        revalidate_instances="always",
    )


class Pricing(_Snapshot):
    min_nano: Positive
    max_nano: Positive
    markup_bps: Nonnegative = 0
    # پیشنهاد برای سود ثابت، یک مبلغ به ازای کل سفارش است.
    markup_toman: Nonnegative = 0
    max_fee_toman: Nonnegative
    min_profit_toman: Nonnegative
    quote_seconds: Seconds
    max_age_seconds: Seconds
    refresh_minutes: int = Field(default=5, gt=0, le=2**31 - 1)

    @model_validator(mode="after")
    def check_policy(self) -> Self:
        if self.max_nano < self.min_nano:
            raise ValueError("Invalid quantity limits")
        if bool(self.markup_bps) == bool(self.markup_toman):
            raise ValueError("Choose one positive markup")
        return self


class Rate(_Snapshot):
    source: Literal["wallet", "swap_wallet"]
    pair: Literal["TON/USDT", "USDT/TOMAN"]
    value: Annotated[Decimal, BeforeValidator(_decimal)]
    as_of: Instant
    received_at: Instant
    valid_until: Instant

    @model_validator(mode="after")
    def check_source(self) -> Self:
        if (self.source == "wallet") != (self.pair == "TON/USDT"):
            raise ValueError("Unexpected source for pair")
        if not self.as_of <= self.received_at < self.valid_until:
            raise ValueError("Invalid source timestamps")
        return self


class Rates(_Snapshot):
    wallet: Rate
    swap: Rate
    max_nano: Positive

    @model_validator(mode="after")
    def check_pair(self) -> Self:
        if self.wallet.source != "wallet" or self.swap.source != "swap_wallet":
            raise ValueError("Both authorized sources required")
        return self

    def require_live(self, now: datetime, policy: Pricing) -> None:
        now = _utc(now)
        for rate in (self.wallet, self.swap):
            if not rate.received_at <= now < rate.valid_until or (
                now - rate.as_of >= timedelta(seconds=policy.max_age_seconds)
            ):
                raise ValueError("Stale or unavailable rate")

    @property
    def base(self) -> Fraction:
        return Fraction(self.wallet.value) * Fraction(self.swap.value)

    def cost(self, nano: int) -> int:
        _amount(nano)
        cost = ceil(self.base * nano / NANO)
        _amount(cost)
        return cost

    def selling_price(self, policy: Pricing) -> Fraction:
        """تومان هر TON پیش از سود ثابت سفارش، بدون گرد کردن."""
        return self.base * (10_000 + policy.markup_bps) / 10_000


def _amount(value: int, minimum: int = 0) -> None:
    if type(value) is not int or not minimum <= value <= _MAX:
        raise ValueError("Invalid amount")


class Margin(Protocol):
    @property
    def markup_bps(self) -> int: ...

    @property
    def markup_toman(self) -> int: ...

    @property
    def max_fee_toman(self) -> int: ...

    @property
    def min_profit_toman(self) -> int: ...


def charge(base: Fraction, policy: Margin) -> int:
    """سود روی هزینه کل، با یک گرد کردن به نفع پوشش هزینه."""
    total = ceil(base * (10_000 + policy.markup_bps) / 10_000) + policy.markup_toman
    _amount(total, 1)
    return total


def check_cost(total: int, cost: int, fee: int, policy: Margin) -> int:
    """کنترل برآورد اولیه یا به‌روز در برابر مبلغ قفل شده، پیش از ارسال."""
    _amount(total, 1)
    _amount(cost, 1)
    _amount(fee)
    if fee > policy.max_fee_toman:
        raise ValueError("Fee exceeds limit")
    profit = total - cost - fee
    if profit < policy.min_profit_toman:
        raise ValueError("Insufficient profit")
    return profit


def _quantity(rates: Rates, policy: Pricing, budget: int) -> int:
    _amount(budget, policy.markup_toman + 1)
    return ((budget - policy.markup_toman) * NANO) // rates.selling_price(policy)


class Quote(_Snapshot):
    nano: Positive
    budget: Positive | None
    total: Positive
    cost: Positive
    fee_nano: Nonnegative
    fee: Nonnegative
    profit: Nonnegative
    policy: Pricing
    rates: Rates
    issued_at: Instant
    expires_at: Instant

    @model_validator(mode="after")
    def check_snapshot(self) -> Self:
        self.rates.require_live(self.issued_at, self.policy)
        if (
            not self.policy.min_nano
            <= self.nano
            <= min(self.policy.max_nano, self.rates.max_nano)
        ):
            raise ValueError("Quantity outside executable range")
        if self.budget is not None and (
            self.total > self.budget
            or self.nano != _quantity(self.rates, self.policy, self.budget)
        ):
            raise ValueError("Invalid budget conversion")
        if (
            self.expires_at - self.issued_at
            != timedelta(seconds=self.policy.quote_seconds)
            or self.total != _charge(self.rates, self.policy, self.nano)
            or self.cost != self.rates.cost(self.nano)
            or self.fee != self.rates.cost(self.fee_nano)
            or self.profit != check_cost(self.total, self.cost, self.fee, self.policy)
        ):
            raise ValueError("Inconsistent quote")
        return self

    def require_live(self, now: datetime) -> None:
        if not self.issued_at <= _utc(now) < self.expires_at:
            raise ValueError("Quote not active")


def _charge(rates: Rates, policy: Pricing, nano: int) -> int:
    return charge(rates.base * nano / NANO, policy)


def quote(
    rates: Rates,
    policy: Pricing,
    now: datetime,
    *,
    fee_nano: int,
    nano: int | None = None,
    budget: int | None = None,
) -> Quote:
    if (nano is None) == (budget is None):
        raise ValueError("Specify quantity or budget")
    now = _utc(now)
    rates.require_live(now, policy)
    if budget is not None:
        nano = _quantity(rates, policy, budget)
    assert nano is not None
    _amount(nano, 1)
    total = _charge(rates, policy, nano)
    cost = rates.cost(nano)
    fee = rates.cost(fee_nano)
    return Quote(
        nano=nano,
        budget=budget,
        total=total,
        cost=cost,
        fee_nano=fee_nano,
        fee=fee,
        profit=check_cost(total, cost, fee, policy),
        rates=rates,
        policy=policy,
        issued_at=now,
        expires_at=now + timedelta(seconds=policy.quote_seconds),
    )


class RateBook:
    """کش موقت یک پردازشگر. سیاست جاری در هر نوبت از بیرون داده می‌شود."""

    def __init__(
        self,
        wallet_ton_usdt: Callable[[], Coroutine[Any, Any, tuple[Rate, int]]],
        swap_usdt_toman: Callable[[], Coroutine[Any, Any, Rate]],
        clock: Callable[[], datetime],
        *,
        timeout_seconds: int,
    ) -> None:
        _amount(timeout_seconds, 1)
        self._wallet = wallet_ton_usdt
        self._swap = swap_usdt_toman
        self._clock = clock
        self._timeout = timeout_seconds
        self._attempt: datetime | None = None
        self._interval: int | None = None
        self._latest: Rates | None = None
        self._available = False

    def invalidate(self) -> None:
        self._available = False
        self._attempt = None

    def due(self, policy: Pricing) -> bool:
        if self._attempt is None:
            return True
        elapsed = _utc(self._clock()) - self._attempt
        # A longer interval never revives a previously expired observation.
        minutes = min(policy.refresh_minutes, self._interval or policy.refresh_minutes)
        return elapsed < timedelta(0) or elapsed >= timedelta(minutes=minutes)

    def current(self, policy: Pricing) -> Rates:
        if not self._available or self._latest is None or self.due(policy):
            raise ValueError("Rate refresh required")
        self._latest.require_live(self._clock(), policy)
        return self._latest

    async def refresh_if_due(self, policy: Pricing) -> Rates:
        if not self.due(policy):
            return self.current(policy)
        # Invalidate before any await, including timeout, failure and cancellation.
        self._available = False
        started = _utc(self._clock())
        if self._attempt is not None and started < self._attempt:
            raise ValueError("Clock moved backwards")
        self._attempt = started
        self._interval = policy.refresh_minutes
        try:
            async with asyncio.timeout(self._timeout), asyncio.TaskGroup() as group:
                wallet_task = group.create_task(self._wallet())
                swap_task = group.create_task(self._swap())
        except (TimeoutError, ExceptionGroup):
            raise ValueError("Rate source unavailable") from None
        if started != self._attempt or self.due(policy):
            raise ValueError("Obsolete refresh")
        offer = wallet_task.result()
        if not isinstance(offer, tuple) or len(offer) != 2:
            raise ValueError("Missing executable offer")
        wallet, limit = offer
        rates = Rates(wallet=wallet, swap=swap_task.result(), max_nano=limit)
        rates.require_live(self._clock(), policy)
        if min(rates.wallet.received_at, rates.swap.received_at) < started:
            raise ValueError("Old response")
        if self._latest is not None and (
            rates.wallet.as_of < self._latest.wallet.as_of
            or rates.swap.as_of < self._latest.swap.as_of
        ):
            raise ValueError("Source time moved backwards")
        self._latest = rates
        self._available = True
        return rates
