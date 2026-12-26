"""نسخه‌های سیاست آزمایشی TON. کلیدها و مقصد کیف پول در این جدول جایی ندارند."""

from dataclasses import dataclass
from datetime import datetime
from typing import Self

from pydantic import ConfigDict, model_validator
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from app.access import Permission, Role
from app.rules import RuleModel
from app.shop import ConflictError, Shop, _clean
from app.ton_pricing import NANO, Nonnegative, Positive, Pricing, Seconds


class TonSettings(RuleModel):
    model_config = ConfigDict(revalidate_instances="always")

    pricing: Pricing | None = None
    sale_enabled: bool = False
    deposit_enabled: bool = False
    reserve_nano: Nonnegative = 0
    low_stock_nano: Nonnegative = 0
    deposit_seconds: Seconds | None = 600
    deposit_min_nano: Positive | None = None
    deposit_max_nano: Positive | None = None

    @model_validator(mode="after")
    def validate_limits(self) -> Self:
        if (self.sale_enabled or self.deposit_enabled) and self.pricing is None:
            raise ValueError("Pricing required")
        low, high = self.deposit_min_nano, self.deposit_max_nano
        if low is not None and high is not None and low > high:
            raise ValueError("Invalid deposit limits")
        if self.deposit_enabled and (
            low is None or high is None or self.deposit_seconds is None
        ):
            raise ValueError("Deposit limits and deadline required")
        return self


def trial_defaults() -> TonSettings:
    """پیش‌نویس آزمایش مالک. تا ثبت نسخه، موتور همان تنظیمات خاموش را می‌خواند."""
    return TonSettings(
        pricing=Pricing(
            min_nano=NANO // 10,
            max_nano=150 * NANO,
            markup_bps=500,
            min_profit_toman=1_000,
            max_fee_toman=1_000,
            quote_seconds=180,
            max_age_seconds=300,
            refresh_minutes=5,
        ),
        reserve_nano=NANO // 10,
        low_stock_nano=NANO // 2,
        deposit_min_nano=NANO // 10,
        deposit_max_nano=2 * NANO,
        deposit_seconds=600,
    )


@dataclass(frozen=True)
class Versioned:
    revision: int
    value: TonSettings


async def _load(db: AsyncConnection, *, write: bool) -> Versioned:
    # Lock the logical singleton even when there is no first revision.
    # This two-integer key is separate from the bigint transfer locks.
    await db.execute(
        text("SELECT pg_advisory_xact_lock(hashtext('shop.ton_settings'),1)")
        if write
        else text(
            "SELECT pg_advisory_xact_lock_shared(hashtext('shop.ton_settings'),1)"
        )
    )
    row = (
        await db.execute(
            text(
                "SELECT revision,value FROM shop.ton_settings ORDER BY revision DESC LIMIT 1"
            )
        )
    ).one_or_none()
    if row is None:
        return Versioned(0, TonSettings())
    return Versioned(row.revision, TonSettings.model_validate(row.value))


async def load_settings(db: AsyncConnection) -> Versioned:
    """این خواندن در تراکنش جاری تا پایان عملیات مالی معتبر می‌ماند."""
    return await _load(db, write=False)


async def settings_for(shop: Shop, actor: int) -> Versioned:
    async with shop.engine.begin() as db:
        (await shop.lock_policy(db)).require(actor, Permission.VIEW_SETTINGS)
        return await load_settings(db)


async def change_settings(
    shop: Shop,
    actor: int,
    revision: int,
    value: TonSettings,
    reason: str,
    *,
    confirmed: bool,
) -> Versioned:
    if confirmed is not True or type(revision) is not int or revision < 0:
        raise ValueError("Version and explicit confirmation required")
    reason = _clean(reason, 1, 160)
    value = TonSettings.model_validate(value)
    async with shop.engine.begin() as db:
        access = await shop.lock_policy(db)
        access.require(actor, Permission.VIEW_SETTINGS)
        access.require(actor, Permission.EDIT_SETTINGS)
        current = await _load(db, write=True)
        if revision != current.revision:
            raise ConflictError
        if current.value == value:
            raise ValueError("Unchanged TON settings")
        # Only a change confined to the polling interval can be delegated.
        role = access.role_for(actor)
        if role is not Role.OWNER and current.value.model_dump(
            exclude={"pricing": {"refresh_minutes"}}
        ) != value.model_dump(exclude={"pricing": {"refresh_minutes"}}):
            raise PermissionError
        if (value.sale_enabled or value.deposit_enabled) and (
            shop.trial_owner_id != access.owner_id
        ):
            raise PermissionError("Trial environment required")
        updated = Versioned(revision + 1, value)
        await db.execute(
            text("""
                INSERT INTO shop.ton_settings(revision,actor_id,actor_role,reason,value)
                VALUES (:revision,:actor,:actor_role,:reason,CAST(:value AS jsonb))
            """),
            {
                "revision": updated.revision,
                "actor": actor,
                "actor_role": role.value,
                "reason": reason,
                "value": value.model_dump_json(),
            },
        )
        return updated


@dataclass(frozen=True)
class SettingsChange:
    revision: int
    at: datetime
    actor_role: Role
    by_self: bool
    reason: str
    previous: TonSettings
    current: TonSettings


async def settings_history(
    shop: Shop, actor: int, *, page: int = 1, size: int = 10
) -> list[SettingsChange]:
    if not 1 <= page <= 1_000_000 or not 1 <= size <= 30:
        raise ValueError("Invalid page")
    async with shop.engine.begin() as db:
        access = await shop.lock_policy(db)
        access.require(actor, Permission.VIEW_SETTINGS)
        access.require(actor, Permission.VIEW_HISTORY)
        rows = await db.execute(
            text("""
                SELECT c.revision,c.at,c.actor_role,c.actor_id=:actor AS by_self,c.reason,
                       p.value AS previous,c.value
                FROM shop.ton_settings c
                LEFT JOIN shop.ton_settings p ON p.revision=c.revision-1
                ORDER BY c.revision DESC LIMIT :size OFFSET :offset
            """),
            {"actor": actor, "size": size, "offset": (page - 1) * size},
        )
        return [
            SettingsChange(
                row.revision,
                row.at,
                Role(row.actor_role),
                row.by_self,
                row.reason,
                TonSettings()
                if row.revision == 1
                else TonSettings.model_validate(row.previous),
                TonSettings.model_validate(row.value),
            )
            for row in rows
        ]
