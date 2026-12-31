"""قراردادهای تاییدشده فقط با پاسخ ساختگی و بدون شبکه."""

import json
from datetime import UTC, datetime
from uuid import uuid4

import pytest
from aiogram.methods import GiftPremiumSubscription, SendGift

from app.service_contracts import (
    samaritan_request,
    sample_response,
    telegram_request,
    verified,
)
from app.service_dispatch import Offer, Ticket
from app.service_sales import Selection
from app.service_settings import ServiceSettings

ACTOR = 7788
REF = b"r" * 32


def offer(item: Selection) -> Offer:
    return Offer(Ticket("trial-b", 2, uuid4(), item), 155001, 52, datetime.now(UTC))


@pytest.mark.parametrize("months,stars", [(3, 1000), (6, 1500), (12, 2500)])
def test_telegram_term(months: int, stars: int) -> None:
    item = Selection(service="premium", peer=ACTOR, units=months)
    request = telegram_request(item)
    assert isinstance(request, GiftPremiumSubscription)
    assert (request.user_id, request.month_count, request.star_count) == (
        ACTOR,
        months,
        stars,
    )


@pytest.mark.parametrize("gift", [1, 2, 3])
def test_telegram_gift(gift: int) -> None:
    request = telegram_request(
        Selection(service="gift", peer=ACTOR, units=1, gift=gift)
    )
    assert isinstance(request, SendGift)
    assert request.user_id == ACTOR and request.gift_id == str(gift)
    assert request.chat_id is None and request.pay_for_upgrade is False


@pytest.mark.parametrize(
    "item",
    [
        Selection(service="premium", peer=ACTOR, units=6),
        Selection(service="gift", peer=ACTOR, units=1, gift=1),
    ],
)
def test_telegram_only_unambiguous_outgoing_transaction(item: Selection) -> None:
    sale = offer(item)
    raw = sample_response(sale, ACTOR, REF)
    assert raw and verified(sale, ACTOR, REF, raw)
    assert not verified(sale, ACTOR, REF, None)
    assert not verified(sale, ACTOR, REF, '{"transactions":[]}')
    tx = json.loads(raw)["transactions"][0]
    partner = tx["receiver"]
    for rows in (
        [tx, {**tx, "id": "another"}],
        [tx, {**tx, "source": partner, "receiver": None}],
        [{**tx, "id": "different"}],
        [{**tx, "amount": tx["amount"] + 1}],
        [{**tx, "nanostar_amount": 1}],
        [{**tx, "receiver": {**partner, "user": {**partner["user"], "id": 100}}}],
        [{**tx, "receiver": {**partner, "transaction_type": "invoice_payment"}}],
        [
            {
                **tx,
                "receiver": {
                    **partner,
                    "gift": None,
                    "premium_subscription_duration": 3,
                },
            }
        ],
    ):
        assert not verified(sale, ACTOR, REF, json.dumps({"transactions": rows}))


def test_samaritan_cap_key_and_partial_evidence() -> None:
    sale = offer(Selection(service="stars", peer=ACTOR, units=50))
    req = samaritan_request(sale, ACTOR)
    assert req == {
        "idempotency_key": sale.ticket.payment.hex,
        "type": "stars",
        "username": "demo_self",
        "amount": 50,
        "max_cost_ton": "1.55053",
    }
    assert samaritan_request(sale, ACTOR + 1)["username"] == "demo_friend"
    raw = sample_response(sale, ACTOR, REF)
    assert raw and verified(sale, ACTOR, REF, raw)
    assert not verified(sale, ACTOR, REF, '{"ok":true}')
    assert not verified(sale, ACTOR, REF, '{"ok":false,"error":"unknown"}')
    assert not verified(
        sale, ACTOR, REF, raw.replace("1.55053", "1.550530000000000001")
    )
    tx = json.loads(raw)["transaction"]
    for k, v in (
        ("transaction_id", "bogus"),
        ("recipient", "demo_friend"),
        ("item_quantity", 51),
        ("product_type", "premium"),
        ("idempotency_key", uuid4().hex),
        ("status", "confirmed"),
        ("price_ton", 1),
        ("gas_fee_ton", None),
        ("total_ton", 2),
        ("transfer_fee_ton", 1),
        ("error_message", "unknown"),
    ):
        assert not verified(
            sale, ACTOR, REF, json.dumps({"ok": True, "transaction": {**tx, k: v}})
        )


@pytest.mark.parametrize("units", [49, 10_000_001])
def test_contract_limit_before_quote(units: int) -> None:
    with pytest.raises(ValueError):
        ServiceSettings(
            enabled=True, provider="trial-b", min_units=units, max_units=units
        ).check_service("stars")
    with pytest.raises(ValueError):
        samaritan_request(
            offer(Selection(service="stars", peer=ACTOR, units=units)), ACTOR
        )


@pytest.mark.parametrize(
    "item",
    [
        Selection(service="boost", peer=-1000000000001, units=2),
        Selection(service="reaction", peer=-1000000000001, units=1, post=3),
    ],
)
def test_no_integration_for_unapproved_services(item: Selection) -> None:
    sale = offer(item)
    with pytest.raises(ValueError):
        telegram_request(item)
    with pytest.raises(ValueError):
        samaritan_request(sale, ACTOR)
    assert sample_response(sale, ACTOR, REF) is None
