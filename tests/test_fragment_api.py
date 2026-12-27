"""مرز احراز مجدد و استعلام در API عمومی پنل."""

from collections.abc import Mapping
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from fastapi import HTTPException
from pydantic import SecretStr, ValidationError
from starlette.datastructures import State
from test_ton_api import MANAGER, OWNER, browser

from app import fragment_api
from app.access import AccessPolicy
from app.appearance import Appearance
from app.fragment_api import Change
from app.fragment_policy import Version
from app.main import app
from app.shop import Shop
from app.ton_notices import Notice, render


@pytest.fixture
def panel(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    shop = MagicMock(spec=Shop)
    shop.trial_owner_id = OWNER
    shop.engine = MagicMock()
    shop.lock_policy.return_value = AccessPolicy(OWNER, MANAGER)
    service = AsyncMock()
    service.begin.return_value = {
        "challenge": "x" * 43,
        "fallback": True,
        "expires_in": 90,
    }
    monkeypatch.setattr(
        app,
        "state",
        State({"shop": shop, "owner_proof": service, "data_key": SecretStr("a" * 64)}),
    )
    monkeypatch.setattr(fragment_api, "current", AsyncMock(return_value=Version()))
    monkeypatch.setattr(fragment_api, "report", AsyncMock(return_value={"trial": True}))
    monkeypatch.setattr(fragment_api, "commit", AsyncMock())
    monkeypatch.setattr(fragment_api, "save", AsyncMock())
    return service


def test_bound(panel: AsyncMock, monkeypatch: pytest.MonkeyPatch) -> None:
    payload = {
        "action": "resume",
        "reason": "بررسی شد",
        "revision": "0",
        "confirmed": True,
    }
    url = "/api/sales/"
    client = browser()
    assert client.post(url + "change", json=payload).status_code == 422
    assert client.post(url + "challenge", json=payload).status_code == 200
    asked = panel.begin.await_args.args[1]
    body = {
        **payload,
        "proof": {"challenge": "x" * 43, "code": "123456", "password": "fixture"},
    }
    panel.verify.side_effect = HTTPException(403, "denied")
    assert client.post(url + "change", json=body).status_code == 403
    assert client.post(url + "stop", json={}).status_code == 200
    assert panel.verify.await_count == 1
    panel.verify.side_effect = None
    assert client.post(url + "change", json=body).status_code == 200
    assert asked == panel.verify.await_args.args[1]
    assert "fixture" not in str(asked)
    assert (
        client.post(url + "challenge", json={**payload, "revision": "2"}).status_code
        == 409
    )
    assert (
        client.post(
            url + "change", json=body, headers={"X-CSRF-Token": "wrong"}
        ).status_code
        == 403
    )
    assert (
        client.post(
            url + "stop", json={}, headers={"Origin": "https://other.invalid"}
        ).status_code
        == 403
    )
    worker = MagicMock()
    worker.status = AsyncMock()
    monkeypatch.setattr(fragment_api, "_worker", lambda request: worker)
    key = uuid4()
    assert client.post(url + "status", json={"order_id": str(key)}).status_code == 200
    worker.status.assert_awaited_once_with(key)
    worker.process.assert_not_called()
    manager = browser(MANAGER)
    for route, data in (
        ("change", body),
        ("challenge", payload),
        ("stop", {}),
        ("status", {"order_id": str(key)}),
    ):
        assert manager.post(url + route, json=data).status_code == 403


def test_only_scoped_intent() -> None:
    extra: Mapping[str, object]
    for extra in (
        {"order_id": str(uuid4())},
        {"supply": {}},
        {"proof": {}},
        {"unexpected": True},
    ):
        with pytest.raises(ValidationError):
            Change.model_validate(
                {
                    "action": "resume",
                    "revision": "0",
                    "confirmed": True,
                    "reason": "آزمون",
                    **extra,
                }
            )


def test_rich_alert() -> None:
    key = str(uuid4())
    for reason in ("security", "limit", "failures", "wait", "review"):
        notice = Notice(
            "example",
            "fragment",
            key,
            10000000,
            150000,
            "giveaway_stars",
            "unknown",
            "transfer",
            reason,
        )
        v = render(Appearance(), notice, "https://panel.example/admin/")
        assert key in v.text
        assert [row[0].url for row in v.keys] == [
            "https://panel.example/admin/#sales/" + key + suffix
            for suffix in ("", "/status")
        ]
