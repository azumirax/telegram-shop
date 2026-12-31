"""کنترل نرخ مرجع و نشان مصرف، بدون امضا یا تماس با منبع زنده."""

import asyncio
import io
import json
import os
import tempfile
import unittest
from contextlib import asynccontextmanager, redirect_stdout
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from fractions import Fraction
from math import ceil
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock, patch
from uuid import uuid4

import httpx
from pydantic import SecretStr
from websockets.protocol import State

from app import omniston
from app.access import AccessPolicy
from app.fragment_policy import KINDS, OFF, Policy, Version
from app.fragment_source.connection import Readiness, Unavailable
from app.omniston import LiveQuote, Offer, Omniston
from app.private_data import PrivateData
from app.shop import Shop
from app.swapwallet import SwapObserver
from app.ton_sales import Stock
from deploy.fragment_review import check as samples
from deploy.fragment_signer import Stop, customer_device

from . import authority, broker, console, market_rpc, rates, runtime


class Contract(unittest.IsolatedAsyncioTestCase):
    async def test_customer_tty_login_prompts_and_private_qr(self) -> None:
        reader = asyncio.StreamReader()
        writer = AsyncMock()
        writer.write = Mock()
        writer.close = Mock()
        for entry in [
            ("ask", "Numeric Telegram ID of the dedicated Fragment account"),
            ("ask", "Choose a wallet app from " + ", ".join(runtime.bridge.BRIDGES)),
            ("qr", "tc://?v=2&id=sample&r=sample"),
            ("clear", "Wallet replied. Checking proof."),
            ("qr", "https://t.me/oauth?startapp=sample"),
            ("clear", "Telegram login verified."),
            ("ok", "Session ready."),
        ]:
            reader.feed_data(json.dumps(entry).encode() + b"\n")
        reader.feed_eof()
        with (
            patch.dict(os.environ, SHOP_MARKET_DB_PASSWORD="sample"),
            patch.object(os, "isatty", return_value=True),
            patch.object(os, "tcgetpgrp", return_value=os.getpgrp()),
            patch.object(
                asyncio, "open_unix_connection", return_value=(reader, writer)
            ),
            patch.object(console.getpass, "getpass", side_effect=["123", "tonkeeper"]),
            patch.object(console.shutil, "get_terminal_size", return_value=(120, 65)),
            redirect_stdout(io.StringIO()) as output,
        ):
            self.assertEqual(await console.client("login"), 0)
        self.assertEqual(
            [c.args[0] for c in writer.write.call_args_list],
            [b"login\n", b"123\n", b"tonkeeper\n", b"displayed\n", b"displayed\n"],
        )
        self.assertNotIn("sample", output.getvalue())
        self.assertIn("Session ready.", output.getvalue())

    async def test_boot_does_not_authorize_payment(self) -> None:
        env = {
            "SHOP_ENVIRONMENT": "staging",
            "SHOP_PRODUCTION_ALLOWED": "false",
            "SHOP_MARKET_DB_PASSWORD": "x" * 32,
            "SHOP_DATA_KEY": "ab" * 32,
            "SHOP_OWNER_ID": "123",
        }
        with (
            patch.dict(os.environ, env, clear=True),
            patch.object(os, "geteuid", return_value=market_rpc.AUTH_UID),
            patch.object(os, "umask"),
            patch.object(market_rpc.logging, "disable"),
            patch.object(market_rpc, "create_async_engine"),
            patch.object(authority, "require_running"),
            patch.object(authority, "request") as device,
        ):
            shop, data = market_rpc.production("market_authority")
            self.assertFalse(shop.production_allowed)
            service = authority.Authority(shop, data)
            for action in ("authorize", "check"):
                with self.assertRaises(Stop):
                    await service.handle({"action": action})
            device.assert_not_awaited()
            await service.handle({"action": "wallet"})
            device.assert_awaited_once_with(
                market_rpc.DEVICE, 0, {"action": "wallet"}, seconds=10
            )
            os.environ["SHOP_PRODUCTION_ALLOWED"] = "true"
            with self.assertRaises(PermissionError):
                market_rpc.production("market_authority")
            os.environ["SHOP_ENVIRONMENT"] = "production"
            self.assertTrue(
                market_rpc.production("market_authority")[0].production_allowed
            )

        with (
            patch.object(
                market_rpc,
                "require_running",
                side_effect=[OSError(), PermissionError()],
            ) as check,
            patch.object(market_rpc.asyncio, "sleep"),
            self.assertRaises(PermissionError),
        ):
            await market_rpc.wait_database(shop)
        self.assertEqual(check.await_count, 2)

    def test_exact_systemd_state_directories(self) -> None:
        a, b = str(customer_device.key_vault._STATE), str(customer_device._MARKS)
        for value in (f"{a}:{b}", f"{b}:{a}"):
            self.assertTrue(customer_device._state_directories(value))
        for value in (a, b, f"{a}:{a}", f"{a}:{b}:/tmp", f"{a}:{b}/.."):
            self.assertFalse(customer_device._state_directories(value))

    async def test_device_check_is_not_signing_permission(self) -> None:
        with (
            patch.object(customer_device.key_vault, "_run"),
            patch.object(customer_device.key_vault, "_systemd_state"),
            patch.object(
                customer_device.key_vault,
                "_credentials",
                return_value=(None, None, bytes(range(32))),
            ),
            patch.object(customer_device, "verify") as verify,
            patch.dict(os.environ, STARINO_DEVICE_SIGNING="off"),
        ):
            self.assertFalse(customer_device.execute({"action": "wallet"})["signing"])
            for action in ("sign", "check"):
                with self.assertRaises(Stop):
                    customer_device.execute({"action": action})
            verify.assert_not_called()
            os.environ["STARINO_DEVICE_SIGNING"] = "on"
            self.assertIn("sender", customer_device.execute({"action": "check"}))
            verify.assert_not_called()

    async def test_independent_customer_inspection(self) -> None:
        case = samples.EstimateTest()
        case.setUp()
        shop = Shop(MagicMock(), 123, None, "owner", "manager")
        with patch.dict(os.environ, CHECK_INTERVAL="300"):
            app = runtime.Runtime(
                shop, Mock(), customer=PrivateData(SecretStr("ab" * 32))
            )
        service = broker.Broker(app)
        now = case.now
        rate = rates.Rate("200000", now, now + 300, 2000000, 10**9, now, "100000", now)
        price = AsyncMock(
            side_effect=[10**9, 2 * 10**9, Unavailable("price_changed"), 4 * 10**9]
        )
        resolve = AsyncMock(
            side_effect=[
                ("private", None),
                Unavailable("recipient"),
                ("private", None),
                ("private", None),
            ]
        )
        with (
            patch.dict(os.environ, MARKET_FEE_CAP_NANO=""),
            patch.object(
                broker, "control", return_value=SimpleNamespace(quarantine=False)
            ),
            patch.object(
                broker, "current", return_value=Version(sandbox=False)
            ) as policy,
            patch.object(broker, "inventory", return_value=Stock(0, 0, 0)) as stock,
            patch.object(
                broker,
                "used",
                return_value={"minute_nano": 0, "hour_nano": 0, "day_nano": 0},
            ) as usage,
            patch.object(broker, "purchase_wallet", return_value=(case.address, False)),
            patch.object(
                broker, "_post", return_value=case.info | {"balance": 50 * 10**9}
            ),
            patch.object(service.rates, "get", return_value=rate) as get,
            patch.object(broker.Service, "probe_price", price),
            patch.object(broker.Service, "resolve_customer", resolve),
            patch.object(broker, "require_running"),
        ):
            for action in ("quote", "verify", "process", "inspect", "follow"):
                with self.assertRaises(Stop):
                    await service.handle({"action": action})
            result = await service.inspect(None)
            self.assertFalse(result["session"])
            self.assertFalse(result["signing"])
            self.assertTrue(result["signer"] and result["wallet"] and result["rate"])
            self.assertIn("inventory", result["stars"]["issues"])
            self.assertIn("fee_cap", result["premium_12"]["issues"])
            get.assert_awaited_once_with(5, inspect=True)
            price.assert_not_awaited()
            os.environ["MARKET_FEE_CAP_NANO"] = "1000000"
            stock.return_value = Stock(50 * 10**9, 10**7, 10**9)
            product = OFF.model_copy(
                update={
                    "enabled": True,
                    "min_units": 3,
                    "max_units": 12,
                    "max_fee_toman": 5000,
                }
            )
            rules = Policy(
                order_nano=10**10,
                auto_nano=10**10,
                minute_nano=10**10,
                hour_nano=10**10,
                day_nano=10**10,
                failures=2,
                window_seconds=60,
                warn_bps=10,
                products={k: OFF for k in KINDS}
                | {
                    "premium": product,
                    "stars": product.model_copy(
                        update={"min_units": 50, "max_units": 500}
                    ),
                },
            )
            policy.return_value = Version(value=rules, paused=False, sandbox=False)
            app.monitor = SimpleNamespace(
                session=SimpleNamespace(
                    payer=case.payer, connection=SimpleNamespace(state=Readiness.READY)
                )
            )
            result = await service.inspect("private")
            self.assertNotIn("private", json.dumps(result))
            self.assertNotIn(case.address, json.dumps(result))
            self.assertEqual([a.args[1] for a in price.await_args_list], [50, 3, 6, 12])
            self.assertEqual(
                [a.args[0].amount for a in resolve.await_args_list], [50, 3, 6, 12]
            )
            self.assertEqual(result["stars"]["sale_toman"], 211201)
            self.assertEqual(result["premium_3"]["issues"], ["recipient"])
            self.assertEqual(result["premium_6"]["issues"], ["price"])
            self.assertGreater(result["premium_12"]["sale_toman"], 0)
            usage.assert_awaited_once_with(
                shop.engine.begin.return_value.__aenter__.return_value,
                wallet=broker.LIVE_WALLET,
            )

            async def inspect():
                service.provider.next_rpc = 0
                return await service.inspect(None)

            # قیمت پیش‌نمایش در توقف، با تمام کنترل‌های مالی و بدون مجوز فروش.
            price.side_effect = None
            price.return_value = 10**9
            policy.return_value = Version(value=rules, paused=True, sandbox=False)
            result = await inspect()
            self.assertFalse(result["policy"])
            self.assertEqual(result["policy_issue"], "paused")
            self.assertFalse(result["signing"])
            self.assertEqual(result["fee_cap_nano"], 10**6)
            for option, expected in zip(
                ("stars", "premium_3", "premium_6", "premium_12"),
                (211201, 231201, 241201, 251201),
                strict=True,
            ):
                self.assertEqual(result[option]["sale_toman"], expected)
                self.assertEqual(result[option]["issues"], ["paused"])
            self.assertEqual(resolve.await_count, 4)
            for period in ("minute_nano", "hour_nano", "day_nano"):
                usage.return_value[period] = rules.day_nano - 10**9
                result = await inspect()
                self.assertEqual(result["remaining_nano"], 10**9)
                self.assertIsNone(result["stars"]["sale_toman"])
                self.assertIn("limit", result["stars"]["issues"])
                usage.return_value[period] = 0
            get.return_value = replace(rate, valid_until=now)
            result = await inspect()
            self.assertFalse(result["rate"])
            self.assertIsNone(result["rate_toman"])
            self.assertIsNone(result["stars"]["sale_toman"])
            get.return_value = rate
            os.environ["MARKET_FEE_CAP_NANO"] = "25000001"
            result = await inspect()
            self.assertIsNone(result["stars"]["sale_toman"])
            self.assertIn("fee_toman", result["stars"]["issues"])
            stock.return_value = Stock(50 * 10**9, 0, 10**9)
            result = await inspect()
            self.assertIsNone(result["stars"]["sale_toman"])
            self.assertIn("inventory", result["stars"]["issues"])
            with self.assertRaises(Stop):
                await service.handle({"action": "quote"})

    async def test_customer_console_has_no_owner_route(self) -> None:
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
            shop.production_allowed = False
            observed = await source.get(5, inspect=True)
            db.execute.assert_not_awaited()
            self.assertEqual(calls, ["cash", 10**9])
            shop.production_allowed = True
            first, same = await asyncio.gather(source.get(5), source.get(5))
            self.assertEqual(first, observed)
            self.assertEqual(first, same)
            self.assertEqual(calls, ["cash", 10**9, 10**9])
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
            self.assertEqual(calls, ["cash", 10**9, 10**9])
            now += timedelta(seconds=1)
            newer = await source.get(1)
            self.assertGreater(newer.rate_at, first.rate_at)
            self.assertEqual(calls, ["cash", 10**9, 10**9, "cash", 10**9])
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
