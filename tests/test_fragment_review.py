"""پل پیش‌فاکتور و موتور سفارش، بدون پایگاه یا شبکه واقعی."""

import asyncio
import json
from dataclasses import replace
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, Mock, patch
from uuid import uuid5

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

from app.fragment_policy import PURCHASE_WALLET, Version
from app.fragment_review import (
    ReviewOrders,
    ReviewResult,
    _payment,
    _preview,
    review_products,
)
from app.fragment_sales import Offer
from app.fragment_source import Product
from app.fragment_source.connection import Unavailable
from app.fragment_source.inspection import inspect_invoice
from app.fragment_source.service import Service
from app.fragment_source.session import Identity
from app.shop import ConflictError
from app.ton_sales import Stock


def _orders() -> tuple[ReviewOrders, Mock]:
    service = Mock(spec=Service)
    service.resolve_self.return_value = TOKEN
    assert EXPECTED.telegram_id is not None
    service.identity = Identity(EXPECTED.telegram_id, replace(PAYER, state_init="YQ=="))
    service.intents = MagicMock(actor=456)
    service.intents.prior = AsyncMock(return_value=REF)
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
    keys = set()
    for item in targets:
        assert _payment(item) == uuid5(
            PURCHASE_WALLET, f"review:v1:{item.kind}:{item.amount}"
        )
        for second in (False, True):
            key = _payment(item, second_round=second)
            keys.add(key)
            assert (
                _payment(replace(item, target="another_user"), second_round=second)
                == key
            )
            for other in (PACKAGE, replace(STARS, amount=51)):
                with pytest.raises(Unavailable, match="^changed$"):
                    _payment(other, second_round=second)
    assert len(keys) == 8


@pytest.mark.parametrize("conflict", [False, True])
def test_second_round_needs_matching_original_reference(conflict: bool) -> None:
    original, service = _orders()
    orders = replace(original, second_round=True)
    service.intents.prior.return_value = None
    if conflict:
        service.intents.prior.side_effect = ConflictError
    expected = "changed" if conflict else "unknown"
    with patch.object(ReviewOrders, "_exists") as exists:
        for action in (orders.lookup(STARS), _review(orders)):
            with pytest.raises(Unavailable, match=f"^{expected}$"):
                asyncio.run(action)
            service.intents.prior.assert_awaited_with(_payment(STARS), STARS)
        exists.assert_not_awaited()
    service.lookup.assert_not_awaited()
    service.resolve_self.assert_not_awaited()
    service.review_once.assert_not_awaited()


def test_second_round_never_replaces_missing_identity() -> None:
    original, service = _orders()
    orders = replace(original, second_round=True)
    db = service.intents.engine.begin.return_value.__aenter__.return_value
    db.scalar = AsyncMock(return_value=False)
    row = Mock()
    row.one_or_none.return_value = None
    db.execute = AsyncMock(return_value=row)
    with (
        patch("app.fragment_review.current", return_value=Version()),
        pytest.raises(Unavailable, match="^changed$"),
    ):
        asyncio.run(orders.lookup(STARS))
    db.execute.assert_awaited_once()
    service.intents.data.encrypt.assert_not_called()
    service.lookup.assert_not_awaited()


@pytest.mark.parametrize("second", [False, True])
def test_saved_products_are_bound_to_the_selected_round(second: bool) -> None:
    first, service = _orders()
    orders = replace(first, second_round=second)
    products = review_products(STARS.target)
    service.intents.requested = AsyncMock(return_value=products)
    db = service.intents.engine.begin.return_value.__aenter__.return_value
    with (
        patch("app.fragment_review.current", return_value=Version()),
        patch.object(ReviewOrders, "_bind") as bind,
    ):
        assert asyncio.run(orders.saved_products()) == products
        bind.assert_awaited_once_with(db, first=False)
    service.intents.requested.assert_awaited_once_with(
        db, tuple(_payment(item, second_round=second) for item in products)
    )
    assert service.intents.prior.await_count == (4 if second else 0)
    service.lookup.assert_not_awaited()
    service.review_once.assert_not_awaited()


@pytest.mark.parametrize(
    "failure", ["missing", "order", "target", "ciphertext", "unidentified"]
)
def test_saved_target_mismatch_stops_before_provider(failure: str) -> None:
    first, service = _orders()
    orders = replace(first, second_round=True)
    products = review_products(STARS.target)
    read = AsyncMock(return_value=products)
    service.intents.requested = read
    if failure == "missing":
        read.side_effect = ConflictError
    elif failure == "order":
        read.return_value = products[::-1]
    elif failure == "target":
        read.return_value = (*products[:-1], replace(products[-1], target="wrong_user"))
    elif failure == "ciphertext":
        read.side_effect = ValueError("private")
    else:
        service.intents.prior.side_effect = [REF, REF, REF, None]
    with (
        patch("app.fragment_review.current", return_value=Version()),
        patch.object(ReviewOrders, "_bind"),
        pytest.raises(
            Unavailable, match="^unknown$" if failure == "unidentified" else "^changed$"
        ),
    ):
        asyncio.run(orders.saved_products())
    service.lookup.assert_not_awaited()
    service.resolve_self.assert_not_awaited()
    service.review_once.assert_not_awaited()


def test_second_round_only_follows_its_own_intent() -> None:
    first, service = _orders()
    second = replace(first, second_round=True)
    service.lookup.return_value = "pending"
    key = _payment(STARS, second_round=True)
    with patch.object(
        ReviewOrders, "_exists", side_effect=[False, True, True, True]
    ) as exists:
        assert asyncio.run(second.lookup(STARS)) == "new"
        exists.assert_awaited_with(key, create=False)
        service.lookup.assert_not_awaited()
        assert asyncio.run(second.lookup(STARS)) == "pending"
        service.lookup.assert_awaited_with(key, STARS)
        assert asyncio.run(_review(second)).status == "pending"
        service.lookup.assert_awaited_with(key, STARS)
        assert asyncio.run(first.lookup(STARS)) == "pending"
        service.lookup.assert_awaited_with(_payment(STARS), STARS)
        assert service.intents.prior.await_count == 3
    service.review_once.assert_not_awaited()


def test_premium_once_bound_to_both_rounds_and_single_product() -> None:
    first, service = _orders()
    once = replace(first, premium_once=True)
    products = review_products(STARS.target)
    premium = products[1]
    with pytest.raises(PermissionError):
        replace(once, second_round=True)
    service.intents.requested = AsyncMock(return_value=products * 2)
    service.lookup.return_value = "pending"
    db = service.intents.engine.begin.return_value.__aenter__.return_value
    keys = tuple(
        _payment(item, second_round=second)
        for second in (False, True)
        for item in products
    )
    with (
        patch("app.fragment_review.current", return_value=Version()),
        patch.object(ReviewOrders, "_bind") as bind,
        patch.object(ReviewOrders, "_exists", side_effect=[False, True]) as exists,
    ):
        assert asyncio.run(once.saved_products()) == (premium,)
        service.intents.requested.assert_awaited_once_with(db, keys)
        assert [c.args for c in service.intents.prior.await_args_list] == list(
            zip(keys, products * 2, strict=True)
        )
        bind.assert_awaited_once_with(db, first=False)
        for wrong in (
            *products[::2],
            products[3],
            replace(premium, target="other_demo"),
        ):
            with pytest.raises(Unavailable, match="^changed$"):
                asyncio.run(_review(once, wrong))
        exists.assert_not_awaited()
        assert asyncio.run(once.lookup(premium)) == "new"
        key = uuid5(PURCHASE_WALLET, "review:premium:3:once")
        assert key not in keys
        exists.assert_awaited_with(key, create=False)
        assert asyncio.run(_review(once, premium)).status == "pending"
        service.lookup.assert_awaited_once_with(key, premium)
    service.resolve_self.assert_not_awaited()
    service.review_once.assert_not_awaited()


@pytest.mark.parametrize("issue", ["missing", "target", "unidentified", "halt"])
def test_premium_once_fails_closed_before_network(issue: str) -> None:
    first, service = _orders()
    once = replace(first, premium_once=True)
    products = review_products(STARS.target)
    saved = list(products * 2)
    if issue == "missing":
        saved.pop()
    if issue == "target":
        saved[5] = replace(saved[5], target="other_demo")
    if issue == "unidentified":
        service.intents.prior.side_effect = [REF] * 7 + [None]
    service.intents.requested = AsyncMock(return_value=tuple(saved))
    db = service.intents.engine.begin.return_value.__aenter__.return_value
    db.scalar = AsyncMock(return_value=False)
    with (
        patch("app.fragment_review.current", return_value=Version(cause="manual")),
        patch.object(ReviewOrders, "_bind"),
        pytest.raises(
            Unavailable, match="^unknown$" if issue == "unidentified" else "^changed$"
        ),
    ):
        asyncio.run(_review(once, products[1]))
    service.resolve_self.assert_not_awaited()
    service.lookup.assert_not_awaited()
    service.review_once.assert_not_awaited()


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


@pytest.mark.parametrize("second_round", [False, True])
def test_emergency_stops_new_requests_before_network(second_round: bool) -> None:
    orders, service = _orders()
    orders = replace(orders, second_round=second_round)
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
        patch("app.fragment_review._risk", return_value=(900, False, None)) as risk,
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
