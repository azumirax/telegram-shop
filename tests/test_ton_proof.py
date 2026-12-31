"""کنترل اتصال احراز مجدد به مسیرهای پیشین TON با نشست واقعی در حافظه."""

from typing import cast
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi import HTTPException
from test_ton_api import (
    MANAGER,
    NOW,
    ORIGIN,
    OWNER,
    PROOF,
    SETTINGS,
    body,
    browser,
)
from test_ton_api import db as db  # noqa: PLC0414 - exported pytest fixture

from app import ton_api, ton_operations, ton_wallet_api
from app.access import AccessPolicy, Permission
from app.main import app

_ROUTES = ["settings", "risk", "supply", "wallets/confirm"]


def _change(route: str) -> dict[str, object]:
    base = {"confirmed": True, "reason": "بررسی محدودیت"}
    if route == "settings":
        return body()
    if route == "risk":
        return {
            **base,
            "revision": "0",
            "value": {
                "max_age_ms": "4000",
                "skew_ms": "900",
                "timeout_ms": "2500",
                "spread_bps": "25",
                "jump_bps": "100",
                "slippage_pips": "4000",
            },
        }
    if route == "supply":
        return {
            **base,
            "method": "ton",
            "source": "TEST1",
            "nano": "1000",
            "usdt_micro": "0",
            "purchase_toman": "300",
            "reference_toman": "0",
            "trade_toman": "2",
            "withdrawal_toman": "2",
            "conversion_toman": "0",
            "other_toman": "1",
        }
    return {**base, "id": str(uuid4()), "revision": "0", "reason": "جایگزینی کیف"}


@pytest.fixture
def ready(db: AsyncMock, monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    app.state.panel_origin = ORIGIN
    app.state.ton_trial_receiver = "0QAAAQIDBAUGBwgJCgsMDQ4PEBESExQVFhcYGRobHB0eH_vs"
    db.execute.return_value.scalar_one.return_value = NOW
    monkeypatch.setattr(
        ton_wallet_api,
        "proposal_data",
        AsyncMock(
            return_value={"verified": True, "revision": "0", "reason": "جایگزینی کیف"}
        ),
    )
    monkeypatch.setattr(ton_wallet_api.Registry, "confirm", AsyncMock())
    monkeypatch.setattr(ton_wallet_api.Registry, "status", AsyncMock(return_value={}))
    monkeypatch.setattr(ton_operations, "register", AsyncMock())
    monkeypatch.setattr(ton_operations, "supplies", AsyncMock(return_value={}))
    app.state.owner_proof.begin.return_value = PROOF
    return db


@pytest.mark.parametrize("route", _ROUTES)
def test_proof_scope_and_exact_body(route: str, ready: AsyncMock) -> None:
    path = "/api/ton/" + route
    change = _change(route)
    client = browser()
    service = app.state.owner_proof
    assert client.post(path + "/challenge", json=change).json() == PROOF
    intent = service.begin.await_args.args[1]
    assert intent["scope"] == path and "proof" not in intent["change"]
    assert intent["change"]["reason"] == change["reason"]
    assert client.post(path, json={**change, "proof": PROOF}).status_code == 200
    assert service.verify.await_args.args[:2] == service.begin.await_args.args
    assert service.verify.await_args.args[2].challenge == PROOF["challenge"]
    if route == "supply":
        record = cast(AsyncMock, ton_operations.register)
        assert record.await_args is not None
        document = record.await_args.args[2]
        assert (
            type(document) is ton_operations.Supply and document.model_dump() == change
        )
    elif route == "wallets/confirm":
        confirmation = cast(AsyncMock, ton_wallet_api.Registry.confirm)
        assert confirmation.await_args is not None
        assert confirmation.await_args.args[0].model_dump(mode="json") == change
    assert all(
        PROOF["challenge"] not in str(call.args)
        for call in ready.execute.await_args_list
    )


@pytest.mark.parametrize("route", _ROUTES)
def test_missing_proof_or_delegated_session_never_reaches_change(
    route: str, ready: AsyncMock
) -> None:
    client = browser()
    path = "/api/ton/" + route
    change = _change(route)
    assert client.post(path, json=change).status_code == 403
    assert (
        client.post(path + "/challenge", json={**change, "proof": PROOF}).status_code
        == 422
    )
    client = browser(MANAGER)
    assert client.post(path + "/challenge", json=change).status_code == 403
    assert client.post(path, json={**change, "proof": PROOF}).status_code == 403
    app.state.owner_proof.begin.assert_not_awaited()
    app.state.owner_proof.verify.assert_not_awaited()
    client = browser()
    app.state.owner_proof = None
    assert client.post(path, json={**change, "proof": PROOF}).status_code == 503
    assert all(
        "INSERT" not in str(call.args[0]) for call in ready.execute.await_args_list
    )


@pytest.mark.parametrize("route", _ROUTES)
def test_session_revoked_during_factor_check(route: str, ready: AsyncMock) -> None:
    client = browser()

    def revoke(*args: object) -> None:
        app.state.auth._cache.get.return_value = None

    app.state.owner_proof.verify.side_effect = revoke
    response = client.post("/api/ton/" + route, json={**_change(route), "proof": PROOF})
    assert response.status_code == 401
    assert all(
        "INSERT" not in str(call.args[0]) for call in ready.execute.await_args_list
    )
    cast(AsyncMock, ton_operations.register).assert_not_awaited()
    cast(AsyncMock, ton_wallet_api.Registry.confirm).assert_not_awaited()


def test_changing_one_field_does_not_match_authorized_intent(ready: AsyncMock) -> None:
    client = browser()
    path = "/api/ton/supply"
    service = app.state.owner_proof
    change = _change("supply")
    assert client.post(path + "/challenge", json=change).status_code == 200

    def strict(*args: object) -> None:
        if args[:2] != service.begin.await_args.args:
            raise HTTPException(403, "invalid_proof")

    service.verify.side_effect = strict
    assert (
        client.post(
            path, json={**change, "proof": PROOF, "purchase_toman": "301"}
        ).status_code
        == 403
    )
    cast(AsyncMock, ton_operations.register).assert_not_awaited()


def test_only_display_interval_can_be_delegated_without_proof(ready: AsyncMock) -> None:
    app.state.shop.lock_policy.return_value = AccessPolicy(
        OWNER, MANAGER, frozenset({Permission.VIEW_SETTINGS, Permission.EDIT_SETTINGS})
    )
    client = browser(MANAGER)
    path = "/api/ton/settings"
    assert SETTINGS.pricing is not None
    updated = SETTINGS.model_copy(
        update={"pricing": SETTINGS.pricing.model_copy(update={"refresh_minutes": 8})}
    )
    value = ton_api._wire(updated.model_dump())
    assert client.post(path, json={**body(), "value": value}).status_code == 200
    for actor in [OWNER, MANAGER]:
        client = browser(actor)
        assert (
            client.post(
                path, json={**body(), "value": {**value, "sale_enabled": True}}
            ).status_code
            == 403
        )
    app.state.owner_proof.verify.assert_not_awaited()
