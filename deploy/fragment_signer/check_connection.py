"""آزمون جداگانه بازیابی نشست و اعلان در PostgreSQL موقت. بدون تماس با فرگمنت یا تلگرام."""

import asyncio
import secrets
import time
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, patch

import httpx
from pydantic import SecretStr
from sqlalchemy import text

from app.config import Settings
from app.fragment_connection_notice import ConnectionNotices
from app.fragment_intents import Intents
from app.fragment_source.client import Payer
from app.fragment_source.connection import Connection, Unavailable
from app.fragment_source.monitor import Monitor
from app.fragment_source.service import supervise
from app.fragment_source.session import Identity, ServerSession
from app.fragment_source.transport import Wire
from app.fragment_source.vault import COOKIE_KEYS, Vault, VaultError
from app.private_data import PrivateData
from app.shop import Shop
from app.ton_notices import deliver_next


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
        device={
            "platform": "test",
            "appName": "demo",
            "appVersion": "1",
            "maxProtocolVersion": 2,
            "features": [],
        },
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
        with TemporaryDirectory() as path:
            await exercise(
                Shop(engine, owner, None, "مالک", "همکار", trial_owner_id=owner),
                Path(path),
            )
    finally:
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
