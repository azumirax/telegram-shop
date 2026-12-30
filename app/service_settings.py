"""تنظیمات مستقل پنج خدمت آزمایشی. هیچ مقصد شبکه‌ای از پنل پذیرفته نمی‌شود."""

import re
from dataclasses import dataclass
from datetime import datetime
from typing import Literal, Self, get_args

from pydantic import ConfigDict, Field, SecretStr, model_validator
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from app.private_data import PrivateData
from app.rules import RuleModel, owner_only
from app.shop import ConflictError, Shop, _clean
from app.ton_pricing import Nonnegative, Positive, Seconds

Service = Literal["stars", "premium", "gift", "boost", "reaction"]


class ServiceSettings(RuleModel):
    model_config = ConfigDict(revalidate_instances="always")

    enabled: bool = False
    provider: Literal["trial-a", "trial-b"] = "trial-a"
    min_units: Positive = 1
    max_units: Positive = 1
    stock: Nonnegative = 0
    unit_cost: Positive = 1
    fee: Nonnegative = 0
    markup_bps: Nonnegative = 0
    markup_toman: Nonnegative = 1
    max_fee_toman: Nonnegative = 0
    min_profit_toman: Nonnegative = 1
    quote_seconds: Seconds = 120
    timeout_seconds: int = Field(default=5, ge=1, le=60)

    @model_validator(mode="after")
    def check_limits(self) -> Self:
        if self.min_units > self.max_units or self.fee > self.max_fee_toman:
            raise ValueError("Invalid limits")
        if bool(self.markup_bps) == bool(self.markup_toman):
            raise ValueError("Choose exactly one markup")
        return self

    def check_service(self, service: Service) -> None:
        if (
            self.enabled
            and service == "stars"
            and self.provider == "trial-b"
            and (self.min_units < 50 or self.max_units > 10_000_000)
        ):
            raise ValueError("Invalid trial contract range")
        if service == "gift" and (self.min_units, self.max_units) != (1, 1):
            raise ValueError("One gift per order")
        if (
            self.enabled
            and service == "premium"
            and not any(
                self.min_units <= months <= self.max_units for months in (3, 6, 12)
            )
        ):
            raise ValueError("Missing premium term")


@dataclass(frozen=True)
class Versioned:
    revision: int
    value: ServiceSettings
    has_key: bool = False


def _check_service(service: Service) -> None:
    if service not in get_args(Service):
        raise ValueError("Unsupported service")


async def _load(db: AsyncConnection, service: Service, *, write: bool) -> Versioned:
    _check_service(service)
    # حتی وقتی هنوز هیچ نسخه‌ای ثبت نشده، ویرایش با رزرو همان خدمت رقابت نکند.
    await db.execute(
        text(
            "SELECT pg_advisory_xact_lock(hashtext('shop.service_settings'),hashtext(:service))"
        )
        if write
        else text(
            "SELECT pg_advisory_xact_lock_shared(hashtext('shop.service_settings'),hashtext(:service))"
        ),
        {"service": service},
    )
    row = (
        await db.execute(
            text("""
                SELECT revision, value, encrypted_key IS NOT NULL AS has_key
                FROM shop.service_settings WHERE service=:service
                ORDER BY revision DESC LIMIT 1
            """),
            {"service": service},
        )
    ).one_or_none()
    if row is None:
        return Versioned(0, ServiceSettings())
    value = ServiceSettings.model_validate(row.value)
    value.check_service(service)
    return Versioned(row.revision, value, row.has_key)


async def load_settings(db: AsyncConnection, service: Service) -> Versioned:
    return await _load(db, service, write=False)


async def trial_owner(shop: Shop, db: AsyncConnection, actor: int) -> None:
    await owner_only(shop, db, actor)
    if type(actor) is not int or not actor or actor != shop.trial_owner_id:
        raise PermissionError


async def settings_for(shop: Shop, actor: int, service: Service) -> Versioned:
    async with shop.engine.begin() as db:
        await trial_owner(shop, db, actor)
        return await load_settings(db, service)


async def _key(
    db: AsyncConnection,
    actor: int,
    service: Service,
    previous: Versioned,
    provider: str,
    api_key: SecretStr | None,
    data_key: SecretStr | None,
) -> bytes | None:
    """نبود فیلد یعنی حفظ کلید همان مسیر. رشته خالی یعنی حذف در نسخه بعدی."""
    if api_key is not None:
        raw = api_key.get_secret_value()
        if not raw:
            return None
        if not re.fullmatch(r"trial_[0-9a-f]{32}", raw):
            raise ValueError("Only simulated credentials are supported")
    elif not previous.has_key or provider != previous.value.provider:
        return None
    if data_key is None:
        raise ValueError("Missing encryption key")
    cipher = PrivateData(data_key)
    context = f"service:{service}:{provider}:"
    if api_key is None:
        encrypted = await db.scalar(
            text("""
                SELECT encrypted_key FROM shop.service_settings
                WHERE service=:service AND revision=:revision AND actor_id=:actor
            """),
            {"service": service, "revision": previous.revision, "actor": actor},
        )
        if not encrypted:
            raise PermissionError
        raw = cipher.decrypt(
            encrypted, user_id=actor, purpose=f"{context}{previous.revision}"
        )
    return cipher.encrypt(
        raw, user_id=actor, purpose=f"{context}{previous.revision + 1}"
    )


async def change_settings(
    shop: Shop,
    actor: int,
    service: Service,
    revision: int,
    value: ServiceSettings,
    reason: str,
    *,
    confirmed: bool,
    data_key: SecretStr | None = None,
) -> Versioned:
    """Only non-sensitive terms can be changed by the panel."""
    return await _write_settings(
        shop,
        actor,
        service,
        revision,
        value,
        reason,
        confirmed=confirmed,
        api_key=None,
        data_key=data_key,
    )


async def _write_settings(
    shop: Shop,
    actor: int,
    service: Service,
    revision: int,
    value: ServiceSettings,
    reason: str,
    *,
    confirmed: bool,
    api_key: SecretStr | None = None,
    data_key: SecretStr | None = None,
) -> Versioned:
    if (
        confirmed is not True
        or type(revision) is not int
        or not 0 <= revision < 2**63 - 1
    ):
        raise ValueError("Version and explicit confirmation required")
    reason = _clean(reason, 1, 160)
    if "trial_" in reason.lower():
        raise ValueError("Private audit data")
    value = ServiceSettings.model_validate(value)
    value.check_service(service)
    async with shop.engine.begin() as db:
        await trial_owner(shop, db, actor)
        current = await _load(db, service, write=True)
        if current.revision != revision:
            raise ConflictError
        if value == current.value and (
            api_key is None or (not api_key.get_secret_value() and not current.has_key)
        ):
            raise ValueError("Unchanged settings")
        encrypted = await _key(
            db, actor, service, current, value.provider, api_key, data_key
        )
        await db.execute(
            text("""
                INSERT INTO shop.service_settings
                    (service,revision,value,actor_id,reason,encrypted_key)
                VALUES
                    (:service,:revision,CAST(:value AS jsonb),:actor,:reason,:encrypted)
            """),
            {
                "service": service,
                "revision": revision + 1,
                "value": value.model_dump_json(),
                "actor": actor,
                "reason": reason,
                "encrypted": encrypted,
            },
        )
        return Versioned(revision + 1, value, encrypted is not None)


@dataclass(frozen=True)
class Change:
    settings: Versioned
    at: datetime
    reason: str
    by_self: bool


async def settings_history(
    shop: Shop, actor: int, service: Service, *, page: int = 1, size: int = 10
) -> list[Change]:
    _check_service(service)
    if not 1 <= page <= 1_000_000 or not 1 <= size <= 30:
        raise ValueError("Invalid page")
    async with shop.engine.begin() as db:
        await trial_owner(shop, db, actor)
        rows = await db.execute(
            text("""
                SELECT revision, value, encrypted_key IS NOT NULL AS has_key,
                       at, reason, actor_id=:actor AS by_self
                FROM shop.service_settings WHERE service=:service
                ORDER BY revision DESC LIMIT :size OFFSET :offset
            """),
            {
                "actor": actor,
                "service": service,
                "size": size,
                "offset": (page - 1) * size,
            },
        )
        return [
            Change(
                Versioned(
                    row.revision, ServiceSettings.model_validate(row.value), row.has_key
                ),
                row.at,
                row.reason,
                row.by_self,
            )
            for row in rows
        ]
