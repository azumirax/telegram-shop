"""درگاه مالک با نشست ساختگی، کنترل نسخه و محرمانگی کلید."""

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy.ext.asyncio import AsyncConnection
from starlette.datastructures import State
from test_owner_proof import ACTOR, Cache, Device
from test_owner_proof import settings as settings  # noqa: PLC0414 - pytest fixture

from app.access import AccessPolicy, Permission
from app.auth import Account, Auth, _csrf
from app.config import Settings
from app.main import app
from app.owner_proof import OwnerProof
from app.private_data import PrivateData
from app.service_settings import ServiceSettings
from app.shop import Shop

OWNER, MANAGER = ACTOR, 412
ORIGIN = "https://panel.example"
BASE = "/api/services/stars"
PATH = BASE + "/settings"
FAKE_KEY = "trial_" + "b" * 32


@pytest.fixture
def db(monkeypatch: pytest.MonkeyPatch, settings: Settings) -> AsyncMock:
    shop = MagicMock(spec=Shop)
    shop.lock_policy.return_value = AccessPolicy(
        OWNER, MANAGER, frozenset(Permission) - {Permission.MANAGE_ACCESS}
    )
    shop.trial_owner_id = OWNER
    shop.engine = MagicMock()
    db = AsyncMock(spec=AsyncConnection)
    shop.engine.begin.return_value.__aenter__.return_value = db
    result = MagicMock()
    result.one_or_none.return_value = None
    db.execute.return_value = result
    monkeypatch.setattr(
        app, "state", State({"shop": shop, "data_key": SecretStr("a" * 64)})
    )
    device = Device()
    active = settings.model_copy(
        update={"owner_passkeys": device.enroll(), "owner_totp": SecretStr("")}
    )
    app.state.device = device
    app.state.owner_proof = OwnerProof(Cache().redis, active)
    return db


def browser(actor: int = OWNER) -> TestClient:
    account = Account(actor, "demo", "s1:" + "0" * 32 + ":" + "0" * 64)
    cache = MagicMock()
    cache.get = AsyncMock(return_value=account.binding(ORIGIN))
    app.state.auth = Auth(cache, (account,), ORIGIN)
    token = "c" * 64
    client = TestClient(
        app, base_url=ORIGIN, headers={"Origin": ORIGIN, "X-CSRF-Token": _csrf(token)}
    )
    client.cookies.set("__Host-shop", token)
    return client


def authorize(
    client: TestClient, data: dict[str, object], path: str = PATH
) -> dict[str, object]:
    response = client.post(path + "/challenge", json=data)
    assert response.status_code == 200 and FAKE_KEY not in response.text
    token = response.json()["challenge"]
    return {
        **data,
        "proof": {"challenge": token, "assertion": app.state.device.assertion(token)},
    }


def body(client: TestClient) -> dict[str, object]:
    proposed = client.get(PATH).json()["value"]
    proposed.update(enabled=True, stock=str(2**53 + 1))
    return {
        "value": proposed,
        "revision": "0",
        "reason": " شبیه‌سازی ",
        "confirmed": True,
    }


@pytest.mark.parametrize("service", ["stars", "premium", "gift", "boost", "reaction"])
def test_disabled_until_versioned_and_simulation_only(
    service: str, db: AsyncMock
) -> None:
    client = browser()
    route = f"/api/services/{service}"
    initial = client.get(route + "/settings").json()
    assert initial["revision"] == "0" and initial["trial"] and not initial["has_key"]
    assert not initial["value"]["enabled"] and initial["value"]["stock"] == "0"
    assert "pg_advisory_xact_lock_shared" in str(db.execute.await_args_list[0].args[0])
    assert client.get(route + "/status").json()["mode"] == "disabled"
    db.execute.return_value.one_or_none.return_value = SimpleNamespace(
        revision=7,
        has_key=True,
        value=ServiceSettings(
            enabled=True, max_units=12 if service == "premium" else 1
        ).model_dump(),
    )
    status = client.get(route + "/status").json()
    assert status["mode"] == "simulation" and not status["connected"]
    assert status["revision"] == "7" and status["has_key"]


def test_settings_reject_stale_duplicate_and_unauthorized(db: AsyncMock) -> None:
    client = browser()
    data = body(client)
    for headers in [{"Origin": "https://elsewhere.example"}, {"X-CSRF-Token": "bad"}]:
        assert client.post(PATH, json=data, headers=headers).status_code == 403
    assert client.post(PATH, json={**data, "revision": "1"}).status_code == 409
    unchanged = client.get(PATH).json()["value"]
    assert (
        client.post(
            PATH, json=authorize(client, {**data, "value": unchanged})
        ).status_code
        == 422
    )
    for actor, trial in [(MANAGER, OWNER), (OWNER, 0)]:
        app.state.shop.trial_owner_id = trial
        denied = browser(actor)
        for route in ("settings", "history", "status", "orders"):
            assert denied.get(f"{BASE}/{route}").status_code == 403
        assert denied.post(PATH, json=data).status_code == 403
        assert denied.post(PATH + "/challenge", json=data).status_code == 403
    client.cookies.clear()
    assert client.get(PATH).status_code == 401
    assert client.post(PATH, json=data).status_code == 401
    assert client.post(PATH + "/challenge", json=data).status_code == 401
    assert all("INSERT" not in str(c.args[0]) for c in db.execute.await_args_list)


@pytest.mark.parametrize(
    "changes",
    [
        {"confirmed": False},
        {"reason": " "},
        {"reason": FAKE_KEY},
        {"data_key": "private"},
        {"revision": 0},
        {"api_key": "private"},
        {"revision": "01"},
        {"value": {"enabled": True}},
    ],
)
def test_invalid_change_protected(db: AsyncMock, changes: dict[str, object]) -> None:
    client = browser()
    result = client.post(PATH, json={**body(client), **changes})
    assert result.status_code == 422
    assert FAKE_KEY not in result.text and "private" not in result.text
    assert all("INSERT" not in str(c.args[0]) for c in db.execute.await_args_list)


@pytest.mark.parametrize(
    "changes",
    [
        {"min_units": "2"},
        {"stock": "-1"},
        {"unit_cost": "0"},
        {"unit_cost": 2**53},
        {"fee": "2"},
        {"stock": str(2**63)},
        {"markup_bps": "100"},
        {"markup_toman": "0"},
        {"timeout_seconds": "61"},
        {"quote_seconds": "0"},
        {"provider": "production"},
        {"enabled": 1},
        {"url": "https://untrusted.example"},
    ],
)
def test_invalid_policy(db: AsyncMock, changes: dict[str, object]) -> None:
    client = browser()
    value = client.get(PATH).json()["value"]
    result = client.post(PATH, json={**body(client), "value": {**value, **changes}})
    assert result.status_code == 422


def test_product_units(db: AsyncMock) -> None:
    client = browser()
    proposal = body(client)
    assert (
        client.post("/api/services/premium/settings", json=proposal).status_code == 422
    )
    value = client.get(PATH).json()["value"]
    value.update(enabled=True, min_units="3", max_units="12")
    proposal["value"] = value
    path = "/api/services/premium/settings"
    assert client.post(path, json=authorize(client, proposal, path)).status_code == 200
    assert client.post("/api/services/gift/settings", json=proposal).status_code == 422


def test_credentials_bound_to_service_revision_and_owner(db: AsyncMock) -> None:
    client = browser()
    data = {**body(client), "api_key": FAKE_KEY}
    result = client.post(PATH, json=authorize(client, data))
    assert result.status_code == 200 and result.headers["cache-control"] == "no-store"
    assert FAKE_KEY not in result.text
    assert result.json() == {
        "revision": "1",
        "trial": True,
        "value": data["value"],
        "has_key": True,
    }
    assert "pg_advisory_xact_lock(" in str(db.execute.await_args_list[-3].args[0])
    saved = db.execute.await_args.args[1]
    assert saved["reason"] == "شبیه‌سازی" and FAKE_KEY not in str(saved)
    encrypted = saved["encrypted"]
    cipher = PrivateData(app.state.data_key)
    purpose = "service:stars:trial-a:1"
    assert cipher.decrypt(encrypted, purpose=purpose, user_id=OWNER) == FAKE_KEY
    for wrong, actor in [
        ("service:stars:trial-b:1", OWNER),
        ("service:stars:trial-a:2", OWNER),
        ("service:gift:trial-a:1", OWNER),
        (purpose, MANAGER),
    ]:
        with pytest.raises(ValueError):
            cipher.decrypt(encrypted, purpose=wrong, user_id=actor)
    app.state.data_key = SecretStr("")
    assert client.post(PATH, json=authorize(client, data)).status_code == 422
    db.execute.return_value = [
        SimpleNamespace(
            revision=2,
            value=ServiceSettings().model_dump(),
            has_key=True,
            at=datetime.now(UTC),
            reason="کلید",
            by_self=True,
            encrypted_key=encrypted,
        )
    ]
    history = client.get(BASE + "/history?page=2&size=1")
    assert history.json()["more"] and db.execute.await_args.args[1]["offset"] == 1
    assert "encrypted" not in history.text and FAKE_KEY not in history.text
    assert "actor_id" not in history.text
    assert client.get(BASE + "/history?size=0").status_code == 422


def test_proof_required_and_consumed_once(db: AsyncMock) -> None:
    client = browser()
    proposal = body(client)
    assert client.post(PATH, json=proposal).status_code == 403
    assert (
        client.post(PATH + "/challenge", json={**proposal, "revision": "1"}).status_code
        == 409
    )
    signed = authorize(client, proposal)
    assert client.post(PATH + "/challenge", json=signed).status_code == 422
    assert client.post(PATH, json=signed).status_code == 200
    # The fixture keeps the revision unchanged so only single use can reject this request.
    assert client.post(PATH, json=signed).status_code == 403
    assert sum("INSERT" in str(c.args[0]) for c in db.execute.await_args_list) == 1


@pytest.mark.parametrize(
    "change", ["replace", "delete", "keep", "reason", "value", "service"]
)
def test_passkey_rejects_substitution(db: AsyncMock, change: str) -> None:
    client = browser()
    proposal = {**body(client), "api_key": FAKE_KEY}
    signed = authorize(client, proposal)
    tampered = signed.copy()
    path = PATH
    if change == "replace":
        tampered["api_key"] = "trial_" + "c" * 32
    elif change == "delete":
        tampered["api_key"] = ""
    elif change == "keep":
        del tampered["api_key"]
    elif change == "reason":
        tampered["reason"] = "تغییر دوم"
    elif change == "value":
        tampered["value"] = {**client.get(PATH).json()["value"], "stock": "2"}
    else:
        path = "/api/services/boost/settings"
    result = client.post(path, json=tampered)
    assert result.status_code == 403 and FAKE_KEY not in result.text
    assert client.post(PATH, json=signed).status_code == 403
    assert all("INSERT" not in str(c.args[0]) for c in db.execute.await_args_list)


def test_passkey_revoked_session_during_verification(db: AsyncMock) -> None:
    client = browser()
    signed = authorize(client, body(client))
    app.state.auth._cache.get.side_effect = [
        app.state.auth._cache.get.return_value,
        None,
    ]
    assert client.post(PATH, json=signed).status_code == 401
    assert all("INSERT" not in str(c.args[0]) for c in db.execute.await_args_list)
