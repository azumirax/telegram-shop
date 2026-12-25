import asyncio
import json
from uuid import uuid4

import httpx
import pytest
from pydantic import SecretStr

from app.bezanbecard import Contract, Proof, created, payload, verify
from app.providers import GatewayConfig

_ORIGIN = "https://shop.invalid"
_GATE = GatewayConfig(
    merchant="demo", callback_url=_ORIGIN + "/callback", return_url=_ORIGIN + "/return"
)
_OP = uuid4()
_TOKEN = "synthetic-token-1"
_ORDER = {
    "merchant_id": "demo",
    "merchant_order_id": str(_OP),
    "payment_token": _TOKEN,
    "base_amount": 1_000_000,
    "unique_amount": 1_000_003,
    "status": "pending",
    "payment_url": "https://bezanbecard.invalid/pay/" + _TOKEN,
    "order_id": "demo-order",
}


def test_units_authorization_and_exact_identity() -> None:
    request = json.loads(payload(_GATE, _ORIGIN, _OP, 100_000))
    assert request["amount"] == 1_000_000 and request["merchant_order_id"] == str(_OP)
    order = created(_ORDER, _OP, 100_000, "demo")
    assert order and order.unique_amount == 1_000_003
    assert _TOKEN not in repr(order)
    paid = {**_ORDER, "status": "paid", "payment_reference": "PAID123"}
    assert verify(paid, _OP, 100_000, "demo", order) == Proof("paid", "PAID123")
    for field in (
        "merchant_id",
        "merchant_order_id",
        "payment_token",
        "order_id",
        "base_amount",
        "unique_amount",
        "payment_reference",
    ):
        missing = dict(paid)
        del missing[field]
        assert verify(missing, _OP, 100_000, "demo", order) == Proof("mismatch")
    for field, value in (
        ("merchant_id", "other"),
        ("merchant_order_id", str(uuid4())),
        ("payment_token", "different"),
        ("order_id", "different"),
        ("base_amount", 1_000_000.0),
        ("unique_amount", 1_000_000),
    ):
        changed = {**paid, field: value}
        assert verify(changed, _OP, 100_000, "demo", order) == Proof("mismatch")
    for status in ("pending", "needs_review", "expired"):
        assert verify({**paid, "status": status}, _OP, 100_000, "demo", order) == Proof(
            status
        )
    assert verify({**paid, "status": "complete"}, _OP, 100_000, "demo", order) == Proof(
        "unknown"
    )


@pytest.mark.parametrize("amount", [False, -1, 0, 999, 100_000_001, 1.0])
def test_amount_validation(amount: int) -> None:
    with pytest.raises(ValueError):
        payload(_GATE, _ORIGIN, _OP, amount)


@pytest.mark.parametrize(
    "invalid",
    [
        {"order_id": None},
        {"payment_token": "short"},
        {"payment_url": "https://other.invalid"},
        {"payment_url": "https://bezanbecard.invalid/pay/other-token"},
        {"status": "not-a-status"},
        {"unique_amount": True},
        {"unique_amount": 0},
        {"base_amount": 100_000},
        {"merchant_id": "another"},
    ],
)
def test_bad_creation_rejected(invalid: dict[str, object]) -> None:
    assert created({**_ORDER, **invalid}, _OP, 100_000, "demo") is None


@pytest.mark.parametrize(
    ("http_status", "expected"),
    [
        (401, "unauthenticated"),
        (403, "forbidden"),
        (404, "not_found"),
        (408, "unknown"),
        (429, "rate_limited"),
        (503, "unknown"),
        (302, "unknown"),
        (400, "validation_error"),
        (200, "unknown"),
    ],
)
def test_no_error_proves_payment(http_status: int, expected: str) -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "bezanbecard.invalid"
        assert (
            request.method == "GET"
            and request.url.path == "/api/v1/public/orders/" + _TOKEN
        )
        assert request.headers["x-api-key"] == "sample"
        return httpx.Response(
            http_status, text="private", headers={"location": "https://other.invalid"}
        )

    contract = Contract(httpx.MockTransport(handle))
    assert asyncio.run(contract.query(SecretStr("sample"), _TOKEN)) == (expected, {})
