"""دفتر عمومی تتر. قیمت این مسیر ریال است و فقط اینجا به تومان تبدیل می‌شود."""

import json
import re
import ssl
import time
from dataclasses import dataclass
from decimal import Decimal
from http.client import HTTPSConnection

Level = tuple[int, Decimal]
PATH = "/v3/orderbook/USDTIRT"
HOST = "apiv2.nobitex.ir"


def _unique(items: list[tuple[str, object]]) -> dict[str, object]:
    if len(dict(items)) != len(items):
        raise ValueError("duplicate")
    return dict(items)


def _levels(rows: object, *, ascending: bool) -> tuple[Level, ...]:
    if not isinstance(rows, list) or not 1 <= len(rows) <= 1000:
        raise ValueError("depth")
    levels: list[Level] = []
    for row in rows:
        if (
            not isinstance(row, list)
            or len(row) != 2
            or not all(
                type(v) is str and re.fullmatch(r"[0-9]{1,15}(?:\.[0-9]{1,8})?", v)
                for v in row
            )
        ):
            raise ValueError("level")
        price, amount = map(Decimal, row)
        if price <= 0 or price % 10 or amount <= 0:
            raise ValueError("units")
        toman = int(price) // 10
        if levels and (toman <= levels[-1][0] if ascending else toman >= levels[-1][0]):
            raise ValueError("order")
        levels.append((toman, amount))
    return tuple(levels)


@dataclass(frozen=True)
class Book:
    timestamp_ms: int
    received_ms: int
    asks: tuple[Level, ...]
    bids: tuple[Level, ...]

    def cost(self, usdt: Decimal) -> Decimal:
        if not usdt.is_finite() or usdt <= 0:
            raise ValueError("quantity")
        remaining = usdt
        total = Decimal(0)
        for price, volume in self.asks:
            used = min(remaining, volume)
            total += used * price
            remaining -= used
            if not remaining:
                return total
        raise ValueError("insufficient_depth")

    def check(
        self,
        now_ms: int,
        *,
        previous: tuple[int, int] | None = None,
        max_age_ms: int = 5000,
        spread_bps: int = 50,
        jump_bps: int = 200,
    ) -> None:
        if (
            not self.timestamp_ms
            <= self.received_ms
            <= now_ms
            < self.timestamp_ms + max_age_ms
        ):
            raise ValueError("stale")
        ask, bid = self.asks[0][0], self.bids[0][0]
        if (ask - bid) * 10000 > bid * spread_bps:
            raise ValueError("spread")
        if previous:
            ts, prior = previous
            if self.timestamp_ms < ts or (ts == self.timestamp_ms and ask != prior):
                raise ValueError("clock")
            if abs(ask - prior) * 10000 > prior * jump_bps:
                raise ValueError("jump")


def parse(raw: bytes, received_ms: int) -> Book:
    if len(raw) > 262144:
        raise ValueError("size")
    data = json.loads(raw, object_pairs_hook=_unique)
    if not isinstance(data, dict) or data.get("status") != "ok":
        raise ValueError("status")
    ts = data.get("lastUpdate")
    if type(ts) is not int or not 0 < ts < 2**63:
        raise ValueError("time")
    asks = _levels(data.get("asks"), ascending=True)
    bids = _levels(data.get("bids"), ascending=False)
    if bids[0][0] >= asks[0][0]:
        raise ValueError("crossed")
    return Book(ts, received_ms, asks, bids)


def fetch() -> Book:
    conn = HTTPSConnection(HOST, timeout=3, context=ssl.create_default_context())
    try:
        conn.request(
            "GET",
            PATH,
            headers={
                "User-Agent": "TraderBot/Starino-1.0",
                "Accept": "application/json",
                "Cache-Control": "no-cache",
            },
        )
        response = conn.getresponse()
        if response.status != 200:
            raise ValueError(f"http_{response.status}")
        if (
            response.headers.get_content_type() != "application/json"
            or response.getheader("Age", "0") != "0"
        ):
            raise ValueError("headers")
        raw = response.read(262145)
        return parse(raw, time.time_ns() // 1000000)
    finally:
        conn.close()
