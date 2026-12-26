import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy.ext.asyncio import AsyncConnection

from app.access import AccessPolicy, Permission, Role
from app.shop import ConflictError, Shop
from app.ton_pricing import Pricing
from app.ton_settings import (
    TonSettings,
    Versioned,
    change_settings,
    settings_for,
    settings_history,
    trial_defaults,
)

OWNER, MANAGER = 111, 222
GRANTS = frozenset({Permission.VIEW_SETTINGS, Permission.EDIT_SETTINGS})
PRICE = Pricing(
    min_nano=1,
    max_nano=10**9,
    markup_bps=500,
    max_fee_toman=100,
    min_profit_toman=5,
    quote_seconds=90,
    max_age_seconds=300,
)
ACTIVE = TonSettings(
    pricing=PRICE,
    sale_enabled=True,
    deposit_enabled=True,
    deposit_seconds=900,
    deposit_min_nano=1,
    deposit_max_nano=10**9,
)


def service(
    current: TonSettings | None = None,
    grants: frozenset[Permission] = GRANTS,
    *,
    trial: bool = True,
) -> tuple[MagicMock, AsyncMock]:
    shop = MagicMock(spec=Shop)
    shop.lock_policy.return_value = AccessPolicy(OWNER, MANAGER, grants)
    shop.trial_owner_id = OWNER if trial else 0
    db = AsyncMock(spec=AsyncConnection)
    shop.engine = MagicMock()
    shop.engine.begin.return_value.__aenter__.return_value = db
    result = MagicMock()
    result.one_or_none.return_value = (
        SimpleNamespace(revision=1, value=current.model_dump()) if current else None
    )
    db.execute.return_value = result
    return shop, db


@pytest.mark.parametrize(
    "data",
    [
        {"sale_enabled": True},
        {"deposit_enabled": True},
        {"deposit_enabled": True, "pricing": PRICE},
        {
            "pricing": PRICE,
            "deposit_enabled": True,
            "deposit_min_nano": 1,
            "deposit_max_nano": 2,
            "deposit_seconds": None,
        },
        {"deposit_seconds": 0},
        {"deposit_min_nano": 0},
        {"deposit_min_nano": 2, "deposit_max_nano": 1},
        {"reserve_nano": 0.5},
        {"reserve_nano": -1},
        {"reserve_nano": 2**63},
        {"low_stock_nano": True},
        {"sale_enabled": "false"},
        {"production": True},
        {"api_key": "synthetic"},
    ],
)
def test_invalid_settings(data: dict[str, object]) -> None:
    with pytest.raises(ValueError):
        TonSettings.model_validate(data)


def test_default_off_shared_lock_and_confirmed_owner_write() -> None:
    shop, db = service()
    initial = asyncio.run(settings_for(shop, MANAGER))
    assert initial == Versioned(0, TonSettings())
    assert initial.value.deposit_seconds == 600
    assert not initial.value.sale_enabled and not initial.value.deposit_enabled
    assert "pg_advisory_xact_lock_shared" in str(db.execute.await_args_list[0].args[0])
    updated = asyncio.run(
        change_settings(shop, OWNER, 0, ACTIVE, " آزمایش ", confirmed=True)
    )
    assert updated == Versioned(1, ACTIVE)
    assert "pg_advisory_xact_lock(" in str(db.execute.await_args_list[2].args[0])
    assert "INSERT INTO shop.ton_settings" in str(db.execute.await_args.args[0])
    saved = db.execute.await_args.args[1]
    assert saved["actor"] == OWNER and saved["revision"] == 1
    assert saved["actor_role"] == "owner"
    assert saved["reason"] == "آزمایش"
    assert TonSettings.model_validate_json(saved["value"]) == ACTIVE


def test_trial_defaults_are_inactive_until_the_owner_confirms_a_version() -> None:
    value = trial_defaults()
    assert value == TonSettings(
        pricing=Pricing(
            min_nano=100_000_000,
            max_nano=150_000_000_000,
            markup_bps=500,
            markup_toman=0,
            max_fee_toman=1_000,
            min_profit_toman=1_000,
            quote_seconds=180,
            max_age_seconds=300,
            refresh_minutes=5,
        ),
        sale_enabled=False,
        deposit_enabled=False,
        reserve_nano=100_000_000,
        low_stock_nano=500_000_000,
        deposit_min_nano=100_000_000,
        deposit_max_nano=2_000_000_000,
        deposit_seconds=600,
    )
    shop, db = service()
    assert asyncio.run(settings_for(shop, OWNER)) == Versioned(0, TonSettings())
    with pytest.raises(PermissionError):
        asyncio.run(change_settings(shop, MANAGER, 0, value, "تنظیمات", confirmed=True))
    assert all("INSERT" not in str(call.args[0]) for call in db.execute.await_args_list)
    assert asyncio.run(
        change_settings(shop, OWNER, 0, value, "اولین نسخه", confirmed=True)
    ) == Versioned(1, value)


def test_trial_confirmation_reason_staleness_and_revalidation() -> None:
    shop, db = service(trial=False)
    with pytest.raises(PermissionError):
        asyncio.run(change_settings(shop, OWNER, 0, ACTIVE, "آزمون", confirmed=True))
    shop, db = service(ACTIVE)
    changed = ACTIVE.model_copy(update={"sale_enabled": False})
    with pytest.raises(ConflictError):
        asyncio.run(change_settings(shop, OWNER, 0, changed, "آزمون", confirmed=True))
    for reason, confirmed in [
        ("آزمون", False),
        (" ", True),
        ("x" * 161, True),
        ("a\x00", True),
    ]:
        with pytest.raises(ValueError):
            asyncio.run(
                change_settings(shop, OWNER, 1, changed, reason, confirmed=confirmed)
            )
    for invalid in (ACTIVE, changed.model_copy(update={"deposit_seconds": 0})):
        with pytest.raises(ValueError):
            asyncio.run(
                change_settings(shop, OWNER, 1, invalid, "آزمون", confirmed=True)
            )
    assert all("INSERT" not in str(call.args[0]) for call in db.execute.await_args_list)


def test_manager_can_only_change_refresh_interval_with_both_grants() -> None:
    faster = ACTIVE.model_copy(
        update={"pricing": PRICE.model_copy(update={"refresh_minutes": 2})}
    )
    shop, db = service(ACTIVE)
    assert asyncio.run(
        change_settings(shop, MANAGER, 1, faster, "آزمون", confirmed=True)
    ) == Versioned(2, faster)
    assert db.execute.await_args.args[1]["actor_role"] == "manager"
    for value in (
        faster.model_copy(update={"reserve_nano": 1}),
        faster.model_copy(
            update={"pricing": PRICE.model_copy(update={"max_fee_toman": 101})}
        ),
        TonSettings(),
    ):
        with pytest.raises(PermissionError):
            asyncio.run(
                change_settings(shop, MANAGER, 1, value, "آزمون", confirmed=True)
            )
    for grant in GRANTS:
        shop.lock_policy.return_value = AccessPolicy(OWNER, MANAGER, frozenset({grant}))
        with pytest.raises(PermissionError):
            asyncio.run(
                change_settings(shop, MANAGER, 1, faster, "آزمون", confirmed=True)
            )
    with pytest.raises(PermissionError):
        asyncio.run(settings_for(shop, 333))
    assert (
        sum("INSERT" in str(call.args[0]) for call in db.execute.await_args_list) == 1
    )


def test_history_requires_current_grants_and_excludes_identifiers() -> None:
    shop, db = service(ACTIVE)
    with pytest.raises(PermissionError):
        asyncio.run(settings_history(shop, MANAGER))
    with pytest.raises(ValueError):
        asyncio.run(settings_history(shop, OWNER, size=100))
    shop.lock_policy.return_value = AccessPolicy(
        OWNER, MANAGER, GRANTS | {Permission.VIEW_HISTORY}
    )
    row = SimpleNamespace(
        revision=1,
        at=datetime(2026, 1, 1, tzinfo=UTC),
        actor_id=OWNER,
        actor_role="owner",
        by_self=False,
        reason="آزمایشی",
        previous=None,
        value=ACTIVE.model_dump(),
    )
    db.execute.return_value = [row]
    changes = asyncio.run(settings_history(shop, MANAGER, page=2, size=3))
    assert db.execute.await_args.args[1]["offset"] == 3
    assert changes[0].previous == TonSettings()
    assert changes[0].current == ACTIVE
    assert changes[0].actor_role is Role.OWNER
    assert not changes[0].by_self and not hasattr(changes[0], "actor_id")
