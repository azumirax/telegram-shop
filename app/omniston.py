"""اشتراک خواندنی یک پیشنهاد مستقل خرید TON با تتر روی TON."""

from __future__ import annotations

import asyncio
import json
import re
import time
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager, suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

from websockets.asyncio.client import ClientConnection, connect
from websockets.exceptions import WebSocketException
from websockets.protocol import State

_RPC = "stonfi.omni.v1beta8.QuoteRpc.Quote"
USDT_JETTON = "EQCxE6mUtQJKFnGfaROTKOt1lZbDiiX1kCixRv7Nw2Id_sDs"
_USDT: dict[str, object] = {"ton": {"jetton": USDT_JETTON}}
_NATIVE: dict[str, object] = {"ton": {"native": {}}}
_PIPS = 1_000_000
_MAX = 2**63 - 1
_MAX_SLIPPAGE = 5_000
_MAX_AGE_MS = 5_000
_MAX_BYTES = 65536


class QuoteUnavailable(ValueError):
    """رد داده بدون انعکاس پاسخ یا مشخصات ارتباط در گزارش."""


class _Direct(connect):
    def process_redirect(self, exc: Exception) -> Exception:
        # The two fixed WSS endpoints are the entire allowlist.
        return exc


def _now() -> datetime:
    return datetime.now(UTC)


def _integer(value: object, low: int = 1, high: int = _MAX) -> int:
    if type(value) is not int or not low <= value <= high:
        raise QuoteUnavailable("integer")
    return value


def _units(value: object, low: int = 1) -> int:
    if not isinstance(value, str) or not re.fullmatch(r"0|[1-9][0-9]{0,18}", value):
        raise QuoteUnavailable("units")
    return _integer(int(value), low)


def _id(value: object) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[!-~]{1,256}", value):
        raise QuoteUnavailable("identifier")
    return value


def _object(value: object) -> dict[str, object]:
    if not isinstance(value, dict):
        raise QuoteUnavailable("object")
    return value


def _unique(items: list[tuple[str, object]]) -> dict[str, object]:
    result = dict(items)
    if len(result) != len(items):
        raise QuoteUnavailable("duplicate")
    return result


async def _receive(ws: ClientConnection) -> dict[str, object]:
    raw = await ws.recv()
    if len(raw) > _MAX_BYTES or not isinstance(raw, str):
        raise QuoteUnavailable("frame")
    try:
        value = _object(json.loads(raw, object_pairs_hook=_unique))
    except (ValueError, RecursionError):
        raise QuoteUnavailable("json") from None
    if value.get("jsonrpc") != "2.0" or "error" in value:
        raise QuoteUnavailable("rpc")
    return value


async def _event(ws: ClientConnection, subscription: int) -> dict[str, object]:
    message = await _receive(ws)
    params = _object(message.get("params"))
    event = _object(params.get("result"))
    if (
        message.get("method") != _RPC
        or "id" in message
        or "error" in params
        or _integer(params.get("subscription"), 0) != subscription
        or len(event) != 1
    ):
        raise QuoteUnavailable("subscription")
    return event


def gross_output(
    target_nano: int, fee_nano: int, gas_nano: int, slippage_pips: int = _MAX_SLIPPAGE
) -> int:
    """حجم درخواست تازه، با کنترل دوباره گس و حداقل خروجی در همان پاسخ."""
    needed = _integer(target_nano) + _integer(fee_nano, 0) + _integer(gas_nano)
    denominator = _PIPS - _integer(slippage_pips, 0, _MAX_SLIPPAGE)
    return _integer((needed * _PIPS + denominator - 1) // denominator)


def _route(
    swap: dict[str, object], amount: int, output: int, fee: int
) -> tuple[str, ...]:
    routes = swap.get("routes")
    if not isinstance(routes, list) or len(routes) != 1:
        raise QuoteUnavailable("routes")
    steps = _object(routes[0]).get("steps")
    if not isinstance(steps, list) or not 1 <= len(steps) <= 8:
        raise QuoteUnavailable("steps")
    path: list[str] = []
    asset = _USDT
    for item in steps:
        step = _object(item)
        chunks = step.get("chunks")
        if (
            step.get("input_asset") != asset
            or not isinstance(chunks, list)
            or not 1 <= len(chunks) <= 16
        ):
            raise QuoteUnavailable("route")
        asset = _object(step.get("output_asset"))
        if asset != _NATIVE:
            ton = _object(asset.get("ton"))
            jetton = ton.get("jetton")
            if (
                len(asset) != 1
                or len(ton) != 1
                or not isinstance(jetton, str)
                or not re.fullmatch(r"[A-Za-z0-9_-]{48}", jetton)
            ):
                raise QuoteUnavailable("asset")
        in_units = out_units = 0
        path.append(json.dumps(asset, sort_keys=True))
        for part in chunks:
            chunk = _object(part)
            path.append(_id(chunk.get("protocol")))
            in_units += _units(chunk.get("input_units"))
            out_units += _units(chunk.get("output_units"))
        if in_units != amount:
            raise QuoteUnavailable("route_input")
        amount = out_units
    if asset != _NATIVE or amount not in (output, output + fee):
        raise QuoteUnavailable("route_output")
    return tuple(path)


@dataclass(frozen=True)
class Offer:
    quote_id: str
    input_micro: int
    output_nano: int
    minimum_nano: int
    gas_nano: int
    estimated_gas_nano: int
    impact_pips: int
    protocol_fee_nano: int
    as_of: datetime
    received_at: datetime
    route: tuple[str, ...] = field(repr=False)

    def require_coverage(self, target_nano: int, fee_nano: int) -> None:
        if (
            self.minimum_nano
            < _integer(target_nano) + _integer(fee_nano, 0) + self.gas_nano
        ):
            raise QuoteUnavailable("insufficient_output")


@dataclass(frozen=True)
class _Request:
    output_nano: int | None
    input_micro: int | None
    slippage: int

    def payload(self) -> str:
        if (self.output_nano is None) == (self.input_micro is None):
            raise QuoteUnavailable("specify_one_volume")
        amount = (
            {"input_units": str(_integer(self.input_micro))}
            if self.output_nano is None
            else {"output_units": str(_integer(self.output_nano))}
        )
        params = {
            "input_asset": _USDT,
            "output_asset": _NATIVE,
            **amount,
            "settlement_params": [
                {
                    "swap": {
                        "max_price_slippage_pips": self.slippage,
                        "max_routes": 1,
                        "allow_risky_routes": False,
                    }
                }
            ],
        }
        return json.dumps({"jsonrpc": "2.0", "id": 1, "method": _RPC, "params": params})

    def parse(self, event: dict[str, object], rfq_id: str) -> Offer:
        if "no_quote" in event:
            raise QuoteUnavailable("no_quote")
        data = _object(event.get("quote_updated"))
        swap = _object(data.get("swap"))
        if (
            data.get("rfq_id") != rfq_id
            or "order" in data
            or data.get("input_asset") != _USDT
            or data.get("output_asset") != _NATIVE
            or "integrator_address" in data
            or _units(data.get("integrator_fee_units"), 0)
        ):
            raise QuoteUnavailable("unexpected_terms")
        amount = _units(data.get("input_units"))
        output = _units(data.get("output_units"))
        minimum = _units(swap.get("min_output_amount"))
        gas = _units(data.get("gas_budget"))
        estimate = _units(data.get("estimated_gas_consumption"))
        fee = _units(data.get("protocol_fee_units"), 0)
        if (
            estimate > gas
            or not output - output * self.slippage // _PIPS <= minimum <= output
            or self.input_micro is not None
            and amount != self.input_micro
            # Exact-out may overshoot by a fraction of a micro-USDT step.
            or self.output_nano is not None
            and not self.output_nano
            <= output
            <= self.output_nano + (self.output_nano * _MAX_SLIPPAGE // _PIPS)
        ):
            raise QuoteUnavailable("volume")
        timestamp = _integer(_units(data.get("quote_timestamp")), 1, 253402300799)
        return Offer(
            _id(data.get("quote_id")),
            amount,
            output,
            minimum,
            gas,
            estimate,
            _integer(swap.get("price_impact_pips"), 0, _PIPS),
            fee,
            datetime.fromtimestamp(timestamp, UTC),
            _now(),
            (_id(data.get("resolver_id")), *_route(swap, amount, output, fee)),
        )


class LiveQuote:
    """اعتبار پیشنهاد به همین اتصال و آخرین پیام آن محدود است."""

    def __init__(self, ws: ClientConnection, offer: Offer, max_age_ms: int):
        self._ws = ws
        self._offer: Offer | None = offer
        self._age = timedelta(milliseconds=max_age_ms)
        self._started = time.monotonic_ns()
        self._limit = max_age_ms * 1_000_000
        self._error = "not_live"

    def current(self) -> Offer:
        q = self._offer
        now = _now()
        elapsed = time.monotonic_ns() - self._started
        if (
            q is None
            or self._ws.state != State.OPEN
            or not q.as_of <= q.received_at <= now < q.as_of + self._age
            or not 0 <= elapsed < self._limit
        ):
            self._offer = None
            raise QuoteUnavailable(self._error)
        return q

    def check(self, offer: Offer) -> None:
        if self.current() is not offer:
            raise QuoteUnavailable("superseded")

    async def _watch(self, sub: int, rfq: str, request: _Request) -> None:
        try:
            previous = self.current()
            seen = {previous.quote_id}
            async with asyncio.timeout(self._age.total_seconds()):
                for _ in range(64):
                    event = await _event(self._ws, sub)
                    if event == {"keep_alive": {}}:
                        continue
                    self._offer = None
                    updated = request.parse(event, rfq)
                    if (
                        updated.as_of < previous.as_of
                        or updated.received_at < previous.received_at
                        or updated.quote_id in seen
                        or updated.route != previous.route
                    ):
                        raise QuoteUnavailable("stream_changed")
                    seen.add(updated.quote_id)
                    self._offer = updated
                    previous = self.current()
        except QuoteUnavailable as error:
            self._error = str(error)
        except (WebSocketException, OSError):
            self._error = "disconnected"
        finally:
            self._offer = None


async def _unsubscribe(ws: ClientConnection, subscription: int) -> None:
    # Closing this dedicated socket also ends the stream if the write fails.
    if ws.state == State.OPEN:
        with suppress(OSError, WebSocketException):
            async with asyncio.timeout(1):
                await ws.send(
                    json.dumps(
                        {
                            "jsonrpc": "2.0",
                            "id": 2,
                            "method": _RPC + ".unsubscribe",
                            "params": [subscription],
                        }
                    )
                )


@dataclass(frozen=True, kw_only=True)
class Omniston:
    sandbox: bool = False
    timeout_ms: int = 3000
    max_age_ms: int = _MAX_AGE_MS
    slippage_pips: int = _MAX_SLIPPAGE
    _gate: asyncio.Lock = field(
        init=False, default_factory=asyncio.Lock, repr=False, compare=False
    )

    def __post_init__(self) -> None:
        if type(self.sandbox) is not bool:
            raise QuoteUnavailable("environment")
        _integer(self.timeout_ms, 1, 3000)
        _integer(self.max_age_ms, 1, _MAX_AGE_MS)
        _integer(self.slippage_pips, 0, _MAX_SLIPPAGE)

    @asynccontextmanager
    async def quote(
        self, *, output_nano: int | None = None, input_micro: int | None = None
    ) -> AsyncIterator[LiveQuote]:
        request = _Request(output_nano, input_micro, self.slippage_pips)
        payload = request.payload()
        host = (
            "wss://omni-ws-sandbox.ston.fi" if self.sandbox else "wss://omni-ws.ston.fi"
        )
        if self._gate.locked():
            raise QuoteUnavailable("busy")
        async with self._gate, AsyncExitStack() as stack:
            try:
                async with asyncio.timeout(self.timeout_ms / 1000):
                    ws = await stack.enter_async_context(
                        _Direct(
                            host,
                            proxy=None,
                            compression=None,
                            max_size=_MAX_BYTES,
                            max_queue=4,
                            close_timeout=1,
                            open_timeout=self.timeout_ms / 1000,
                        )
                    )
                    await ws.send(payload)
                    response = await _receive(ws)
                    if _integer(response.get("id")) != 1 or "method" in response:
                        raise QuoteUnavailable("request_id")
                    sub = _integer(response.get("result"), 0)
                    stack.push_async_callback(_unsubscribe, ws, sub)
                    ack = _object((await _event(ws, sub)).get("ack"))
                    rfq = _id(ack.get("rfq_id"))
                    if not re.fullmatch(r"[a-fA-F0-9]{64}", rfq):
                        raise QuoteUnavailable("rfq_id")
                    # Heartbeats can precede the first quote too. Keep the
                    # original request deadline and validate every subscription.
                    for _ in range(64):
                        event = await _event(ws, sub)
                        if event != {"keep_alive": {}}:
                            break
                    else:
                        raise QuoteUnavailable("no_quote")
                    first = request.parse(event, rfq)
                    live = LiveQuote(ws, first, self.max_age_ms)
                    live.current()
            except (WebSocketException, OSError):
                raise QuoteUnavailable("connection") from None
            watcher = asyncio.create_task(live._watch(sub, rfq, request))
            try:
                # Drain already buffered invalidations before exposing the first quote.
                await asyncio.sleep(0)
                live.current()
                yield live
            finally:
                live._offer = None
                watcher.cancel()
                await asyncio.gather(watcher, return_exceptions=True)
