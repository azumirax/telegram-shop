"""پل پیش‌فاکتور و موتور سفارش، بدون پایگاه یا شبکه واقعی."""

import asyncio
import json
from dataclasses import replace
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, Mock, patch

import pytest
from test_fragment_inspection import EXPECTED, TOTAL, estimate
from test_fragment_source import (
    DEST,
    DEST2,
    NOW,
    PACKAGE,
    PAYER,
    REF,
    SOURCE,
    STARS,
    TOKEN,
    fixture,
    one,
)

from app.fragment_policy import Version
from app.fragment_review import ReviewOrders, ReviewResult, _payment, _preview
from app.fragment_sales import Offer
from app.fragment_source import Product
from app.fragment_source.connection import Unavailable
from app.fragment_source.inspection import inspect_invoice
from app.fragment_source.service import Service
from app.fragment_source.session import Identity
from app.ton_sales import Stock


def _orders() -> tuple[ReviewOrders, Mock]:
    service = Mock(spec=Service)
    service.resolve_self.return_value = TOKEN
    service.identity = Identity(EXPECTED.telegram_id, replace(PAYER, state_init="YQ=="))
    service.intents = MagicMock(actor=456)
    return ReviewOrders(service, service.intents, service.identity), service


async def _review(orders: ReviewOrders, product: Product = STARS) -> ReviewResult:
    return await orders.review(
        product,
        price=EXPECTED.payment_nanoton,
        allowed_destinations=(DEST, DEST2),
        fee_limit=50,
        total_limit=TOTAL + 50,
        estimator=lambda quote: AsyncMock(),
    )


def test_identity_mismatch_or_other_store_is_denied() -> None:
    orders, service = _orders()
    with pytest.raises(PermissionError):
        replace(orders, identity=replace(orders.identity, telegram_id=123))
    with pytest.raises(PermissionError):
        replace(orders, intents=MagicMock(actor=456))
    service.review_once.assert_not_awaited()


def test_one_stable_reference_per_product() -> None:
    targets = [STARS, *(Product("premium", STARS.target, m) for m in (3, 6, 12))]
    assert len({_payment(item) for item in targets}) == 4
    assert _payment(replace(STARS, target="another_user")) == _payment(STARS)
    for other in (PACKAGE, replace(STARS, amount=51)):
        with pytest.raises(Unavailable, match="^changed$"):
            _payment(other)


@pytest.mark.parametrize("prior", ["unidentified", "pending", "page_done"])
def test_restart_and_concurrent_claim_only_lookup(prior: str) -> None:
    orders, service = _orders()
    service.lookup.return_value = prior
    service.review_once.side_effect = Unavailable("claimed")
    with patch.object(ReviewOrders, "_exists", side_effect=[True, False]):
        for attempt in (0, 1):
            result = asyncio.run(_review(orders))
            assert result.status == prior and result.review is None
            service.lookup.assert_awaited_with(_payment(STARS), STARS)
            assert service.review_once.await_count == attempt
            assert service.resolve_self.await_count == attempt


def test_emergency_stops_new_requests_before_network() -> None:
    orders, service = _orders()
    db = service.intents.engine.begin.return_value.__aenter__.return_value
    db.scalar = AsyncMock(return_value=False)
    with (
        patch("app.fragment_review.current", return_value=Version(cause="manual")),
        pytest.raises(Unavailable, match="^changed$"),
    ):
        asyncio.run(_review(orders))
    service.review_once.assert_not_awaited()
    service.resolve_self.assert_not_awaited()


def test_unconfirmed_self_is_rejected_before_init() -> None:
    orders, service = _orders()
    service.resolve_self.side_effect = Unavailable("recipient")
    with (
        patch.object(ReviewOrders, "_exists", return_value=False),
        pytest.raises(Unavailable, match="^recipient$"),
    ):
        asyncio.run(_review(orders))
    service.review_once.assert_not_awaited()


def test_existing_price_engine_receives_sum_and_single_fee() -> None:
    orders, service = _orders()
    item = one(fixture())
    expected = replace(EXPECTED, payment=_payment(STARS))
    review = inspect_invoice(item, expected, estimate(item, expected), now=NOW)
    service.review_once.return_value = review
    stock = Stock(TOTAL * 10, 7500, 0)
    version = Mock(paused=False)
    with (
        patch.object(ReviewOrders, "_exists", return_value=False),
        patch("app.fragment_review.current", return_value=version),
        patch("app.fragment_review.inventory", return_value=stock),
        patch(
            "app.fragment_review._now", return_value=datetime.fromtimestamp(NOW, UTC)
        ),
        patch("app.fragment_review._risk", return_value=(900, False)) as risk,
    ):
        result = asyncio.run(_review(orders))
        assert risk.await_args is not None
        assert risk.await_args.args[-1] == Offer(TOTAL, 27, 50, 750)
        assert (
            service.review_once.await_args.args[0].telegram_id == EXPECTED.telegram_id
        )
        risk.side_effect = ValueError("Insufficient profit")
        assert asyncio.run(_preview(orders.intents, review)) is None
    summary = result.summary()
    assert summary["trial_toman"] == 900
    assert summary["message_amounts_nanoton"] == [1_000_000_001, 15_000_001]
    assert summary["estimated_total_nanoton"] == TOTAL + 27
    assert summary["maximum_total_nanoton"] == TOTAL + 50
    for secret in (
        TOKEN,
        STARS.target,
        REF,
        SOURCE,
        DEST,
        DEST2,
        str(review.payment),
        review.digest.hex(),
    ):
        assert secret not in json.dumps(summary)
