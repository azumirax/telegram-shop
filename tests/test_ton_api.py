"""درگاه آزمایشی وب با نشست واقعی در حافظه و داده ساختگی، بدون شبکه."""

from datetime import UTC, datetime
from decimal import Decimal
from email.utils import format_datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import AsyncConnection
from starlette.datastructures import State

from app import ton_api
from app.access import AccessPolicy, Permission, Role
from app.auth import Account, Auth, _csrf
from app.main import app
from app.owner_proof import OwnerProof
from app.shop import Shop
from app.swapwallet import SwapObserver
from app.ton_pricing import Pricing
from app.ton_settings import TonSettings

ORIGIN = "https://panel.example"
OWNER = 101
MANAGER = 202
NOW = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)
SECRET = "a" * 64
PROOF = {"challenge": "a" * 43}
SETTINGS = TonSettings(
    pricing=Pricing(
        min_nano=1,
        max_nano=2**63 - 1,
        markup_bps=500,
        max_fee_toman=7080,
        min_profit_toman=0,
        quote_seconds=90,
        max_age_seconds=300,
    ),
    reserve_nano=2**53 + 1,
)


@pytest.fixture
def db(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    shop = MagicMock(spec=Shop)
    shop.trial_owner_id = OWNER
    shop.lock_policy.return_value = AccessPolicy(
        OWNER, MANAGER, frozenset({Permission.VIEW_SETTINGS})
    )
    shop.engine = MagicMock()
    conn = AsyncMock(spec=AsyncConnection)
    shop.engine.begin.return_value.__aenter__.return_value = conn
    result = MagicMock()
    result.one_or_none.return_value = SimpleNamespace(
        revision=4, value=SETTINGS.model_dump()
    )
    conn.execute.return_value = result
    monkeypatch.setattr(
        app, "state", State({"shop": shop, "owner_proof": AsyncMock(spec=OwnerProof)})
    )
    return conn


def browser(actor: int = OWNER) -> TestClient:
    account = Account(actor, "demo", "s1:" + "0" * 32 + ":" + "0" * 64)
    cache = MagicMock()
    cache.get = AsyncMock(return_value=account.binding(ORIGIN).encode())
    auth = Auth(cache, (account,), ORIGIN)
    app.state.auth = auth
    client = TestClient(
        app, base_url=ORIGIN, headers={"Origin": ORIGIN, "X-CSRF-Token": _csrf(SECRET)}
    )
    client.cookies.set("__Host-shop", SECRET)
    return client


def body() -> dict[str, object]:
    return {
        "revision": "4",
        "confirmed": True,
        "reason": "تنظیم تست",
        "value": ton_api._wire(
            SETTINGS.model_copy(update={"sale_enabled": True}).model_dump()
        ),
    }


def test_trial_draft_is_owner_only_and_does_not_override_saved_values(
    db: AsyncMock,
) -> None:
    path = "/api/ton/settings"
    client = browser()
    assert "trial_defaults" not in client.get(path).json()
    db.execute.return_value.one_or_none.return_value = None
    assert "trial_defaults" not in browser(MANAGER).get(path).json()
    client = browser()
    snapshot = client.get(path).json()
    assert snapshot["revision"] == "0"
    assert snapshot["value"] == ton_api._wire(TonSettings().model_dump())
    proposed = snapshot["trial_defaults"]
    assert not proposed["sale_enabled"] and not proposed["deposit_enabled"]
    assert proposed["pricing"]["max_nano"] == "150000000000"
    assert proposed["deposit_max_nano"] == "2000000000"
    assert all("INSERT" not in str(call.args[0]) for call in db.execute.await_args_list)
    proposed.update(sale_enabled=True, deposit_enabled=True)
    proposed["pricing"].update(markup_bps="0", markup_toman="5000")
    request = {**body(), "revision": "0", "value": proposed, "proof": PROOF}
    result = client.post(path, json=request)
    assert result.status_code == 200
    assert result.json() == {"revision": "1", "trial": True, "value": proposed}
    app.state.shop.trial_owner_id = 0
    production = client.get(path).json()
    assert "trial_defaults" not in production and not production["trial"]
    assert production["value"]["pricing"] is None
    assert client.post(path, json=request).status_code == 403


def test_exact_settings_require_session_origin_csrf_and_fresh_revision(
    monkeypatch: pytest.MonkeyPatch, db: AsyncMock
) -> None:
    client = browser()
    page = client.get("/api/ton/settings")
    assert page.status_code == 200 and page.headers["cache-control"] == "no-store"
    data = page.json()
    assert data["value"]["pricing"]["max_nano"] == str(2**63 - 1)
    assert data["value"]["reserve_nano"] == str(2**53 + 1)
    endpoint = "/api/ton/settings"
    for headers in [{"Origin": "https://elsewhere.example"}, {"X-CSRF-Token": "bad"}]:
        assert client.post(endpoint, json=body(), headers=headers).status_code == 403
    assert client.post(endpoint, json={**body(), "revision": "3"}).status_code == 409
    updated = client.post(endpoint, json={**body(), "proof": PROOF})
    assert updated.status_code == 200 and updated.json()["revision"] == "5"
    assert db.execute.await_args.args[1]["actor"] == OWNER
    client.cookies.clear()
    assert client.get(endpoint).status_code == 401


@pytest.mark.parametrize(
    "changes",
    [
        {"confirmed": False},
        {"confirmed": "true"},
        {"reason": " "},
        {"revision": True},
        {"actor": OWNER},
        {"value": {"sale_enabled": False}},
        {"wallet": "private"},
        {"value": {**SETTINGS.model_dump(), "production": True}},
        {"value": {**SETTINGS.model_dump(), "reserve_nano": "1e3"}},
        {"value": {**SETTINGS.model_dump(), "reserve_nano": "9223372036854775808"}},
    ],
)
def test_reject_override_and_invalid_amounts(
    monkeypatch: pytest.MonkeyPatch, db: AsyncMock, changes: dict[str, object]
) -> None:
    response = browser().post("/api/ton/settings", json={**body(), **changes})
    assert response.status_code == 422
    assert "private" not in response.text


def test_reports_reject_delegated_and_outside_trial(
    monkeypatch: pytest.MonkeyPatch, db: AsyncMock
) -> None:
    client = browser(MANAGER)
    assert client.get("/api/ton/settings").status_code == 200
    assert client.post("/api/ton/settings", json=body()).status_code == 403
    monkeypatch.setattr(
        app.state,
        "ton_observer",
        SwapObserver(transport=httpx.MockTransport(lambda _: httpx.Response(403))),
        raising=False,
    )
    for endpoint in ("orders", "deposits", "history", "status"):
        assert client.get("/api/ton/" + endpoint).status_code == 403
    client = browser()
    app.state.shop.trial_owner_id = 0
    for endpoint in ("orders", "deposits"):
        assert client.get("/api/ton/" + endpoint).status_code == 403
    assert client.post("/api/ton/settings", json=body()).status_code == 403


@pytest.mark.parametrize(
    "query",
    ["wallet=untrusted", "size=0", "page=0", "state=unknown-state", "q=private"],
)
def test_lists_do_not_accept_arbitrary_filters(
    monkeypatch: pytest.MonkeyPatch, db: AsyncMock, query: str
) -> None:
    client = browser()
    for resource in ("deposits", "orders"):
        assert client.get(f"/api/ton/{resource}?{query}").status_code == 422


def test_history_includes_changes_not_actor_id(
    monkeypatch: pytest.MonkeyPatch, db: AsyncMock
) -> None:
    db.execute.return_value = [
        SimpleNamespace(
            revision=2,
            at=NOW,
            actor_role=Role.OWNER.value,
            by_self=True,
            reason="تست",
            actor_id=OWNER,
            previous=TonSettings().model_dump(),
            value=SETTINGS.model_dump(),
        )
    ]
    response = browser().get("/api/ton/history")
    result = response.json()
    assert result["more"] and "actor_id" not in result["items"][0]
    assert result["items"][0]["current"]["reserve_nano"] == str(2**53 + 1)


def test_deposit_projection_never_exposes_private_data(
    monkeypatch: pytest.MonkeyPatch, db: AsyncMock
) -> None:
    result = MagicMock()
    result.mappings.return_value = [
        {
            "records": 1,
            "tx": "e" * 64,
            "invoice_id": uuid4(),
            "state": "amount",
            "at": NOW,
            "nano": 2**53 + 1,
            "expected_nano": 2**53 + 2,
            "amount": 30000,
            "expires_at": NOW,
        }
    ]
    db.execute.return_value = result
    page = browser().get("/api/ton/deposits?state=review")
    assert page.status_code == 200 and page.json()["total"] == 1
    item = page.json()["items"][0]
    assert item["nano"] == str(2**53 + 1)
    assert not {"wallet", "memo", "account", "user_id", "address"} & set(item)


def test_swap_status_is_owner_only_read_and_never_private(
    monkeypatch: pytest.MonkeyPatch, db: AsyncMock
) -> None:
    attempts = []

    def observe(request: httpx.Request) -> httpx.Response:
        attempts.append(request)
        assert (
            "Authorization" not in request.headers and "Cookie" not in request.headers
        )
        return httpx.Response(
            200,
            headers={
                "date": format_datetime(NOW, usegmt=True),
                "cache-control": "no-store",
            },
            json={
                "status": "OK",
                "result": {"USDT/IRT": "295000.001", "TON/USDT": "42"},
            },
        )

    observer = SwapObserver(transport=httpx.MockTransport(observe), clock=lambda: NOW)
    monkeypatch.setattr(app.state, "ton_observer", observer, raising=False)
    client = browser(MANAGER)
    url = "/api/ton/status"
    assert client.post(url, json={}).status_code == 403
    client = browser()
    assert client.get(url).json()["status"] == "idle"
    assert client.post(url, json={"token": "private"}).status_code == 422
    assert not attempts
    for _ in range(2):
        response = client.post(url, json={})
        assert response.status_code == 200 and response.json()["available"]
        assert Decimal(response.json()["price"]) == Decimal("295000.001")
        assert "TON/USDT" not in response.text
    assert len(attempts) == 1


def test_public_wallet_registry_never_accepts_secrets_or_production_changes(
    db: AsyncMock,
) -> None:
    app.state.panel_origin = ORIGIN
    app.state.ton_trial_receiver = "0QAAAQIDBAUGBwgJCgsMDQ4PEBESExQVFhcYGRobHB0eH_vs"
    path = "/api/ton/wallets"
    body = {
        "role": "receive",
        "reason": "جایگزینی کیف",
        "revision": "0",
        "address": app.state.ton_trial_receiver,
    }
    client = browser(MANAGER)
    assert client.get(path).status_code == 403
    assert client.post(path + "/prepare", json=body).status_code == 403
    client = browser()
    assert (
        client.post(
            path + "/prepare", json=body, headers={"X-CSRF-Token": "bad"}
        ).status_code
        == 403
    )
    for patch in (
        {"reason": "private phrase"},
        {"address": "private phrase"},
        {"private_key": "private phrase"},
        {"address": "UQ" + app.state.ton_trial_receiver[2:]},
        {"address": app.state.ton_trial_receiver[:-1] + "x"},
    ):
        response = client.post(path + "/prepare", json={**body, **patch})
        assert response.status_code == 422 and "private" not in response.text
    app.state.shop.trial_owner_id = 0
    result = client.get(path).json()
    assert (
        result["network"] == "production"
        and not result["receive"]
        and not result["sale"]
    )
    assert client.post(path + "/prepare", json=body).status_code == 403
    assert (
        client.post(
            path + "/confirm",
            json={
                "id": str(uuid4()),
                "reason": "جایگزینی کیف",
                "revision": "0",
                "confirmed": False,
            },
        ).status_code
        == 422
    )
    db.execute.assert_not_awaited()
