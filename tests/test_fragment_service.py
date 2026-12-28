"""مسیر نهایی از احراز ساختگی تا بازبینی خصوصی بدون ارسال."""

import asyncio
from dataclasses import replace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from test_fragment_session import Provider
from test_fragment_source import DEST, DEST2, NOW, REF, STARS, TOKEN

from app.fragment_source import Invoice, Product
from app.fragment_source.connection import Unavailable
from app.fragment_source.inspection import FeeEstimate
from app.fragment_source.service import Quote, Service


def quote(item: Product) -> Quote:
    return Quote(
        uuid4(), item, 101, TOKEN, (DEST, DEST2), 1_000_000_001, 50, 1_015_000_052
    )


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


def test_estimator_unavailable_or_invoice_changed() -> None:
    async def run() -> None:
        p = Provider()
        await p.login()
        service = Service(p.session, p.records, clock=lambda: NOW)
        fee = AsyncMock(side_effect=OSError("sensitive"))
        with pytest.raises(Unavailable, match="^changed$"):
            await service.review_once(replace(quote(STARS), price=5), fee)
        fee.assert_not_awaited()
        intent = quote(STARS)
        with pytest.raises(Unavailable, match="^unknown$"):
            await service.review_once(intent, fee)
        assert await p.records.prior(intent.payment, STARS) == REF
        with pytest.raises(Unavailable, match="claimed"):
            await service.review_once(intent, fee)
        fee.assert_awaited_once()

    asyncio.run(run())
