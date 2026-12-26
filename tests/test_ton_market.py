import asyncio
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from email.utils import format_datetime

import httpx
import pytest

from app.swapwallet import SwapObserver
from app.ton_market import MarketCycle
from app.ton_pricing import NANO, Pricing, Rate, quote
from app.ton_settings import TonSettings

CONFIG = TonSettings(
    sale_enabled=True,
    pricing=Pricing(
        min_nano=1,
        max_nano=2 * NANO,
        markup_bps=500,
        min_profit_toman=0,
        max_fee_toman=500,
        quote_seconds=120,
        max_age_seconds=900,
    ),
)


@pytest.mark.parametrize("verified", [False, True])
def test_observation_and_wallet_cycle(verified: bool) -> None:
    async def exercise() -> None:
        now = datetime(2026, 1, 1, tzinfo=UTC)
        requests = 0
        status = 200

        def handle(req: httpx.Request) -> httpx.Response:
            nonlocal requests
            requests += 1
            return httpx.Response(
                status,
                headers={
                    "date": format_datetime(now, usegmt=True),
                    "cache-control": "no-store",
                },
                json={
                    "status": "OK",
                    "result": {"USDT/IRT": "295000", "TON/USDT": "12", "TON/IRT": "55"},
                },
            )

        async def offer() -> tuple[Rate, int]:
            return Rate(
                source="wallet",
                pair="TON/USDT",
                value=Decimal("2.4"),
                as_of=now,
                received_at=now,
                valid_until=now + timedelta(minutes=15),
            ), NANO

        observer = SwapObserver(
            transport=httpx.MockTransport(handle), clock=lambda: now
        )
        cycle = MarketCycle(
            observer,
            offer,
            lambda: now,
            timeout_seconds=3,
            validity=(
                lambda observation: (
                    now - timedelta(seconds=1),
                    now + timedelta(minutes=15),
                )
            )
            if verified
            else None,
        )
        assert await cycle.refresh(TonSettings()) is None and int(requests) == 0
        policy = CONFIG.pricing
        assert policy
        if not verified:
            with pytest.raises(ValueError):
                await cycle.refresh(CONFIG)
            assert observer.status == "ok"
            with pytest.raises(ValueError):
                cycle.book.current(policy)
            return
        results = await asyncio.gather(*(cycle.refresh(CONFIG) for _ in range(8)))
        assert int(requests) == 1 and all(r == results[0] for r in results)
        price = quote(cycle.book.current(policy), policy, now, nano=NANO, fee_nano=0)
        assert price.total == 743400
        now += timedelta(minutes=5)
        slower = policy.model_copy(update={"refresh_minutes": 10})
        with pytest.raises(ValueError):
            cycle.book.current(slower)
        status = 503
        with pytest.raises(ValueError):
            await cycle.refresh(CONFIG)
        with pytest.raises(ValueError):
            cycle.book.current(policy)
        assert observer.last_success is not None
        status = 200
        now += timedelta(minutes=5)
        with pytest.raises(ValueError):
            await cycle.refresh(CONFIG)
        assert int(requests) == 2
        now += timedelta(minutes=5)
        assert await cycle.refresh(CONFIG) and int(requests) == 3
        await cycle.refresh(TonSettings())
        with pytest.raises(ValueError):
            cycle.book.current(policy)

    asyncio.run(exercise())
