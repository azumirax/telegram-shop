"""سنجش خواندنی حجم نهایی. هیچ مقداری از این مسیر وارد کیف یا سفارش نمی‌شود."""

import asyncio
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from fractions import Fraction

from app.omniston import Offer, Omniston, gross_output
from app.swapwallet import Observation as DisplayPrice
from app.swapwallet import SwapObserver
from app.ton_pricing import Pricing
from app.ton_replacement import Estimate, ManualPurchase, estimate
from app.ton_sales import Stock

_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_MS = timedelta(milliseconds=1)


def _now() -> datetime:
    return datetime.now(UTC)


@dataclass(frozen=True, kw_only=True)
class Limits:
    timeout_ms: int = 3_000
    max_age_ms: int = 5_000
    skew_ms: int = 1_000
    spread_bps: int = 50
    jump_bps: int = 200

    def __post_init__(self) -> None:
        for value, cap in (
            (self.timeout_ms, 3_000),
            (self.max_age_ms, 5_000),
            (self.skew_ms, 1_000),
            (self.spread_bps, 50),
            (self.jump_bps, 200),
        ):
            if type(value) is not int or not 1 <= value <= cap:
                raise ValueError("reference_limits")


@dataclass(frozen=True)
class Observation:
    """فقط برای بازبینی تاریخی. اشتراک پیشنهاد دیگر معتبر نیست."""

    offer: Offer
    display: DisplayPrice
    estimate: Estimate

    @property
    def financial_ready(self) -> bool:
        # The public last trade carries no execution time, depth or firm price.
        return False


class Reference:
    def __init__(
        self,
        omni: Omniston,
        limits: Limits = Limits(),
        *,
        previous: tuple[int, Decimal] | None = None,
        observer: SwapObserver | None = None,
    ):
        self._omni = omni
        self._limits = limits
        self._previous = previous
        self._halted = False
        self._observer = observer or SwapObserver()
        self._gate = asyncio.Lock()

    @property
    def halted(self) -> bool:
        return self._halted

    @property
    def previous(self) -> tuple[int, Decimal] | None:
        return self._previous

    def _check(
        self, display: DisplayPrice, minutes: int, offer: Offer | None = None
    ) -> None:
        limits = self._limits
        now = _now()
        if not display.price.is_finite() or display.price <= 0:
            raise ValueError("invalid_reference")
        if (
            display is not self._observer.current(minutes)
            or not display.response_date
            <= display.received_at
            <= now
            < display.received_at + timedelta(minutes=minutes)
        ):
            raise ValueError("stale_reference")
        received_ms = (display.received_at - _EPOCH) // _MS
        if self._previous:
            last_ms, last_price = self._previous
            if received_ms < last_ms or (
                received_ms == last_ms and last_price != display.price
            ):
                raise ValueError("stale_reference")
            if display.jumped(last_price, limits.jump_bps):
                self._halted = True
                raise ValueError("jump")
        prior = self._observer.previous_success
        if prior and display.jumped(prior.price, limits.jump_bps):
            self._halted = True
            raise ValueError("jump")
        self._previous = (received_ms, display.price)
        # Only reception skew. Never infer market time from HTTP Date.
        if offer and (
            not offer.as_of
            <= offer.received_at
            <= now
            < offer.as_of + limits.max_age_ms * _MS
            or abs(offer.received_at - display.received_at) > limits.skew_ms * _MS
        ):
            raise ValueError("market_time")

    async def _target(
        self,
        manual: ManualPurchase,
        display: DisplayPrice,
        policy: Pricing,
        fee_nano: int,
        target: int | None,
        budget: int | None,
    ) -> tuple[int, int, str]:
        # This first stream determines *only* a volume and a gas allowance.
        # Never extrapolate its rate or use its input amount as a final cost.
        if target is not None:
            if (
                type(target) is not int
                or not policy.min_nano <= target <= policy.max_nano
            ):
                raise ValueError("quantity")
            async with self._omni.quote(output_nano=target) as live:
                initial = live.current()
                return target, initial.gas_nano, initial.quote_id
        if type(budget) is not int or not 0 < budget < 2**63:
            raise ValueError("budget")
        available = (budget - policy.markup_toman) * 10_000 // (
            10_000 + policy.markup_bps
        ) - manual.cash_fees
        upper = min(
            manual.gross_micro, available * 1_000_000 // Fraction(display.price)
        )
        gross = upper // manual.step_micro * manual.step_micro
        units = gross - manual.trade_fee_micro - manual.withdrawal_micro
        if units < max(1, manual.min_withdrawal_micro):
            raise ValueError("budget")
        async with self._omni.quote(input_micro=units) as live:
            q = live.current()
            self._check(display, policy.refresh_minutes, q)
            lower = min(
                q.minimum_nano,
                q.output_nano * (1_000_000 - self._omni.slippage_pips) // 1_000_000,
            )
            quantity = lower - q.gas_nano - fee_nano
            if not policy.min_nano <= quantity <= policy.max_nano:
                raise ValueError("quantity")
            return quantity, q.gas_nano, q.quote_id

    async def observe(
        self,
        manual: ManualPurchase | None,
        policy: Pricing,
        *,
        fee_nano: int,
        gas_available_nano: int,
        stock: Stock,
        reserve_nano: int,
        target_nano: int | None = None,
        budget: int | None = None,
        locked_toman: int | None = None,
    ) -> Observation:
        if self._halted:
            raise ValueError("jump_review")
        if self._gate.locked():
            raise ValueError("busy")
        if manual is None:
            raise ValueError("missing_supply")
        if locked_toman is not None and (
            type(locked_toman) is not int
            or not 0 < locked_toman < 2**63
            or target_nano is None
        ):
            raise ValueError("locked_terms")
        if (target_nano is None) == (budget is None):
            raise ValueError("specify_one_volume")
        if any(
            type(x) is not int or not 0 <= x < 2**63
            for x in (fee_nano, gas_available_nano, reserve_nano)
        ):
            raise ValueError("unknown_cost")
        async with self._gate, asyncio.timeout(self._limits.timeout_ms / 1000):
            display = await self._observer.refresh_if_due(policy.refresh_minutes)
            self._check(display, policy.refresh_minutes)
            target, gas, first_id = await self._target(
                manual, display, policy, fee_nano, target_nano, budget
            )
            gross = gross_output(target, fee_nano, gas, self._omni.slippage_pips)
            async with self._omni.quote(output_nano=gross) as live:
                q = live.current()
                if q.quote_id == first_id:
                    raise ValueError("reused_quote")
                live.check(q)
                self._check(display, policy.refresh_minutes, q)
                result = estimate(
                    q,
                    display,
                    manual,
                    policy,
                    target_nano=target,
                    fee_nano=fee_nano,
                    gas_available_nano=gas_available_nano,
                    stock=stock,
                    reserve_nano=reserve_nano,
                    budget=budget,
                    locked_toman=locked_toman,
                )
                await asyncio.sleep(0)
                live.check(q)
                self._check(display, policy.refresh_minutes, q)
                return Observation(q, display, result)
