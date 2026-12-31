"""مسیر نهایی از احراز ساختگی تا بازبینی خصوصی بدون ارسال."""

import asyncio
from dataclasses import replace
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import httpx
import pytest
from test_fragment_session import Provider
from test_fragment_source import DEST, DEST2, NOW, REF, STARS, TOKEN, fixture

from app.fragment_source import Invoice, Product
from app.fragment_source.client import ReviewError
from app.fragment_source.connection import Readiness, Unavailable
from app.fragment_source.inspection import (
    FeeEstimate,
    MainnetEvidence,
    mainnet_estimate_digest,
)
from app.fragment_source.service import Quote, Service


def quote(item: Product) -> Quote:
    return Quote(
        uuid4(), item, 101, TOKEN, (DEST, DEST2), 1_000_000_001, 50, 1_015_000_052
    )


def test_missing_network_requires_exact_registered_estimator_and_evidence() -> None:
    class LocalEstimate:
        calls = 0

        async def __call__(self, invoice: Invoice, digest: bytes) -> FeeEstimate:
            self.calls += 1
            proof = MainnetEvidence("-239", invoice.sender_address, NOW, 0, digest)
            return FeeEstimate(
                mainnet_estimate_digest(proof, NOW, NOW + 15), 27, NOW, NOW + 15, proof
            )

    class OtherEstimate(LocalEstimate):
        pass

    async def run() -> None:
        raw = fixture()
        tx = raw["transaction"]
        assert isinstance(tx, dict)
        del tx["network"]
        p = Provider()
        await p.login()
        with patch("test_fragment_session.fixture", return_value=raw):
            for allowed, estimate in [
                (None, LocalEstimate()),
                (LocalEstimate, OtherEstimate()),
            ]:
                strict = Service(
                    p.session,
                    p.records,
                    clock=lambda: NOW,
                    unsigned_mainnet_estimator=allowed,
                )
                with pytest.raises(ReviewError) as exc:
                    await strict.review_once(quote(STARS), estimate)
                assert exc.value.code == "invoice_network" and not estimate.calls
            service = Service(
                p.session,
                p.records,
                clock=lambda: NOW,
                unsigned_mainnet_estimator=LocalEstimate,
            )
            estimate = LocalEstimate()
            checked = await service.review_once(quote(STARS), estimate)
            assert checked.network_from_wallet and estimate.calls == 1
            assert "network" not in tx

    asyncio.run(run())


@pytest.mark.parametrize(
    ("latest", "error"),
    [("1.000000002", "state_price"), ("1.000000001", None), ("1", "init_price")],
)
def test_live_price_guard_before_claim_and_after_init(
    latest: str, error: str | None
) -> None:
    class Pricing(Provider):
        periods: tuple[int, ...] = (3, 6, 12)

        def handle(self, request: httpx.Request) -> httpx.Response:
            response = super().handle(request)
            if request.method == "GET" and request.url.path == "/stars/buy":
                row = (
                    '<label class="tm-form-radio-item"><input name="stars" type="radio" value="50">'
                    f'<div class="icon-ton">{latest}</div></label>'
                )
                return httpx.Response(200, text=response.text + row)
            return response

    async def run() -> None:
        p = Pricing()
        await p.login()
        service = Service(p.session, p.records, clock=lambda: NOW, recheck_price=True)
        item = quote(STARS)
        if error == "init_price":
            item = replace(item, price=1_000_000_000)

        async def fees(invoice: Invoice, digest: bytes) -> FeeEstimate:
            return FeeEstimate(digest, 27, NOW, NOW + 15)

        async with asyncio.timeout(3):
            if error is None:
                review = await service.review_once(item, fees)
                assert review.payment_nanoton == item.price
            else:
                with pytest.raises(ReviewError) as exc:
                    await service.review_once(item, fees)
                assert exc.value.reason == "price_changed" and exc.value.code == error
                assert not any(method.startswith("get") for method in p.posts)
                assert p.connection.state == Readiness.READY and not p.alerts
                assert await p.client.resolve(STARS) == TOKEN
                if error == "init_price":
                    with pytest.raises(Unavailable, match="claimed"):
                        await service.review_once(item, fees)
        assert (item.payment in p.records.claimed) == (error != "state_price")
        assert (item.payment in p.records.ids) == (error != "state_price")
        assert p.posts.count("initBuyStarsRequest") == int(error != "state_price")

    asyncio.run(run())


@pytest.mark.parametrize("price", [True, -1, 0, "1000000001", 2**63])
def test_invalid_price_still_stops_shared_connection(price: object) -> None:
    async def run() -> None:
        p = Provider()
        await p.login()
        item = quote(STARS)
        with pytest.raises(ReviewError) as exc:
            await p.client.prepare_once(
                item.payment,
                STARS,
                recipient=TOKEN,
                expected_price=item.price,
                recheck_price=AsyncMock(return_value=price),
            )
        assert exc.value.reason == "changed"
        assert p.connection.state == Readiness.UNKNOWN and not p.records.claimed
        assert p.alerts == [Readiness.UNKNOWN]

    asyncio.run(run())


@pytest.mark.parametrize("revoked", [False, True])
def test_queued_search_during_delayed_price_change(revoked: bool) -> None:
    async def run() -> None:
        p = Provider()
        await p.login()
        item = quote(STARS)
        waiting, reply = asyncio.Event(), asyncio.Event()

        async def late(product: Product) -> int:
            assert product == STARS
            waiting.set()
            await reply.wait()
            return item.price + 1

        async with asyncio.timeout(3):
            check = asyncio.create_task(
                p.client.prepare_once(
                    item.payment,
                    STARS,
                    recipient=TOKEN,
                    expected_price=item.price,
                    recheck_price=late,
                )
            )
            await waiting.wait()
            other = asyncio.create_task(p.client.resolve(STARS))
            await asyncio.sleep(0)
            assert not other.done()
            if revoked:
                p.connection.revoke()
            reply.set()
            first, second = await asyncio.gather(check, other, return_exceptions=True)
        assert not p.records.claimed and isinstance(first, Unavailable)
        if revoked:
            assert first.reason == "session"
            assert isinstance(second, Unavailable) and second.reason == "session"
            assert p.connection.state == Readiness.AUTH_REQUIRED
        else:
            assert first.reason == "price_changed" and second == TOKEN
            assert p.connection.state == Readiness.READY

    asyncio.run(run())


@pytest.mark.parametrize(
    "item", [STARS, *(Product("premium", "demo_friend", n) for n in (3, 6, 12))]
)
def test_one_inspection_from_stored_request(item: Product) -> None:
    async def run() -> None:
        p = Provider()
        await p.login()
        service = Service(p.session, p.records, clock=lambda: NOW)
        intent = quote(item)

        async def emulate(invoice: Invoice, digest: bytes) -> FeeEstimate:
            assert invoice.req_id == await p.records.prior(intent.payment, item)
            assert invoice.fee_nanoton == 0
            return FeeEstimate(digest, 27, NOW, NOW + 15)

        review = await service.review_once(intent, emulate)
        assert review.maximum_total_nanoton == intent.total_limit
        assert review.review_expires == NOW + 15 and len(review.messages) == 2
        with pytest.raises(Unavailable, match="claimed"):
            await service.review_once(intent, emulate)
        assert len([m for m in p.posts if m.startswith("init")]) == 1

    asyncio.run(run())


def test_wrong_user_with_same_token_stops_before_initialization() -> None:
    async def run() -> None:
        p = Provider()
        await p.login()
        p.error = "wrong-recipient"
        service = Service(p.session, p.records, clock=lambda: NOW)
        with pytest.raises(Unavailable, match="^changed$"):
            await service.review_once(quote(STARS), AsyncMock())
        assert not any(name.startswith("init") for name in p.posts)

    asyncio.run(run())


@pytest.mark.parametrize(
    ("exception", "code"),
    [
        (TimeoutError("private"), "estimate_timeout"),
        (Unavailable("expired"), "estimate_clock"),
        (ReviewError("estimate", "rpc", "unknown"), "estimate_rpc"),
        (
            ReviewError("estimate_message", "exotic", "unknown"),
            "estimate_message_exotic",
        ),
        (
            ReviewError("estimate_message", "alignment", "unknown"),
            "estimate_message_alignment",
        ),
        (
            ReviewError("estimate_message", "branch", "unknown"),
            "estimate_message_branch",
        ),
        (ReviewError("estimate_message", "depth", "unknown"), "estimate_message_depth"),
        (ReviewError("estimate_message", "split", "unknown"), "estimate_message_split"),
        (
            ReviewError("estimate_message", "container", "unknown"),
            "estimate_message_container",
        ),
        (
            ReviewError("estimate_message", "separator", "unknown"),
            "estimate_message_separator",
        ),
        (
            ReviewError("estimate_message", "reference", "unknown"),
            "estimate_message_reference",
        ),
        (ReviewError("estimate_message", "echo", "unknown"), None),
        (ReviewError("init", "reference"), None),
        (ValueError("private"), None),
    ],
)
def test_estimate_exposes_only_fixed_failure_codes(
    exception: Exception, code: str | None
) -> None:
    async def run() -> None:
        p = Provider()
        await p.login()
        service = Service(p.session, p.records, clock=lambda: NOW)
        item = quote(STARS)
        with pytest.raises(Unavailable) as error:
            await service.review_once(item, AsyncMock(side_effect=exception))
        assert str(error.value) == "unknown"
        assert getattr(error.value, "code", None) == code
        assert await p.records.prior(item.payment, STARS) == REF
        assert p.posts.count("initBuyStarsRequest") == 1

    asyncio.run(run())


def test_estimator_unavailable_or_invoice_changed() -> None:
    async def run() -> None:
        p = Provider()
        await p.login()
        service = Service(p.session, p.records, clock=lambda: NOW)
        fee = AsyncMock(side_effect=OSError("sensitive"))
        changed = replace(quote(STARS), price=5)
        with pytest.raises(ReviewError, match="^price_changed$") as exc:
            await service.review_once(changed, fee)
        assert exc.value.code == "init_price"
        assert p.connection.state == Readiness.READY
        assert await p.records.prior(changed.payment, STARS) == REF
        fee.assert_not_awaited()
        assert not any(name.startswith("get") for name in p.posts)
        p.restart()
        await p.session.connect("restore")
        service = Service(p.session, p.records, clock=lambda: NOW)
        intent = quote(STARS)
        with pytest.raises(Unavailable, match="^unknown$"):
            await service.review_once(intent, fee)
        assert await p.records.prior(intent.payment, STARS) == REF
        with pytest.raises(Unavailable, match="claimed"):
            await service.review_once(intent, fee)
        fee.assert_awaited_once()

    asyncio.run(run())


def test_customer_probe_uses_each_product_without_search_or_purchase() -> None:
    class Pricing(Provider):
        periods: tuple[int, ...] = (3, 6, 12)

        def handle(self, request: httpx.Request) -> httpx.Response:
            response = super().handle(request)
            if request.method == "GET" and request.url.path == "/premium/gift":
                rows = "".join(
                    f'<label class="tm-form-radio-item"><input name="months" type="radio" value="{term}">'
                    f'<div class="icon-ton">{term}.1</div></label>'
                    for term in self.periods
                )
                return httpx.Response(200, text=response.text + rows)
            if request.method == "POST" and self.posts[-1] == "updateStarsPrices":
                return httpx.Response(
                    200,
                    json={
                        "ok": True,
                        "quantity": 250,
                        "cur_price": '<span class="icon-ton">5.125</span>',
                    },
                )
            return response

    async def run() -> None:
        p = Pricing()
        await p.login()
        service = Service(p.session, p.records)
        with pytest.raises(Unavailable, match="changed"):
            await service.probe_price("premium", 3)
        with patch.object(p.records, "customer_orders", True, create=True):
            for months in (3, 6, 12):
                assert (
                    await service.probe_price("premium", months)
                    == months * 10**9 + 10**8
                )
            p.periods = (3, 6)
            with pytest.raises(Unavailable, match="price_changed"):
                async with p.connection.operation():
                    await service.customer_price_locked(
                        Product("premium", "ordinary", 12)
                    )
            assert p.connection.state == Readiness.READY
            assert await service.probe_price("premium", 3) == 3_100_000_000
            with pytest.raises(Unavailable, match="price_changed"):
                await service.probe_price("stars", 500)
            assert await service.probe_price("stars", 250) == 5_125_000_000
            assert p.connection.state == Readiness.READY
            assert not any(
                name.startswith(("search", "init", "get")) for name in p.posts
            )
            assert not p.records.claimed

    asyncio.run(run())
