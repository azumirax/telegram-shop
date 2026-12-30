"""کنترل نرخ مرجع و نشان مصرف، بدون امضا یا تماس با منبع زنده."""

import asyncio
import tempfile
import unittest
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from fractions import Fraction
from math import ceil
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock, patch
from uuid import uuid4

import httpx
from websockets.protocol import State

from app import omniston
from app.access import AccessPolicy
from app.omniston import LiveQuote, Offer, Omniston
from app.swapwallet import SwapObserver
from deploy.fragment_signer import customer_device

from . import rates


class Contract(unittest.IsolatedAsyncioTestCase):
    async def test_customer_console_has_no_owner_route(self) -> None:
        from app.fragment_source.connection import Unavailable

        from .runtime import Runtime

        instance = Mock(spec=Runtime)
        instance.intents = Mock(customer_orders=True)
        for command in ("owner_session", "review", "lookup", "review2"):
            with self.assertRaises(Unavailable):
                await Runtime.execute(instance, AsyncMock(), command)

    async def test_observations_expire_and_cannot_be_reused_after_failure(self) -> None:
        now = datetime.now(UTC).replace(microsecond=0)
        endpoint = "valid"
        calls = []
        db = AsyncMock()
        shop = MagicMock(owner_id=1, production_allowed=True)
        shop.engine.begin.return_value.__aenter__.return_value = db
        shop.lock_policy = AsyncMock(return_value=AccessPolicy(1, None))

        def http(request):
            calls.append("cash")
            self.assertEqual(request.method, "GET")
            self.assertEqual(request.url.host, "swapwallet.app")
            if endpoint == "offline":
                raise httpx.ConnectError("test")
            return httpx.Response(
                200,
                headers={
                    "date": format_datetime(now, usegmt=True),
                    "cache-control": "no-store",
                },
                json={"status": "OK", "result": {"USDT/IRT": "95600.25"}},
            )

        @asynccontextmanager
        async def quote(client, *, output_nano):
            calls.append(output_nano)
            amount = output_nano if endpoint != "volume" else 1
            seen = now - timedelta(seconds=5 if endpoint == "stale" else 0)
            swap = Offer(
                uuid4().hex,
                2_450_001,
                amount,
                amount - amount // 1000,
                20_000_000,
                10_000_000,
                0,
                0,
                seen,
                now,
                ("sample",),
            )
            yield LiveQuote(SimpleNamespace(state=State.OPEN), swap, client.max_age_ms)

        source = rates.Rates(shop)
        source.cash = SwapObserver(
            transport=httpx.MockTransport(http), clock=lambda: now
        )
        clock = SimpleNamespace(
            time=lambda: now.timestamp(), monotonic=lambda: now.timestamp()
        )
        with (
            patch.object(Omniston, "quote", quote),
            patch.object(omniston, "_now", lambda: now),
            patch.object(rates, "time", clock),
        ):
            first, same = await asyncio.gather(source.get(5), source.get(5))
            self.assertEqual(first, same)
            self.assertEqual(calls, ["cash", 10**9])
            self.assertEqual(first.valid_until, int(now.timestamp()) + 300)
            value = Fraction("95600.25") * Fraction(2450001, 10**6)
            self.assertEqual(Fraction(first.rate_toman), value)
            for nano in (10**9, 6_110_000_123):
                offer, until = first.offer(nano, 30_000_000)
                self.assertEqual(offer.replacement, ceil(value * nano / 10**9))
                self.assertEqual(offer.replacement_cost(nano), value * nano / 10**9)
                self.assertEqual(until, first.valid_until)
            now += timedelta(seconds=59)
            self.assertEqual(
                (await source.get(1)).valid_until, int(now.timestamp()) + 1
            )
            self.assertEqual(calls, ["cash", 10**9])
            now += timedelta(seconds=1)
            newer = await source.get(1)
            self.assertGreater(newer.rate_at, first.rate_at)
            self.assertEqual(calls, ["cash", 10**9] * 2)
            self.assertEqual((await source.get(5)).valid_until, newer.valid_until)
            for endpoint in ("stale", "volume", "offline"):
                now += timedelta(seconds=60)
                with self.assertRaises(ValueError):
                    await source.get(1)
                attempts = len(calls)
                with self.assertRaises(ValueError):
                    await source.get(5)
                self.assertEqual(len(calls), attempts)
                self.assertEqual(db.execute.await_args.args[1]["ref"], "market_rate")
                self.assertEqual(db.execute.await_args.args[1]["actor"], 1)

    async def test_no_test_fallback_or_unlimited_refresh(self) -> None:
        source = rates.Rates(MagicMock(production_allowed=False))
        with self.assertRaises(PermissionError):
            await source.get(5)
        source = rates.Rates(MagicMock(production_allowed=True))
        for interval in (True, 0, 1441):
            with self.assertRaises(PermissionError):
                await source.get(interval)

    def test_replay_marker(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            payment = uuid4()
            customer_device._consume(Path(folder), payment)
            with self.assertRaises(FileExistsError):
                customer_device._consume(Path(folder), payment)
            self.assertEqual(len(list(Path(folder).iterdir())), 1)
