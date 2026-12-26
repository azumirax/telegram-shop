"""قرارداد عمومی تتر با پاسخ‌های ساختگی و بدون دسترسی به شبکه."""

import asyncio
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from email.utils import format_datetime

import httpx
import pytest

from app.swapwallet import Observation, RateLimited, SwapUnavailable, fetch_usdt_toman

NOW = datetime(2026, 1, 2, 3, 4, 5, 123456, tzinfo=UTC)
SECOND = NOW.replace(microsecond=0)
HEADERS = {
    "date": format_datetime(NOW, usegmt=True),
    "cache-control": "no-cache, no-store, max-age=0, must-revalidate",
    "content-type": "application/json; charset=UTF-8",
}
BODY = b'{"status":"OK","result":{"USDT/IRT":"295000.000000000001","TON/USDT":"77"}}'


def fetch(
    body: bytes = BODY,
    *,
    headers: dict[str, str] = HEADERS,
    status: int = 200,
    received: datetime = NOW,
) -> Observation:
    calls = 0
    times = iter((NOW, received))

    def handle(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        assert calls == 1
        assert request.method == "GET"
        assert str(request.url) == "https://swapwallet.app/api/v1/market/prices"
        assert not request.content
        assert "Authorization" not in request.headers
        assert "Cookie" not in request.headers
        assert request.headers["Accept-Encoding"] == "identity"
        assert "no-cache" in request.headers["Cache-Control"]
        return httpx.Response(status, headers=headers, content=body)

    return asyncio.run(
        fetch_usdt_toman(
            transport=httpx.MockTransport(handle), clock=lambda: next(times)
        )
    )


def test_observation_needs_independent_time_for_rate() -> None:
    observed = fetch()
    assert observed.price == Decimal("295000.000000000001")
    assert "295000" not in repr(observed)
    assert observed.received_at == NOW and observed.response_date == SECOND
    traded = NOW - timedelta(seconds=21)
    ends = NOW + timedelta(minutes=1)
    with pytest.raises(SwapUnavailable):
        observed.to_rate()
    with pytest.raises(SwapUnavailable):
        observed.to_rate(last_trade_at=traded)
    with pytest.raises(SwapUnavailable):
        observed.to_rate(valid_until=ends)
    with pytest.raises(ValueError):
        observed.to_rate(last_trade_at=NOW + timedelta(seconds=1), valid_until=ends)
    with pytest.raises(ValueError):
        observed.to_rate(last_trade_at=traded, valid_until=NOW)
    rate = observed.to_rate(last_trade_at=traded, valid_until=ends)
    assert rate.source == "swap_wallet" and rate.pair == "USDT/TOMAN"
    assert rate.value == observed.price and rate.as_of == traded
    assert (rate.received_at, rate.valid_until) == (NOW, ends)


@pytest.mark.parametrize(
    "value",
    [
        b'"0"',
        b'"-2"',
        b'"1.0e5"',
        b'"+2"',
        b'"00"',
        b'"1 "',
        b'"0.0000000000001"',
        b'"1000000000000000000"',
        b"295000",
        b"295000.0",
        b"true",
        b"null",
        b"NaN",
        b"[]",
    ],
)
def test_price_is_a_positive_bounded_decimal_string(value: bytes) -> None:
    with pytest.raises(SwapUnavailable):
        fetch(b'{"status":"OK","result":{"USDT/IRT":' + value + b"}}")


@pytest.mark.parametrize(
    "body",
    [
        b'{"status":"OK","result":{"TON/USDT":"3","USDT/IRR":"2950000"}}',
        b'{"status":"ERROR","result":{"USDT/IRT":"295000"}}',
        b'{"status":"OK","result":null}',
        b'{"status":"OK","status":"OK","result":{"USDT/IRT":"1"}}',
        b'{"status":"OK","result":{"USDT/IRT":"1","USDT/IRT":"2"}}',
        b'{"status":"OK","result":{"USDT/IRT":"1","else":NaN}}',
        b"[]",
        b"\xff",
        b"{}",
        BODY + b"{}",
        BODY + b" " * 262144,
    ],
)
def test_bad_response_has_no_fallback_and_hides_body(body: bytes) -> None:
    with pytest.raises(SwapUnavailable) as failure:
        fetch(body)
    assert "295000" not in str(failure.value)


@pytest.mark.parametrize(
    "overrides",
    [
        {"date": ""},
        {"date": "not an HTTP date"},
        {"date": format_datetime(NOW - timedelta(seconds=1), usegmt=True)},
        {"date": format_datetime(NOW + timedelta(seconds=1), usegmt=True)},
        {"age": "1"},
        {"age": "invalid"},
        {"cache-control": "public, max-age=3600"},
        {"content-type": "text/html"},
        {"content-type": "application/json; charset=iso-8859-1"},
        {"content-encoding": "unknown"},
        {"content-length": "5"},
        {"content-length": "262145"},
    ],
)
def test_stale_or_invalid_http_metadata(overrides: dict[str, str]) -> None:
    with pytest.raises(SwapUnavailable):
        fetch(headers={**HEADERS, **overrides})


def test_timeouts_and_clock_reversal() -> None:
    def timeout(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("private upstream error")

    with pytest.raises(SwapUnavailable) as failure:
        asyncio.run(fetch_usdt_toman(transport=httpx.MockTransport(timeout)))
    assert "private" not in str(failure.value)
    for offset in [-1, 6]:
        with pytest.raises(SwapUnavailable):
            fetch(received=NOW + timedelta(seconds=offset))


@pytest.mark.parametrize("status", [204, 301, 307, 401, 403, 500, 503])
def test_never_follow_redirect_or_accept_http_failure(status: int) -> None:
    with pytest.raises(SwapUnavailable):
        fetch(
            status=status, headers={**HEADERS, "location": "https://foreign.invalid/"}
        )


@pytest.mark.parametrize(
    ("header", "delay"),
    [
        ("90", 90),
        (format_datetime(NOW + timedelta(seconds=12), usegmt=True), 12),
        ("bad", None),
    ],
)
def test_backoff_without_immediate_retry(header: str, delay: int | None) -> None:
    with pytest.raises(RateLimited) as failure:
        fetch(status=429, headers={"retry-after": header})
    assert failure.value.retry_after == delay


def test_stream_limit_without_content_length() -> None:
    async def stream() -> None:
        async def handle(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, headers=HEADERS, content=chunks())

        async def chunks() -> AsyncIterator[bytes]:
            yield BODY
            yield b" " * 262144
            pytest.fail("Oversized body was not stopped")

        await fetch_usdt_toman(transport=httpx.MockTransport(handle), clock=lambda: NOW)
        pytest.fail("Oversized body was accepted")

    with pytest.raises(SwapUnavailable):
        asyncio.run(stream())
