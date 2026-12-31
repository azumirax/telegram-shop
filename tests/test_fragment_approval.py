"""تایید مقید به فاکتور با نشست در حافظه و کلید عبور موقت."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from starlette.datastructures import State
from test_owner_proof import Cache, Device
from test_owner_proof import settings as settings  # noqa: PLC0414 - pytest fixture
from test_ton_api import OWNER, browser

from app import fragment_api
from app.access import AccessPolicy
from app.config import Settings
from app.fragment_policy import Version
from app.fragment_sales import Offer, Sale, _invoice
from app.fragment_source import Product
from app.main import app
from app.orders import Order, Stage
from app.owner_proof import OwnerProof
from app.shop import Shop


def _sale() -> Sale:
    item = Product("stars", "demo_self", 50)
    now = datetime.now(UTC)
    order = Order(
        uuid4(),
        OWNER,
        True,
        "fragment_stars",
        500,
        uuid4(),
        now,
        now + timedelta(seconds=120),
        Stage.RESERVED,
    )
    offer = Offer(10_000, 100, 150, 200)
    invoice = _invoice(
        item, order.payment_id, offer.nano, order.expires_at, offer.reserve
    )
    return Sale(order, item, 7, offer, invoice, True)


def test_immutable_decision_fields() -> None:
    sale = _sale()
    for changed in (
        replace(sale, order=replace(sale.order, user_id=OWNER + 1)),
        replace(sale, order=replace(sale.order, total=sale.order.total + 1)),
        replace(sale, order=replace(sale.order, payment_id=uuid4())),
        replace(sale, product=replace(sale.product, target="demo_user")),
        replace(sale, revision=sale.revision + 1),
        replace(sale, offer=replace(sale.offer, reserve=sale.offer.reserve + 1)),
        replace(sale, invoice=_sale().invoice),
    ):
        assert changed.decision_hash != sale.decision_hash
    assert (
        replace(
            sale, order=replace(sale.order, state=Stage.UNKNOWN), needs_approval=False
        ).decision_hash
        == sale.decision_hash
    )


@pytest.mark.parametrize("substitute", [True, False])
def test_approval_passkey(
    settings: Settings, monkeypatch: pytest.MonkeyPatch, substitute: bool
) -> None:
    item = _sale()
    device = Device()
    proof = OwnerProof(
        Cache().redis, settings.model_copy(update={"owner_passkeys": device.enroll()})
    )
    shop = MagicMock(spec=Shop)
    shop.trial_owner_id = OWNER
    monkeypatch.setattr(fragment_api, "_scope", AsyncMock(return_value=(True, 1)))
    shop.lock_policy.return_value = AccessPolicy(OWNER)
    shop.engine = MagicMock()
    worker = MagicMock()
    worker.account = AsyncMock()
    worker.sales.read = AsyncMock(return_value=item)
    commit = AsyncMock()
    monkeypatch.setattr(app, "state", State({"shop": shop, "owner_proof": proof}))
    monkeypatch.setattr(fragment_api, "_worker", lambda request: worker)
    monkeypatch.setattr(fragment_api, "commit", commit)
    monkeypatch.setattr(
        fragment_api, "current", AsyncMock(return_value=Version(revision=7))
    )
    monkeypatch.setattr(fragment_api, "report", AsyncMock(return_value={"trial": True}))
    client = browser()
    payload = {
        "sales_revision": 1,
        "action": "approve",
        "revision": "7",
        "order_id": str(item.order.id),
        "reason": "آزمون تصمیم",
        "confirmed": True,
    }
    url = "/api/sales/"
    challenge = client.post(url + "challenge", json=payload)
    assert challenge.status_code == 200
    assert item.decision_hash not in challenge.text
    token = challenge.json()["challenge"]
    body = {
        **payload,
        "proof": {"challenge": token, "assertion": device.assertion(token)},
    }
    if substitute:
        worker.sales.read.return_value = replace(item, invoice=_sale().invoice)
    result = client.post(url + "change", json=body)
    assert result.status_code == (403 if substitute else 200)
    worker.sales.read.return_value = item
    assert client.post(url + "change", json=body).status_code == 403
    if substitute:
        commit.assert_not_awaited()
    else:
        commit.assert_awaited_once()
        assert commit.await_args is not None
        assert commit.await_args.kwargs["decision"] == item.decision_hash
    worker.sales.read.return_value = replace(item, approval_blocked=True)
    assert client.post(url + "challenge", json=payload).status_code == 409
