"""تنها نرخ عمومی تتر به تومان. زمان پاسخ HTTP اعتبار نرخ بازار را ثابت نمی‌کند."""

import asyncio
import json
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from email.utils import format_datetime, parsedate_to_datetime
from math import ceil
from typing import Never

import httpx

from app.ton_pricing import Rate

_URL = "https://swapwallet.app/api/v1/market/prices"
_MAX_BYTES = 256 * 1024
_TIMEOUT_SECONDS = 5


class SwapUnavailable(ValueError):
    def __init__(self) -> None:
        super().__init__("Swap Wallet rate unavailable")


class RateLimited(SwapUnavailable):
    def __init__(self, retry_after: int | None) -> None:
        super().__init__()
        self.retry_after = retry_after


@dataclass(frozen=True, slots=True, repr=False)
class Observation:
    price: Decimal
    received_at: datetime
    response_date: datetime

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
                if response.status_code == 429:
                    raise RateLimited(
                        _retry_after(response.headers.get("retry-after", ""), clock())
                    )
                if response.status_code != 200:
                    raise SwapUnavailable
                date = _http_date(response.headers.get("date", ""))
                body = await _read(response)
                received = clock()
                if (
                    started.utcoffset() is None
                    or received.utcoffset() is None
                    or not started
                    <= received
                    <= started + timedelta(seconds=_TIMEOUT_SECONDS)
                    or not started.replace(microsecond=0) <= date <= received
                ):
                    raise SwapUnavailable
                return Observation(_price(body), received, date)
    except RateLimited:
        raise
    except (
        httpx.HTTPError,
        TimeoutError,
        ValueError,
        OverflowError,
        RecursionError,
        InvalidOperation,
    ):
        raise SwapUnavailable from None
