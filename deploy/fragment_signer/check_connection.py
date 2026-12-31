"""آزمون جداگانه بازیابی نشست و اعلان در PostgreSQL موقت. بدون تماس با فرگمنت یا تلگرام."""

import asyncio
import os
import secrets
import time
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, patch
from urllib.parse import parse_qs
from uuid import uuid4

import httpx
from pydantic import SecretStr
from sqlalchemy import text

from app.config import Settings
from app.fragment_connection_notice import ConnectionNotices
from app.fragment_intents import Intents
from app.fragment_source import Invoice, Product
from app.fragment_source.client import Payer
from app.fragment_source.connection import Connection, Unavailable
from app.fragment_source.inspection import FeeEstimate
from app.fragment_source.monitor import Monitor
from app.fragment_source.service import Quote, supervise
from app.fragment_source.session import Identity, ServerSession
from app.fragment_source.transport import Wire
from app.fragment_source.vault import COOKIE_KEYS, Vault, VaultError
from app.private_data import PrivateData
from app.shop import Shop
from app.ton_notices import deliver_next


async def check_reviews(shop: Shop, folder: Path) -> None:
    owner = shop.trial_owner_id
    async with shop.engine.begin() as db:
        await db.execute(
            text("INSERT INTO shop.customers(user_id) VALUES (:u)"), {"u": owner}
        )
    credentials = folder / "credentials"
    credentials.mkdir(mode=0o700)
    path = credentials / "fragment-session.key"
    path.write_bytes(secrets.token_bytes(32))
    path.chmod(0o400)
    payer = Payer("0:" + "ac" * 32, "af" * 32, "YQ==")
    dest = "0:" + "fa" * 32
    key = SecretStr(secrets.token_hex(32))
    products = [Product("stars", "demo_self", 50)]
    products.extend(Product("premium", "demo_self", n) for n in (3, 6, 12))
    quotes = [
        Quote(uuid4(), item, owner, "demo", (dest,), 1000, 50, 1050)
        for item in products
    ]
    references: list[str] = []

    def fake(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, content=b"demo /api?hash=abcdef")
        data = parse_qs(request.content.decode())
        method = data["method"][0]
        if method.startswith("search"):
            return httpx.Response(
                200, json={"found": {"recipient": "demo", "telegram_id": owner}}
            )
        if method.startswith("init"):
            references.append(uuid4().hex)
            return httpx.Response(
                200, json={"amount": "0.000001", "req_id": references[-1]}
            )
        if method.startswith("get"):
            assert data["id"] == [references[-1]]
            transaction = {
                "from": payer.address,
                "network": "-239",
                "validUntil": int(time.time()) + 90,
                "messages": [{"address": dest, "amount": "1000", "payload": "YQ=="}],
            }
            return httpx.Response(
                200, json={"transaction": transaction, "req_id": references[-1]}
            )
        assert method.startswith("update")
        if "id" in data:
            ref = data["id"][0]
            assert ref in references
            return httpx.Response(
                200, json={"id": ref, "mode": "new", "need_update": True}
            )
        return httpx.Response(200, json={"ok": True})

    async def estimate(invoice: Invoice, digest: bytes) -> FeeEstimate:
        assert invoice.req_id == references[-1] and invoice.fee_nanoton == 0
        now = int(time.time())
        return FeeEstimate(digest, 25, now, now + 30)

    for restart in (False, True):
        with patch.dict(os.environ, CREDENTIALS_DIRECTORY=str(credentials)):
            store = await Vault.from_service(
                folder, telegram_id=owner, address=payer.address
            )
        if not restart:
            await store.save(
                {k: "synthetic" for k in COOKIE_KEYS}, int(time.time()) + 300
            )
        alerts = ConnectionNotices(shop)
        control = Connection(timeout=5, spacing=0.001, rate_floor=1, on_stop=alerts)
        session = ServerSession(
            Wire(control, store, backend=httpx.MockTransport(fake)),
            Identity(owner, payer),
            identify=lambda data: (
                (owner, payer.address) if data.startswith(b"demo ") else None
            ),
            device=DEVICE,
            lifetime=120,
            approval_timeout=10,
        )
        intents = Intents(shop, PrivateData(key), owner)
        async with supervise(
            Monitor(session, alerts, interval=600), intents
        ) as service:
            for quote in quotes:
                if not restart:
                    review = await service.review_once(quote, estimate)
                    assert review.estimated_total_nanoton == 1025
                    continue
                assert await service.lookup(quote.payment, quote.product) == "pending"
                try:
                    await service.review_once(quote, estimate)
                except Unavailable as exc:
                    assert exc.reason == "claimed"
                else:
                    raise AssertionError
    assert len(references) == len(quotes) == 4
    print("چهار پیش‌فاکتور ساختگی و بازیابی بدون ایجاد دوباره تایید شدند.")


DEVICE: dict[str, object] = {
    "platform": "test",
    "appName": "demo",
    "appVersion": "1",
    "maxProtocolVersion": 2,
    "features": [],
}


async def exercise(shop: Shop, folder: Path) -> None:
    key = secrets.token_bytes(32)
    store = Vault(folder, key, "synthetic-only")
    end = int(time.time()) + 600
    await store.save({k: "synthetic" for k in COOKIE_KEYS}, end)
    await store.pause(int(time.time()) - 1)
    restored = Vault(folder, key, "synthetic-only")
    alerts = ConnectionNotices(shop)
    control = Connection(timeout=5, spacing=0.01, rate_floor=1, on_stop=alerts)
    payer = Payer("0:" + "ab" * 32, "af" * 32, "YQ==")
    owner = shop.trial_owner_id
    count = 0

    def fake(request: httpx.Request) -> httpx.Response:
        nonlocal count
        assert request.method == "GET" and request.url == "https://fragment.com/"
        count += 1
        return (
            httpx.Response(200, content=b"demo") if count == 1 else httpx.Response(401)
        )

    wire = Wire(control, restored, backend=httpx.MockTransport(fake))
    service = ServerSession(
        wire,
        Identity(owner, payer),
        identify=lambda data: (owner, payer.address) if data == b"demo" else None,
        device=DEVICE,
        lifetime=120,
        approval_timeout=10,
    )
    intents = Intents(shop, PrivateData(SecretStr(secrets.token_hex(32))), owner)
    monitor = Monitor(service, alerts, interval=600)
    async with supervise(monitor, intents):
        control.check()
        try:
            async with store.writer():
                raise AssertionError
        except VaultError:
            pass
        await monitor.tick()
        try:
            control.check()
        except Unavailable as exc:
            assert exc.reason == "session"
        else:
            raise AssertionError
    async with store.writer():
        assert not wire.cookies
    assert count == 2 and await store.load() is None
    with patch("app.ton_notices.display", new_callable=AsyncMock) as display:
        await asyncio.gather(*(deliver_next(shop, AsyncMock(), "") for _ in range(2)))
        display.assert_awaited_once()
        assert display.await_args is not None
        _, target, view, _ = display.await_args.args
        assert target == owner and not view.keys and len(view.blocks) == 2
        assert "ورود دوباره" in view.plain and "synthetic" not in view.plain
    async with shop.engine.connect() as db:
        row = (
            await db.execute(
                text("""
            SELECT recipient,reference,state,attempts FROM shop.ton_notices
            WHERE kind='fragment_connection'
        """)
            )
        ).one()
        assert tuple(row) == (owner, "auth_required", "sent", 1)
    print("بازیابی نشست، ابطال، اعلان خصوصی ساختگی و تحویل یک‌باره تایید شد.")


async def main() -> None:
    settings = Settings()
    if settings.environment != "test":
        raise PermissionError
    owner = 7970010
    engine = settings.engine()
    try:
        shop = Shop(engine, owner, None, "مالک", "همکار", trial_owner_id=owner)
        with TemporaryDirectory() as path:
            await check_reviews(shop, Path(path))
        with TemporaryDirectory() as path:
            await exercise(shop, Path(path))
    finally:
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
