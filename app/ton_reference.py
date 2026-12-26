"""سنجش خواندنی حجم نهایی. هیچ مقداری از این مسیر وارد کیف یا سفارش نمی‌شود."""

import asyncio
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from app import nobitex
from app.nobitex import Book
from app.omniston import Offer, Omniston, gross_output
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
    book_timestamp_ms: int
    book_received_ms: int
    estimate: Estimate


class Reference:
    def __init__(
        self,
        omni: Omniston,
        limits: Limits = Limits(),
        *,
        previous: tuple[int, int] | None = None,
    ):
        self._omni = omni
        self._limits = limits
        self._previous = previous
        self._halted = False
        self._pending: asyncio.Task[Book] | None = None
        self._gate = asyncio.Lock()

    @property
    def halted(self) -> bool:
        return self._halted

    @property
    def previous(self) -> tuple[int, int] | None:
        return self._previous

    def _start_book(self) -> asyncio.Task[Book]:
        # Cancellation cannot stop a running HTTPS request in a thread. Keep
        # ownership through completion to prevent overlapping requests.
        if self._pending is not None and not self._pending.done():
            raise ValueError("book_busy")
        self._pending = asyncio.create_task(asyncio.to_thread(nobitex.fetch))
        self._pending.add_done_callback(
            lambda t: None if t.cancelled() else t.exception()
        )
        return self._pending

    def _check_book(self, book: Book, offer: Offer | None = None) -> None:
        limits = self._limits
        now = _now()
        try:
            book.check(
                (now - _EPOCH) // _MS,
                previous=self._previous,
                max_age_ms=limits.max_age_ms,
                spread_bps=limits.spread_bps,
                jump_bps=limits.jump_bps,
            )
        except ValueError as error:
            if str(error) == "jump":
                self._halted = True
            raise
        self._previous = (book.timestamp_ms, book.asks[0][0])
        if offer and (
            not offer.as_of
            <= offer.received_at
            <= now
            < offer.as_of + limits.max_age_ms * _MS
            or abs(offer.received_at - (_EPOCH + book.received_ms * _MS))
            > limits.skew_ms * _MS
        ):
            raise ValueError("market_time")

    async def _target(
        self,
        manual: ManualPurchase,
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
        book = await asyncio.shield(self._start_book())
        self._check_book(book)
        available = (budget - policy.markup_toman) * 10_000 // (
            10_000 + policy.markup_bps
        ) - manual.cash_fees
        upper = min(manual.gross_micro, available * 1_000_000 // book.asks[0][0])
        gross = upper // manual.step_micro * manual.step_micro
        units = gross - manual.trade_fee_micro - manual.withdrawal_micro
        if units < max(1, manual.min_withdrawal_micro):
            raise ValueError("budget")
        async with self._omni.quote(input_micro=units) as live:
            q = live.current()
            self._check_book(book, q)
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
        if self._gate.locked() or (
            self._pending is not None and not self._pending.done()
        ):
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
            target, gas, first_id = await self._target(
                manual, policy, fee_nano, target_nano, budget
            )
            gross = gross_output(target, fee_nano, gas, self._omni.slippage_pips)
            pending = self._start_book()
            async with self._omni.quote(output_nano=gross) as live:
                q = live.current()
                if q.quote_id == first_id:
                    raise ValueError("reused_quote")
                book = await asyncio.shield(pending)
                live.check(q)
                self._check_book(book, q)
                result = estimate(
                    q,
                    book,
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
                self._check_book(book, q)
                return Observation(q, book.timestamp_ms, book.received_ms, result)
