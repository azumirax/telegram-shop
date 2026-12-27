from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest

from app.orders import Order, Stage
from app.service_dispatch import Evidence, Offer, Ticket
from app.service_sales import Sale, Selection, price
from app.service_settings import ServiceSettings

NOW = datetime.now(UTC)
CONFIG = ServiceSettings(
    enabled=True,
    unit_cost=201,
    max_units=200,
    stock=500,
    fee=2,
    max_fee_toman=3,
    markup_bps=500,
    markup_toman=0,
    min_profit_toman=5,
)
ITEM = Selection(service="stars", units=51, peer=98765)


@pytest.mark.parametrize(
    "bad",
    [
        {"peer": 0},
        {"peer": -98765},
        {"peer": True},
        {"units": True},
        {"units": 1.5},
        {"service": "premium", "units": 7},
        {"service": "gift", "units": 1},
        {"service": "gift", "gift": 1},
        {"service": "boost"},
        {"service": "reaction", "peer": -1000000000001},
        {"service": "reaction", "post": 42},
        {"gift": 1},
        {"post": 33},
        {"service": "ton"},
    ],
)
def test_reject_invalid_product_and_destination(bad: dict[str, object]) -> None:
    with pytest.raises(ValueError):
        Selection.model_validate({**ITEM.model_dump(), **bad})


def test_price_round_once_and_guard_policy() -> None:
    assert price(ITEM, CONFIG) == 10764
    assert (
        price(ITEM, CONFIG.model_copy(update={"markup_toman": 23, "markup_bps": 0}))
        == 10274
    )
    with pytest.raises(PermissionError):
        price(ITEM, ServiceSettings())
    for changes in (
        {"unit_cost": 2**63 - 1},
        {"min_profit_toman": 512},
        {"max_units": 50},
        {"min_units": 52},
    ):
        with pytest.raises(ValueError):
            price(ITEM, CONFIG.model_copy(update=changes))


def test_offer_and_proof_bind_every_field() -> None:
    order = Order(
        uuid4(),
        42,
        True,
        "stars",
        price(ITEM, CONFIG),
        uuid4(),
        NOW,
        NOW + timedelta(minutes=2),
        Stage.RESERVED,
    )
    sale = Sale(order, ITEM, 3, CONFIG)
    ticket = Ticket.for_sale(sale)
    Offer(ticket, 10251, 2, order.expires_at).check(sale, NOW)
    for cost, fee, until in (
        (10251, 2, NOW),
        (10760, 2, order.expires_at),
        (10251, 4, order.expires_at),
    ):
        with pytest.raises(ValueError):
            Offer(ticket, cost, fee, until).check(sale, NOW)
    for wrong in (
        Ticket("trial-b", 3, ticket.payment, ITEM),
        Ticket("trial-a", 4, ticket.payment, ITEM),
        Ticket("trial-a", 3, ticket.payment, ITEM.model_copy(update={"units": 52})),
    ):
        with pytest.raises(ValueError):
            Offer(wrong, 10251, 2, order.expires_at).check(sale, NOW)
        assert not Evidence(wrong, "delivered", b"r" * 32, 10251, 2, True).matches(
            sale, 10251, 2
        )
    assert not Evidence(ticket, "rejected", b"r" * 32, 0, 2, True).matches(
        sale, 10251, 2
    )
    assert str(ITEM.peer) not in repr(ticket)
