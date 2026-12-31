"""مرز احراز مجدد و استعلام در API عمومی پنل."""

from collections.abc import Mapping
from fractions import Fraction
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
from app.fragment_policy import DEFAULT_DIRECT, Direct, Draft, Version
from app.main import app
from app.shop import Shop
from app.ton_api import _wire
from app.ton_notices import Notice, render


@pytest.fixture
def panel(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    shop = MagicMock(spec=Shop)
    shop.trial_owner_id = OWNER
    monkeypatch.setattr(fragment_api, "_scope", AsyncMock(return_value=(True, 1)))
    shop.engine = MagicMock()
    db = shop.engine.begin.return_value.__aenter__.return_value
    # scalar is awaited. SQLAlchemy's Result.one() is synchronous after execute().
    db.scalar = AsyncMock(return_value=False)
    state = MagicMock()
    state.one.return_value = ("test", 1, None, [], False)
    db.execute = AsyncMock(return_value=state)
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
        "sales_revision": 1,
        "action": "configure",
        "section": "drift",
        "value": {"drift_bps": "0"},
        "change_id": str(uuid4()),
        "reason": "بررسی شد",
        "revision": "0",
        "confirmed": True,
    }
    url = "/api/sales/"
    client = browser()
    assert client.post(url + "change", json=payload).status_code == 422
    assert client.post(url + "challenge", json=payload).status_code == 200
    asked = panel.begin.await_args.args[1]
    assert asked["change"]["change_id"] == payload["change_id"]
    assert asked["change"]["section"] == "drift"
    assert asked["change"]["value"] == {"drift_bps": 0}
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
    db = app.state.shop.engine.begin.return_value.__aenter__.return_value
    db.scalar.assert_awaited_once()
    assert db.scalar.await_args.args[1]["key"] == key
    db.scalar.return_value = None
    assert client.post(url + "status", json={"order_id": str(key)}).status_code == 403
    worker.status.assert_awaited_once_with(key)
    manager = browser(MANAGER)
    for route, data in (
        ("change", body),
        ("challenge", payload),
        ("stop", {}),
        ("status", {"order_id": str(key)}),
    ):
        assert manager.post(url + route, json=data).status_code == 403


def test_direct_price_only_rounds_once_and_preserves_independent_rows() -> None:
    rules = Draft.model_validate({}).direct
    assert rules == DEFAULT_DIRECT
    assert rules.refresh_minutes == 5 and not rules.reserve_nano and not rules.low_nano
    assert rules.price("stars", 50, Fraction(220_000)) == 231_100
    assert rules.price("stars", 1000, Fraction(1_000_000)) == 1_035_000
    assert rules.price("stars", 50, Fraction(440_001, 2)) == 231_101
    assert rules.price("stars", 50, Fraction(1_000_001)) == 1_035_002
    assert [rules.price("premium", n, Fraction(100_000)) for n in (3, 6, 12)] == [
        130_500,
        140_500,
        150_500,
    ]
    assert [rules.price("premium", n, Fraction(2_000_000)) for n in (3, 6, 12)] == [
        2_090_000,
        2_080_000,
        2_070_000,
    ]
    changed = rules.model_dump()
    changed["stars"]["buffer_bps"] = 0
    changed["premium_6"]["profit_bps"] = 275
    edited = Direct.model_validate(changed)
    assert edited.price("stars", 50, Fraction(220_000)) == 230_000
    assert edited.price("premium", 6, Fraction(2_000_000)) == 2_065_000
    assert edited.premium_3 == rules.premium_3 and edited.premium_12 == rules.premium_12
    for kind, amount, cost in (
        ("premium", 5, 1),
        ("giveaway_stars", 100, 1),
        ("stars", 49, 1),
        ("stars", 50, 0),
        ("stars", 50, 2**63 - 1),
    ):
        with pytest.raises(ValueError):
            edited.price(kind, amount, Fraction(cost))


def test_direct_settings_bound_to_owner_and_complete_section(panel: AsyncMock) -> None:
    value = _wire(DEFAULT_DIRECT.model_dump())
    payload = {
        "action": "configure",
        "revision": "0",
        "trial": True,
        "sales_revision": "1",
        "reason": "قیمت مستقیم",
        "confirmed": True,
        "section": "direct",
        "change_id": str(uuid4()),
        "value": value,
    }
    url = "/api/sales/challenge"
    assert browser(MANAGER).post(url, json=payload).status_code == 403
    client = browser()
    assert client.post(url, json=payload).status_code == 200
    assert (
        panel.begin.await_args.args[1]["change"]["value"] == DEFAULT_DIRECT.model_dump()
    )
    assert client.post("/api/sales/change", json=payload).status_code == 422
    for invalid in (
        {"stars": {"profit_bps": 300}},
        {"premium_6": {**DEFAULT_DIRECT.premium_6.model_dump(), "buffer_bps": False}},
        {"stars": {**DEFAULT_DIRECT.stars.model_dump(), "profit_bps": 10001}},
        {"premium_3": {**DEFAULT_DIRECT.premium_3.model_dump(), "floor_toman": -1}},
        {"refresh_minutes": 0},
        {"refresh_minutes": 1441},
        {"reserve_nano": 2**63},
        {"low_nano": -1},
        {"quote_seconds": 120},
    ):
        response = client.post(url, json={**payload, "value": {**value, **invalid}})
        assert response.status_code == 422
    assert panel.begin.await_count == 1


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


def test_no_resume_or_unscoped_write(panel: AsyncMock) -> None:
    client = browser()
    url = "/api/sales/challenge"
    base = {"revision": "0", "reason": "آزمون", "confirmed": True}
    assert client.post(url, json={**base, "action": "resume"}).status_code == 409
    patch = {
        **base,
        "action": "configure",
        "section": "drift",
        "change_id": str(uuid4()),
        "value": {"drift_bps": "0"},
    }
    for k in ("section", "change_id", "value", "reason"):
        assert (
            client.post(
                url, json={name: v for name, v in patch.items() if name != k}
            ).status_code
            == 422
        )
    for invalid in (
        {"action": "resume"},
        {"section": "limits"},
        {"reason": "  "},
        {"value": {"drift_bps": 1, "failures": 2}},
        {"value": {"drift_bps": False}},
        {"value": {"drift_bps": 10001}},
        {"change_id": "0" * 32},
    ):
        assert client.post(url, json={**patch, **invalid}).status_code == 422
    panel.begin.assert_not_awaited()


@pytest.mark.parametrize("name", ["order_nano", "minute_nano", "hour_nano", "day_nano"])
def test_hard_cap_not_zero(name: str) -> None:
    caps = {
        "order_nano": "1000000000",
        "auto_nano": "100000000",
        "minute_nano": "2000000000",
        "hour_nano": "3000000000",
        "day_nano": "4000000000",
    }
    patch = {
        "revision": "0",
        "action": "configure",
        "section": "limits",
        "value": caps,
        "confirmed": True,
        "change_id": uuid4(),
        "reason": "تنظیم سقف",
    }
    assert Change.model_validate(patch).value
    for bad in (
        {name: "0"},
        {"auto_nano": "1000000001"},
        {"hour_nano": "1"},
        {name: "9223372036854775808"},
    ):
        with pytest.raises(ValidationError):
            Change.model_validate({**patch, "value": {**caps, **bad}})


@pytest.mark.parametrize(
    ("kind", "lo", "hi"),
    [
        ("stars", 49, 500),
        ("premium", 4, 5),
        ("giveaway_stars", 1, 10001),
        ("giveaway_premium", 1, 24001),
    ],
)
def test_activation_validates_only_selected_product(
    kind: str, lo: int, hi: int
) -> None:
    item = {
        "min_units": lo,
        "max_units": hi,
        "enabled": False,
        "quote_seconds": 60,
        "max_fee_toman": 0,
        "min_profit_toman": 0,
        "markup_toman": 100,
        "markup_bps": 0,
    }
    patch = {
        "revision": "0",
        "action": "configure",
        "section": kind,
        "confirmed": True,
        "change_id": uuid4(),
        "reason": "تمرین",
        "value": item,
    }
    assert Change.model_validate(patch).value
    with pytest.raises(ValidationError):
        Change.model_validate({**patch, "value": {**item, "enabled": True}})
