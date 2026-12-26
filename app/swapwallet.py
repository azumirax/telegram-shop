"""تنها نرخ عمومی تتر به تومان. زمان پاسخ HTTP اعتبار نرخ بازار را ثابت نمی‌کند."""

import asyncio
import json
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from email.utils import format_datetime, parsedate_to_datetime
from fractions import Fraction
from math import ceil
from typing import Literal, Never

import httpx

from app.ton_pricing import Rate

_URL = "https://swapwallet.app/api/v1/market/prices"
_MAX_BYTES = 256 * 1024
_TIMEOUT_SECONDS = 5


class SwapUnavailable(ValueError):
    def __init__(self) -> None:
        super().__init__("Swap Wallet rate unavailable")


class _Transient(SwapUnavailable):
    def __init__(self, retry_after: int | None = None) -> None:
        super().__init__()
        self.retry_after = retry_after


class RateLimited(_Transient):
    pass


@dataclass(frozen=True, slots=True, repr=False)
class Observation:
    price: Decimal
    received_at: datetime
    response_date: datetime

    def jumped(self, previous: Decimal, limit_bps: int) -> bool:
        before = Fraction(previous)
        return abs(Fraction(self.price) - before) * 10_000 > before * limit_bps

    def to_rate(
        self,
        *,
        last_trade_at: datetime | None = None,
        valid_until: datetime | None = None,
    ) -> Rate:
        """هر دو زمان باید از شاهد معتبر مربوط به همین معامله به دست آمده باشند."""
        if (
            not isinstance(last_trade_at, datetime)
            or not isinstance(valid_until, datetime)
            or last_trade_at.utcoffset() is None
            or valid_until.utcoffset() is None
            # HTTP Date has whole-second precision.
            or last_trade_at.replace(microsecond=0) > self.response_date
        ):
            raise SwapUnavailable
        return Rate(
            source="swap_wallet",
            pair="USDT/TOMAN",
            value=self.price,
            as_of=last_trade_at,
            received_at=self.received_at,
            valid_until=valid_until,
        )


def _unique(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise SwapUnavailable
    return result


def _invalid_number(_: str) -> Never:
    raise SwapUnavailable


def _price(body: bytearray) -> Decimal:
    data = json.loads(
        body.decode("utf-8"),
        object_pairs_hook=_unique,
        parse_float=Decimal,
        parse_constant=_invalid_number,
    )
    if not isinstance(data, dict) or data.get("status") != "OK":
        raise SwapUnavailable
    result = data.get("result")
    value = result.get("USDT/IRT") if isinstance(result, dict) else None
    if not isinstance(value, str) or not re.fullmatch(
        r"(?:0|[1-9][0-9]{0,17})(?:\.[0-9]{1,12})?", value
    ):
        raise SwapUnavailable
    price = Decimal(value)
    if price <= 0:
        raise SwapUnavailable
    return price


def _http_date(value: str) -> datetime:
    date = parsedate_to_datetime(value)
    if date.tzinfo != UTC or format_datetime(date, usegmt=True) != value:
        raise SwapUnavailable
    return date


def _retry_after(value: str, now: datetime) -> int | None:
    if re.fullmatch(r"[0-9]{1,10}", value):
        return int(value)
    try:
        return max(0, ceil((_http_date(value) - now).total_seconds()))
    except (ValueError, OverflowError):
        return None


async def _read(response: httpx.Response) -> bytearray:
    headers = response.headers
    size = headers.get("content-length")
    directives = {
        s.strip().lower() for s in headers.get("cache-control", "").split(",")
    }
    if (
        not re.fullmatch(
            r'application/json(?:\s*;\s*charset=(?:utf-8|"utf-8"))?',
            headers.get("content-type", "").lower(),
        )
        or headers.get("content-encoding", "identity").lower() != "identity"
        or headers.get("age", "0") != "0"
        or "no-store" not in directives
        or (
            size is not None
            and (not size.isascii() or not size.isdecimal() or int(size) > _MAX_BYTES)
        )
    ):
        raise SwapUnavailable
    body = bytearray()
    async for chunk in response.aiter_bytes():
        if len(body) + len(chunk) > _MAX_BYTES:
            raise SwapUnavailable
        body.extend(chunk)
    if size is not None and len(body) != int(size):
        raise SwapUnavailable
    return body


def _now() -> datetime:
    return datetime.now(UTC)


async def fetch_usdt_toman(
    *,
    transport: httpx.AsyncBaseTransport | None = None,
    clock: Callable[[], datetime] = _now,
) -> Observation:
    """یک بار خواندن عمومی. زمان‌بندی و رعایت وقفه ۴۲۹ بر عهده فراخوان است."""
    try:
        async with (
            asyncio.timeout(_TIMEOUT_SECONDS),
            httpx.AsyncClient(
                transport=transport,
                auth=None,
                trust_env=False,
                follow_redirects=False,
                timeout=_TIMEOUT_SECONDS,
                headers={
                    "Accept": "application/json",
                    "Accept-Encoding": "identity",
                    "Cache-Control": "no-cache, no-store",
                },
            ) as client,
        ):
            started = clock()
            async with client.stream("GET", _URL) as response:
                if response.status_code == 429 or 500 <= response.status_code < 600:
                    failure = RateLimited if response.status_code == 429 else _Transient
                    raise failure(
                        _retry_after(response.headers.get("retry-after", ""), clock())
                    )
                if response.status_code != 200:
                    raise SwapUnavailable
                date = _http_date(response.headers.get("date", ""))
                body = await _read(response)
                received = clock()
                elapsed_limit = timedelta(seconds=_TIMEOUT_SECONDS)
                if (
                    started.utcoffset() is None
                    or received.utcoffset() is None
                    or not started <= received <= started + elapsed_limit
                    or not started.replace(microsecond=0) <= date <= received
                ):
                    raise SwapUnavailable
                return Observation(_price(body), received, date)
    except _Transient:
        raise
    except (httpx.TransportError, TimeoutError):
        raise _Transient from None
    except (
        httpx.HTTPError,
        ValueError,
        OverflowError,
        RecursionError,
        InvalidOperation,
    ):
        raise SwapUnavailable from None


Status = Literal[
    "idle", "refreshing", "ok", "expired", "unavailable", "temporary", "rate_limited"
]


class SwapObserver:
    """یک نمونه مشترک در پردازشگر دریافت نرخ. سابقه موفق فقط برای پایش است."""

    def __init__(
        self,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        clock: Callable[[], datetime] = _now,
    ) -> None:
        self._transport = transport
        self._clock = clock
        self._lock = asyncio.Lock()
        self._attempt: datetime | None = None
        self._last_success: Observation | None = None
        self._previous_success: Observation | None = None
        self._status: Status = "idle"
        self._backoff = 1
        self._lifetime = 0
        self._retry_not_before: datetime | None = None

    @property
    def status(self) -> Status:
        return self._status

    @property
    def last_success(self) -> Observation | None:
        return self._last_success

    @property
    def previous_success(self) -> Observation | None:
        return self._previous_success

    @property
    def retry_not_before(self) -> datetime | None:
        return self._retry_not_before

    def _due(self, now: datetime, minutes: int) -> bool:
        if type(minutes) is not int or not 1 <= minutes < 2**31:
            raise ValueError("Invalid refresh interval")
        if (
            now.utcoffset() is None
            or (self._attempt is not None and now < self._attempt)
            or (self._last_success is not None and now < self._last_success.received_at)
        ):
            self._status = "unavailable"
            raise SwapUnavailable
        if self._retry_not_before is not None and now < self._retry_not_before:
            return False
        if self._status == "ok":
            # A longer polling interval must not extend the life of a cached observation.
            minutes = min(minutes, self._lifetime)
        if self._attempt is None or self._status == "expired":
            return True
        return now - self._attempt >= timedelta(minutes=minutes)

    def current(self, refresh_minutes: int = 5) -> Observation:
        """فقط مشاهده همین دوره. تبدیل به نرخ همچنان زمان مستقل معامله می‌خواهد."""
        if self._due(self._clock(), refresh_minutes) and self._status == "ok":
            self._status = "expired"
        if self._status != "ok" or self._last_success is None:
            raise SwapUnavailable
        return self._last_success

    def _cooldown(self, error: _Transient, minutes: int) -> None:
        self._status = "rate_limited" if isinstance(error, RateLimited) else "temporary"
        self._backoff = min(8, self._backoff * 2)
        delay = max(60 * minutes * self._backoff, error.retry_after or 0)
        assert self._attempt is not None
        now = max(self._clock(), self._attempt).astimezone(UTC)
        self._retry_not_before = now + min(
            timedelta(seconds=delay), datetime.max.replace(tzinfo=UTC) - now
        )

    async def refresh_if_due(self, refresh_minutes: int = 5) -> Observation:
        """فراخوانی در هر نوبت زمان‌بند با فاصله جاری پنل. بدون تکرار فوری."""
        async with self._lock:
            now = self._clock()
            if not self._due(now, refresh_minutes):
                return self.current(refresh_minutes)
            self._attempt = now
            self._retry_not_before = None
            self._status = "refreshing"
            try:
                observed = await fetch_usdt_toman(
                    transport=self._transport, clock=self._clock
                )
                if observed.received_at < now:
                    raise SwapUnavailable
            except _Transient as error:
                self._cooldown(error, refresh_minutes)
                raise
            else:
                self._backoff = 1
                self._lifetime = refresh_minutes
                self._previous_success = self._last_success
                self._last_success = observed
                self._status = "ok"
                return self.current(refresh_minutes)
            finally:
                # Includes cancellation. A failed refresh cannot revive a previous price.
                if self._status == "refreshing":
                    self._status = "unavailable"
