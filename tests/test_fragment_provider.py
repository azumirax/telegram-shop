"""کارگزار داخلی مسیر واقعی ندارد و درخواست پیگیری اجازهٔ ارسال نمی‌دهد."""

import asyncio
import os
import secrets
import time
from dataclasses import asdict, replace
from hashlib import sha256
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch
from uuid import uuid4

import pytest
from pydantic import SecretStr
from sqlalchemy.ext.asyncio import AsyncEngine

from app import fragment_provider as provider
from app.fragment_fulfilment import Delivery, Market, delivery_recipient
from app.fragment_policy import LIVE_WALLET, Limits
from app.fragment_sales import Offer, Proposal, Recipient, offer_total
from app.fragment_source import Product
from app.fragment_source.connection import Unavailable
from app.fragment_source.inspection import InvoiceExpectation
from app.orders import Stage
from app.shop import Shop
from app.ton_sales import Stock


def test_sandbox_uses_the_common_service_without_remote_calls() -> None:
    async def scenario() -> None:
        shop = Shop(
            Mock(spec=AsyncEngine), 100, None, "مالک", "مدیر", production_allowed=True
        )
        key = SecretStr(secrets.token_hex(32))
        market = provider.build_market(shop, key, sandbox=True)
        assert isinstance(market, Market)
        assert market.worker().sales.sandbox and market.sandbox
        assert await provider.readiness(shop, key, sandbox=True, kind="stars") == ()
        with patch.object(provider, "request", side_effect=AssertionError):
            for product in [
                Product("stars", "ordinary", 5000),
                *(Product("premium", "ordinary", n) for n in (3, 6, 12)),
            ]:
                # موجودی و دفترکل در آزمون پایگاه واقعی جداگانه‌اند.
                with patch.object(
                    market.supplier,
                    "price",
                    AsyncMock(
                        side_effect=lambda item, nano: (Offer(nano, 10, 20, 30), 2**40)
                    ),
                ):
                    first, second = await asyncio.gather(
                        market.quote(product, myself=123),
                        market.quote(product, myself=None),
                    )
                assert first.product == second.product == product
                assert (
                    first.recipient.telegram_id == 123
                    and first.recipient != second.recipient
                )
                if product.kind == "stars":
                    assert first.price.nano > 10**9

    asyncio.run(scenario())


def test_real_market_requires_configured_peer_and_separates_follow() -> None:
    async def scenario() -> None:
        shop = Shop(Mock(spec=AsyncEngine), 100, None, "مالک", "مدیر")
        key = SecretStr(secrets.token_hex(32))
        market = provider.build_market(shop, key, sandbox=False)
        assert not market.worker().sales.sandbox
        assert await provider.readiness(shop, key, sandbox=False, kind="stars") == (
            "production",
        )
        with pytest.raises(Unavailable):
            await market.follow(market.worker(), uuid4())
        shop.production_allowed = True
        with patch.object(provider, "BROKER", "/no-such-dir/broker.sock"):
            assert await provider.readiness(shop, key, sandbox=False, kind="stars") == (
                "broker",
            )
        product = Product("stars", "unrelated", 250)
        quote = Proposal(
            product,
            Recipient("example", 123),
            Offer(2_100_000_000, 500_000, 750_000, 500000),
            2**40,
            int(time.time()) + 5,
        )
        with patch.object(
            provider.RemoteMarket, "_call", AsyncMock(return_value=asdict(quote))
        ) as call:
            with pytest.raises(Unavailable):
                await market.quote(product, myself=321)
            assert await market.quote(product, myself=None) == quote
            no_source = replace(quote, observed_until=None)
            assert no_source.current(time.time(), sandbox=True)
            assert not no_source.current(time.time(), sandbox=False)
            for invalid in [
                None,
                False,
                int(time.time()),
                int(time.time()) + 60,
                2**40 + 1,
            ]:
                call.return_value = asdict(quote) | {"observed_until": invalid}
                with pytest.raises(Unavailable):
                    await market.quote(product, myself=None)
            order = uuid4()
            call.return_value = {"stage": "unknown"}
            assert await market.follow(market.worker(), order) == Stage.UNKNOWN
            call.assert_awaited_with({"action": "follow", "key": str(order)})
            call.return_value = {"kind": "premium", "issues": []}
            assert await provider.readiness(shop, key, sandbox=False, kind="stars") == (
                "broker",
            )
            assert (
                await provider.readiness(shop, key, sandbox=False, kind="premium") == ()
            )
            call.return_value = {"kind": "stars", "issues": ["private_text"]}
            assert await provider.readiness(shop, key, sandbox=False, kind="stars") == (
                "broker",
            )

    asyncio.run(scenario())


def test_private_socket_rejects_wrong_uid_before_writing(tmp_path: Path) -> None:
    async def scenario() -> None:
        path = str(tmp_path / "broker.sock")
        messages: list[bytes] = []

        async def receive(
            reader: asyncio.StreamReader, writer: asyncio.StreamWriter
        ) -> None:
            payload = await reader.readline()
            if payload:
                messages.append(payload)
                writer.write(b'{"issues":[]}\n')
                await writer.drain()
            writer.close()
            await writer.wait_closed()

        server = await asyncio.start_unix_server(receive, path)
        async with server:
            with pytest.raises(Unavailable):
                await provider.request(
                    path, os.geteuid() + 1, {"action": "ready"}, seconds=1
                )
            assert await provider.request(
                path, os.geteuid(), {"action": "ready"}, seconds=1
            ) == {"issues": []}
            assert len(messages) == 1

    asyncio.run(scenario())


def test_numeric_recipient_must_survive_the_second_search() -> None:
    """توکن ثابت در جست‌وجوی دوم، نبود شاهد عددی خرید مشتری را جبران نمی‌کند."""

    async def scenario() -> None:
        key = SecretStr(secrets.token_hex(32))
        shop = Shop(Mock(spec=AsyncEngine), 100, None, "مالک", "مدیر")
        market = provider.build_market(shop, key, sandbox=True)
        assert isinstance(market, Market)
        product = Product("stars", "ordinary", 250)
        client = market.service._client
        found = {"recipient": "ref", "username": product.target}
        with (
            patch.object(
                client,
                "_recipient",
                AsyncMock(
                    side_effect=[("ref", found | {"recipient_id": 123}), ("ref", found)]
                ),
            ),
            patch.object(
                market.service.intents.__class__, "claim", AsyncMock()
            ) as claim,
        ):
            assert await client.resolve_customer(product) == ("ref", 123)
            with pytest.raises(Unavailable, match="recipient"):
                await client.prepare_once(
                    uuid4(),
                    product,
                    recipient="ref",
                    telegram_id=123,
                    expected_price=5000000000,
                )
            claim.assert_not_awaited()

    asyncio.run(scenario())


def test_token_delivery_must_bind_exact_target() -> None:
    product = Product("stars", "example_user", 250)
    expected = InvoiceExpectation(
        uuid4(),
        product,
        None,
        "opaque",
        "req",
        "sender",
        ("dest",),
        123,
        10,
        133,
        customer_token=True,
    )
    evidence = Delivery(
        expected.payment, expected.req_id, product, None, bytes([1]) * 32, True
    )
    assert not delivery_recipient(evidence, expected)
    assert not delivery_recipient(
        replace(evidence, recipient_hash=bytes([2]) * 32), expected
    )
    matched = replace(evidence, recipient_hash=sha256(b"opaque").digest())
    assert delivery_recipient(matched, expected)
    assert not delivery_recipient(matched, replace(expected, customer_token=False))
    assert not delivery_recipient(
        matched, replace(expected, customer_token=False, telegram_id=10)
    )
    for invalid in [0, False, -1, 2**63]:
        with pytest.raises(ValueError):
            Recipient("ref", invalid)


def test_replacement_covers_network_cost_and_preserves_locked_price() -> None:
    limits = Limits(
        enabled=True,
        min_units=50,
        max_units=500,
        markup_bps=0,
        markup_toman=1000,
        max_fee_toman=100,
        min_profit_toman=995,
        quote_seconds=90,
    )
    stock = Stock(10**10, 10**6, 0)
    offer = Offer(2 * 10**9, 500000, 500000, 400000)
    locked = offer_total(limits, stock, offer, wallet=LIVE_WALLET)
    assert locked == 401100
    assert (
        offer_total(
            limits,
            stock,
            replace(offer, replacement=399999),
            wallet=LIVE_WALLET,
            locked=locked,
        )
        == locked
    )
    with pytest.raises(ValueError, match="Fee"):
        offer_total(
            limits, stock, replace(offer, replacement=400001), wallet=LIVE_WALLET
        )
    with pytest.raises(ValueError, match="profit"):
        offer_total(limits, stock, offer, wallet=LIVE_WALLET, locked=locked - 6)
