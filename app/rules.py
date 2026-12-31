"""سیاست مشترک پنل، ربات و سرویس مالی، مستقل از نشست و وضعیت گفتگو."""

import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from enum import StrEnum
from typing import Annotated, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from app.access import Role
from app.shop import ConflictError, Shop, _clean
from app.sms_ir import SmsPolicy


class Method(StrEnum):
    CARD = "card"
    GATEWAY = "gateway"
    MANUAL = "manual"


Amount = Annotated[int, Field(gt=0, le=10**15)]
TelegramLink = Annotated[
    str,
    Field(
        pattern=r"^https://t\.me/(?:[A-Za-z][A-Za-z0-9_]{4,31}|\+[A-Za-z0-9_-]{8,100})$"
    ),
]


class RuleModel(BaseModel):
    model_config = ConfigDict(
        strict=True, frozen=True, extra="forbid", hide_input_in_errors=True
    )


class Channel(RuleModel):
    chat_id: int = Field(lt=0, gt=-(2**52))
    title: str = Field(min_length=1, max_length=40)
    url: TelegramLink
    active: bool = True

    @model_validator(mode="after")
    def valid_title(self) -> Self:
        if _clean(self.title, 1, 40) != self.title:
            raise ValueError("Invalid title")
        return self


class KycPolicy(RuleModel):
    draft_hours: int = Field(default=24, ge=1, le=168)
    pending_days: int = Field(default=7, ge=1, le=30)
    correction_days: int = Field(default=7, ge=1, le=30)
    rejected_days: int = Field(default=7, ge=1, le=30)
    approved_hours: int = Field(default=24, ge=1, le=168)
    checks: tuple[str, ...] = Field(
        default=(
            "عکس و نام صاحب مدرک با چهره ویدیو مطابقت دارند.",
            "نام روی کارت و چهار رقم آخر با پرونده مطابقت دارند.",
            "تاریخ، امضا و متن تعهدنامه خوانا هستند.",
            "رضایت شفاهی و مدارک در یک ویدیو دیده و شنیده شدند.",
        ),
        min_length=1,
        max_length=8,
        strict=False,
    )

    @model_validator(mode="after")
    def unique_checks(self) -> Self:
        if len(set(self.checks)) != len(self.checks) or any(
            _clean(item, 1, 160) != item for item in self.checks
        ):
            raise ValueError("Invalid identity checks")
        return self


class Rules(RuleModel):
    kyc: KycPolicy = KycPolicy()
    channels: tuple[Channel, ...] = Field(default=(), max_length=10, strict=False)
    sms: SmsPolicy = SmsPolicy()
    support: TelegramLink | None = None
    phone_limit: Amount = 650_000
    full_limit: Amount = 10_000_000
    day_start_minutes: int = Field(default=0, ge=0, lt=1440)
    methods: tuple[Annotated[Method, Field(strict=False)], ...] = Field(
        default=(), strict=False, max_length=3
    )
    minimum: Amount | None = None
    maximum: Amount | None = None
    notify_reviewers: bool = True

    @model_validator(mode="after")
    def check_rules(self) -> Self:
        if len({c.chat_id for c in self.channels}) != len(self.channels):
            raise ValueError("Duplicate channel")
        if len(set(self.methods)) != len(self.methods):
            raise ValueError("Duplicate payment method")
        if self.minimum and self.maximum and self.minimum > self.maximum:
            raise ValueError("Invalid amount range")
        if self.methods and not all((self.minimum, self.maximum)):
            raise ValueError("Missing payment limits")
        return self

    def audit(self) -> dict[str, object]:
        # Never copy invitation URLs or support handles to the activity log.
        result = self.model_dump(mode="json", exclude={"channels", "support"})
        result["channels"] = [
            {"title": c.title, "active": c.active} for c in self.channels
        ]
        result["support"] = self.support is not None
        return result


@dataclass(frozen=True)
class Policy:
    revision: int
    rules: Rules


async def load_policy(db: AsyncConnection, *, write: bool = False) -> Policy:
    lock = " FOR UPDATE" if write else " FOR SHARE"
    row = (
        await db.execute(
            text("SELECT revision, value FROM shop.rules WHERE singleton" + lock)
        )
    ).one()
    return Policy(row.revision, Rules.model_validate_json(json.dumps(row.value)))


async def owner_only(shop: Shop, db: AsyncConnection, actor: int) -> None:
    if (await shop.lock_policy(db)).role_for(actor) is not Role.OWNER:
        raise PermissionError


async def change_policy(
    shop: Shop,
    actor: int,
    revision: int,
    rules: Rules,
    reason: str,
    *,
    from_panel: bool = False,
    check_channels: Callable[[tuple[Channel, ...]], Awaitable[None]] | None = None,
) -> Policy:
    rules = Rules.model_validate(rules.model_dump())
    active = tuple(c for c in rules.channels if c.active)
    if active:
        # Authorize before calling Telegram, release all DB locks during I/O,
        # and re-check both role and revision below. Removal must work offline.
        async with shop.engine.begin() as db:
            await owner_only(shop, db, actor)
            prior = await load_policy(db)
            if prior.revision != revision:
                raise ConflictError
        if any(c not in prior.rules.channels for c in active):
            if check_channels is None:
                raise ValueError("Channel verification required")
            await check_channels(rules.channels)
    async with shop.engine.begin() as db:
        await owner_only(shop, db, actor)
        current = await load_policy(db, write=True)
        if current.revision != revision:
            raise ConflictError
        if from_panel and (
            set(current.rules.methods).symmetric_difference(rules.methods)
            & {Method.GATEWAY, Method.CARD}
        ):
            raise ValueError("Use provider settings")
        if current.rules.sms != rules.sms:
            raise ValueError("Use the SMS provider settings")
        if current.rules == rules:
            raise ValueError("Unchanged rules")
        sensitive = (
            current.rules.model_copy(
                update={
                    "support": rules.support,
                    "notify_reviewers": rules.notify_reviewers,
                }
            )
            != rules
        )
        reason = _clean(reason, int(sensitive), 160)
        return await write_rules(db, actor, current, rules, reason)


async def write_rules(
    db: AsyncConnection, actor: int, current: Policy, rules: Rules, reason: str
) -> Policy:
    """The caller holds both owner and policy locks."""
    if Method.GATEWAY in rules.methods and (
        (rules.minimum or 0) > 200_000_000 or (rules.maximum or 0) < 1_000
    ):
        raise ValueError("Incompatible gateway limits")
    revision = current.revision
    updated = Policy(revision + 1, rules)
    await db.execute(
        text("""
        UPDATE shop.rules SET revision=:revision,value=CAST(:data AS jsonb) WHERE singleton
    """),
        {"revision": updated.revision, "data": rules.model_dump_json()},
    )
    await db.execute(
        text("""
        INSERT INTO shop.rule_changes (revision,actor_id,reason,previous,current_value)
        VALUES (:revision,:actor,:reason,CAST(:before AS jsonb),CAST(:after AS jsonb))
    """),
        {
            "revision": updated.revision,
            "actor": actor,
            "reason": reason,
            "before": json.dumps(current.rules.audit()),
            "after": json.dumps(rules.audit()),
        },
    )
    return updated
