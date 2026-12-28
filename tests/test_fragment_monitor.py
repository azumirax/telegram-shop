"""پایش اتصال بدون حساب واقعی، مرورگر یا تراکنش."""

import asyncio
import time
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from test_fragment_session import Provider

from app.fragment_source.connection import Readiness, Unavailable
from app.fragment_source.monitor import Monitor


def test_idle_disconnect_and_private_reauthentication() -> None:
    async def run() -> None:
        p = Provider()
        notices = AsyncMock()
        await p.login()
        p.restart()
        monitor = Monitor(p.session, notices, interval=1)
        assert await monitor.tick() == Readiness.READY
        p.owner += 1
        assert await monitor.tick() == Readiness.AUTH_REQUIRED
        assert not p.store.saved and not p.wire.cookies
        calls = p.queries
        assert await monitor.tick() == Readiness.AUTH_REQUIRED
        assert p.queries == calls and p.posts == ["checkTonProofAuth", "logIn"]
        p.owner -= 1
        p.nonce = "demo-3"
        await p.login()
        assert (
            await monitor.tick() == Readiness.READY and notices.flush.await_count == 4
        )

    asyncio.run(run())


@pytest.mark.parametrize("recover", [False, True])
def test_only_one_read_after_network_loss(recover: bool) -> None:
    async def run() -> None:
        p = Provider()
        await p.login()
        p.restart()
        monitor = Monitor(p.session, AsyncMock(), interval=1)
        p.error = "offline"
        calls = p.queries
        assert await monitor.tick() == Readiness.DISRUPTED
        if recover:
            p.error = ""
        status = Readiness.READY if recover else Readiness.DISRUPTED
        assert await monitor.tick() == status
        assert await monitor.tick() == status
        assert p.queries == calls + (3 if recover else 2)
        assert p.posts == ["checkTonProofAuth", "logIn"]

    asyncio.run(run())


def test_provider_logout_while_idle() -> None:
    async def run() -> None:
        p = Provider()
        await p.login()

        def disconnected(req: httpx.Request) -> httpx.Response:
            assert req.method == "GET"
            return httpx.Response(
                200,
                content=b"demo-authenticated",
                headers={"set-cookie": "stel_ton_token=; Max-Age=0; Path=/; Secure"},
            )

        with patch.object(p.wire, "_http", httpx.MockTransport(disconnected)):
            monitor = Monitor(p.session, AsyncMock(), interval=1)
            assert await monitor.tick() == Readiness.AUTH_REQUIRED
        assert not p.store.saved and not p.wire.cookies

    asyncio.run(run())


def test_idle_expiry_and_shutdown() -> None:
    async def run() -> None:
        p = Provider()
        await p.login()
        notices = AsyncMock()
        monitor = Monitor(p.session, notices, interval=1)
        calls = p.queries
        p.connection.shorten(int(time.time()) + 10)
        with patch.object(p.connection, "_clock", return_value=time.time() + 20):
            assert await monitor.tick() == Readiness.EXPIRED
        assert not p.store.saved and not p.wire.cookies and p.queries == calls
        assert p.alerts == [Readiness.EXPIRED]
        stop = asyncio.Event()
        stop.set()
        await monitor.run(stop)
        with pytest.raises(Unavailable):
            p.connection.check()

    asyncio.run(run())


def test_revoke_during_late_response() -> None:
    async def run() -> None:
        p = Provider()
        await p.login()

        async def late(req: httpx.Request) -> httpx.Response:
            await p.session.revoke()
            return httpx.Response(
                200,
                content=b"demo-authenticated",
                headers={"set-cookie": "stel_token=test; Path=/; Secure"},
            )

        with patch.object(p.wire, "_http", httpx.MockTransport(late)):
            monitor = Monitor(p.session, AsyncMock(), interval=1)
            assert await monitor.tick() == Readiness.AUTH_REQUIRED
        assert not p.store.saved and not p.wire.cookies

    asyncio.run(run())


def test_wallet_mismatch_before_refresh() -> None:
    async def run() -> None:
        p = Provider()
        await p.login()
        p.owner += 1
        p.nonce = "different"
        approve = AsyncMock()
        with pytest.raises(Unavailable):
            await p.session.connect("refresh", wallet=approve)
        approve.assert_not_awaited()
        assert p.posts == ["checkTonProofAuth", "logIn"] and not p.store.saved

    asyncio.run(run())
