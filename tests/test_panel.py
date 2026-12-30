from collections.abc import Iterator
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

from app.access import AccessPolicy, Permission
from app.appearance import Appearance
from app.auth import Session
from app.main import app
from app.shop import ConflictError, Snapshot, _apply


@pytest.fixture
def snapshot() -> Snapshot:
    return Snapshot(10, AccessPolicy(101, 202), "هما", Appearance(), "مالک", "مدیر")


@pytest.fixture
def browser(
    monkeypatch: pytest.MonkeyPatch, snapshot: Snapshot
) -> Iterator[TestClient]:
    for key, value in {
        "ENVIRONMENT": "test",
        "DB_PASSWORD": "dummy" * 6,
        "REDIS_PASSWORD": "dummy" * 6,
        "OWNER_ID": "101",
        "MANAGER_ID": "202",
        "BOT_USERNAME": "demo_shop_bot",
        "OWNER_USERNAME": "",
        "MANAGER_USERNAME": "",
        "OWNER_HASH": "",
        "MANAGER_HASH": "",
    }.items():
        monkeypatch.setenv("SHOP_" + key, value)
    monkeypatch.setattr("app.sales_mode.require_running", AsyncMock())
    with TestClient(app) as client:
        monkeypatch.setattr(
            app.state.shop, "snapshot", AsyncMock(return_value=snapshot)
        )
        yield client


def test_anonymous_and_invalid_login(browser: TestClient) -> None:
    assert browser.get("/api/session").status_code == 503
    credential = "invalid-private-sample"
    result = browser.post(
        "/api/login", json={"username": "x", "password": credential, "role": "owner"}
    )
    assert result.status_code == 422
    assert credential not in result.text
    assert result.headers["cache-control"] == "no-store"
    assert browser.post("/api/settings", content=b"x" * 8200).status_code == 413


def test_manager_cannot_see_owner_data(
    browser: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    session = AsyncMock(return_value=Session(202, "demo"))
    monkeypatch.setattr(app.state.auth, "session", session)
    info = browser.get("/api/session").json()
    assert info["role"] == "manager" and info["manager"] is None
    assert (
        not info["permissions"] and not info["bot_url"] and info["appearance"] is None
    )
    session.return_value = Session(101, "demo")
    info = browser.get("/api/session").json()
    assert info["manager"] == {"name": "مدیر", "grants": []}
    assert info["bot_url"] == "https://t.me/demo_shop_bot?start=appearance"
    assert info["appearance"]["buttons"]["services"]["color"] == "primary"
    session.return_value = Session(303, "demo")
    assert browser.get("/api/session").status_code == 403


def test_settings_failure_responses(
    browser: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        app.state.auth, "session", AsyncMock(return_value=Session(202, "demo"))
    )
    save = AsyncMock(side_effect=[PermissionError, ConflictError, ValueError])
    monkeypatch.setattr(app.state.shop, "change_name", save)
    body = {"revision": 10, "shop_name": "هما پلاس", "reason": "تغییر نام"}
    for status in [403, 409, 422]:
        assert browser.post("/api/settings", json=body).status_code == status
    invalid: list[dict[str, object]] = [
        {"actor_id": 101},
        {"revision": True},
        {"reason": "a" * 161},
    ]
    for tamper in invalid:
        assert browser.post("/api/settings", json={**body, **tamper}).status_code == 422
    assert save.await_count == 3
    save.assert_awaited_with(202, 10, "هما پلاس", "تغییر نام")


def test_coupled_grants(snapshot: Snapshot) -> None:
    for grant in (Permission.MANAGE_ACCESS, Permission.EDIT_SETTINGS):
        with pytest.raises(ValueError):
            _apply(snapshot, Permission.MANAGE_ACCESS, frozenset({grant}))
    valid = frozenset({Permission.EDIT_SETTINGS, Permission.VIEW_SETTINGS})
    changed, kind, before, after = _apply(snapshot, Permission.MANAGE_ACCESS, valid)
    assert kind == "access" and before != after and changed.policy.grants == valid
    assert snapshot.policy.grants == frozenset()
    assert changed.revision == 11


@pytest.mark.parametrize(
    "name", ["", "الف\x00", "نام\u202e", "هـ" * 21, "  آ ", "هما", "\u200c\u200c"]
)
def test_reject_bad_or_unchanged_name(snapshot: Snapshot, name: str) -> None:
    with pytest.raises(ValueError):
        _apply(snapshot, Permission.EDIT_SETTINGS, name)


def test_appearance_revalidated_and_audited(snapshot: Snapshot) -> None:
    draft = snapshot.appearance.model_copy(deep=True)
    guide = draft.buttons["guide"]
    guide.row = 0
    with pytest.raises(ValueError):
        _apply(snapshot, Permission.MANAGE_APPEARANCE, draft)
    guide.row = 4
    guide.title = "راهنمای فروشگاه"
    guide.color = "primary"
    new, kind, before, after = _apply(snapshot, Permission.MANAGE_APPEARANCE, draft)
    assert kind == "appearance" and "پیش‌فرض" in before and "آبی" in after
    assert "راهنمای فروشگاه" in after
    assert new.revision == snapshot.revision + 1


def test_sales_scope_only_for_same_owner(
    browser: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    session = AsyncMock(return_value=Session(101, "first"))
    monkeypatch.setattr(app.state.auth, "session", session)
    monkeypatch.setattr(app.state, "data_key", SecretStr("d" * 64))
    first = browser.get("/api/session").json()
    assert first["sales_admin"] and not first["services_trial"]
    monkeypatch.setattr(app.state.shop, "trial_owner_id", 101)
    scope = browser.get("/api/session").json()["sales_scope"]
    assert scope and scope != "d" * 64 and scope == first["sales_scope"]
    session.return_value = Session(101, "second")
    assert browser.get("/api/session").json()["sales_scope"] == scope
    session.return_value = Session(202, "second")
    assert browser.get("/api/session").json()["sales_scope"] is None
