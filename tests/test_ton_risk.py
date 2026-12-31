"""نسخه‌بندی حدود استعلام از مسیر واقعی احراز پنل با پایگاه ساختگی."""

import asyncio
import json
from decimal import Decimal
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy.ext.asyncio import AsyncConnection
from starlette.datastructures import State
from test_ton_api import MANAGER, NOW, OWNER, PROOF, browser

from app import omniston, swapwallet
from app.access import AccessPolicy, Permission
from app.main import app
from app.owner_proof import OwnerProof
from app.shop import Shop
from app.ton_reference import Limits
from app.ton_risk import reference_for

_PATH = "/api/ton/risk"
_DEFAULT = {
    "max_age_ms": "5000",
    "skew_ms": "1000",
    "timeout_ms": "3000",
    "spread_bps": "50",
    "jump_bps": "200",
    "slippage_pips": "5000",
}
_VALUE = {
    "max_age_ms": "4500",
    "skew_ms": "750",
    "timeout_ms": "2400",
    "spread_bps": "48",
    "jump_bps": "180",
    "slippage_pips": "4500",
}
_BODY = {
    "proof": PROOF,
    "revision": "0",
    "confirmed": True,
    "reason": " بررسی ",
    "value": _VALUE,
}


class Data:
    def __init__(self, patch: pytest.MonkeyPatch):
        self.shop = MagicMock(spec=Shop)
        self.shop.trial_owner_id = OWNER
        self.shop.lock_policy.return_value = AccessPolicy(
            OWNER,
            MANAGER,
            frozenset(
                {
                    Permission.VIEW_SETTINGS,
                    Permission.EDIT_SETTINGS,
                    Permission.VIEW_HISTORY,
                }
            ),
        )
        self.shop.engine = MagicMock()
        self.conn = AsyncMock(spec=AsyncConnection)
        self.shop.engine.begin.return_value.__aenter__.return_value = self.conn
        self.conn.execute.side_effect = self.execute
        self.history: list[SimpleNamespace] = []
        self.requests = MagicMock(side_effect=AssertionError("unexpected network"))
        patch.setattr(
            app,
            "state",
            State({"shop": self.shop, "owner_proof": AsyncMock(spec=OwnerProof)}),
        )
        patch.setattr(omniston, "_Direct", self.requests)
        patch.setattr(swapwallet, "fetch_usdt_toman", self.requests)

    async def execute(
        self, query: object, values: dict[str, Any] | None = None
    ) -> object:
        statement = str(query)
        if "pg_advisory" in statement:
            return None
        assert values
        if "INSERT" in statement:
            assert values["actor"] == OWNER
            self.history.insert(
                0,
                SimpleNamespace(
                    revision=values["revision"],
                    value=json.loads(values["value"]),
                    reason=values["reason"],
                    at=NOW,
                ),
            )
            result = MagicMock()
            result.scalar_one.return_value = NOW
            return result
        assert "ORDER BY revision DESC" in statement
        return self.history[: values["size"]]


@pytest.fixture
def data(monkeypatch: pytest.MonkeyPatch) -> Data:
    return Data(monkeypatch)


def test_risk_defaults_and_owner_cas_history(data: Data) -> None:
    client = browser()
    current = client.get(_PATH)
    assert current.status_code == 200 and current.headers["cache-control"] == "no-store"
    assert current.json() == {"revision": "0", "value": _DEFAULT, "history": []}
    assert "pg_advisory_xact_lock_shared(" in str(
        data.conn.execute.await_args_list[0].args[0]
    )
    changed = client.post(_PATH, json=_BODY)
    assert changed.status_code == 200
    assert changed.json() == {
        "revision": "1",
        "value": _VALUE,
        "history": [
            {"revision": "1", "value": _VALUE, "reason": "بررسی", "at": NOW.isoformat()}
        ],
    }
    assert "pg_advisory_xact_lock(" in str(data.conn.execute.await_args_list[2].args[0])
    assert client.get(_PATH).json() == changed.json()
    assert client.post(_PATH, json=_BODY).status_code == 409
    assert client.post(_PATH, json={**_BODY, "revision": "1"}).status_code == 422
    assert len(data.history) == 1
    data.requests.assert_not_called()


def test_reference_uses_approved_snapshot_without_contacting_market(data: Data) -> None:
    assert browser().post(_PATH, json=_BODY).status_code == 200
    result = asyncio.run(
        reference_for(data.shop, OWNER, sandbox=True, previous=(1, Decimal(200000)))
    )
    assert result._omni == omniston.Omniston(
        sandbox=True, timeout_ms=2400, max_age_ms=4500, slippage_pips=4500
    )
    assert result._limits == Limits(
        timeout_ms=2400, max_age_ms=4500, skew_ms=750, spread_bps=48, jump_bps=180
    )
    assert result.previous == (1, Decimal(200000))
    data.requests.assert_not_called()
    with pytest.raises(PermissionError):
        asyncio.run(reference_for(data.shop, MANAGER))
    data.history[0].value["skew_ms"] = 2000
    with pytest.raises(ValueError):
        asyncio.run(reference_for(data.shop, OWNER))


def test_no_delegation_production_or_forged_session(data: Data) -> None:
    for actor, trial in [(MANAGER, OWNER), (MANAGER, MANAGER), (OWNER, 0)]:
        data.shop.trial_owner_id = trial
        client = browser(actor)
        assert client.get(_PATH).status_code == 403
        assert client.post(_PATH, json=_BODY).status_code == 403
    data.shop.trial_owner_id = OWNER
    client = browser()
    for headers in ({"Origin": "https://invalid.example"}, {"X-CSRF-Token": "bad"}):
        assert client.post(_PATH, json=_BODY, headers=headers).status_code == 403
    client.cookies.clear()
    assert client.get(_PATH).status_code == 401
    assert not data.history and not data.requests.called


@pytest.mark.parametrize(
    "invalid",
    [
        {"revision": 0},
        {"revision": "01"},
        {"revision": str(2**63)},
        {"revision": True},
        {"reason": " "},
        {"reason": "x" * 161},
        {"confirmed": False},
        {"confirmed": "true"},
        {"value": {}},
        {"value": {**_VALUE, "extra": "1"}},
        {"value": {**_VALUE, "timeout_ms": 3000}},
        {"value": {**_VALUE, "jump_bps": "۰۱"}},
        {"value": {**_VALUE, "skew_ms": "0"}},
        {"value": {**_VALUE, "slippage_pips": "1.0"}},
        {"value": {**_VALUE, "max_age_ms": True}},
        {"actor": OWNER},
        {"wallet": "private"},
        *[{"value": {**_VALUE, k: str(int(v) + 1)}} for k, v in _DEFAULT.items()],
    ],
)
def test_closed_contract_and_caps(data: Data, invalid: dict[str, object]) -> None:
    response = browser().post(_PATH, json={**_BODY, **invalid})
    assert response.status_code == 422
    assert "private" not in response.text and not data.history
    data.requests.assert_not_called()


def test_latest_ten_changes_and_large_revision(data: Data) -> None:
    previous = 2**53 + 1
    data.history = [
        SimpleNamespace(
            revision=previous - i,
            value={k: int(v) for k, v in _DEFAULT.items()},
            at=NOW,
            reason="آزمون",
        )
        for i in range(12)
    ]
    client = browser()
    assert client.get(_PATH).json()["revision"] == str(previous)
    result = client.post(_PATH, json={**_BODY, "revision": str(previous)})
    assert result.status_code == 200
    assert [r["revision"] for r in result.json()["history"]] == [
        str(previous + 1 - i) for i in range(10)
    ]
    assert result.json() == client.get(_PATH).json()
