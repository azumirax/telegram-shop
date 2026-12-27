"""سیاست خرید آزمایشی. یک قفل کوتاه برای مجموع تعهدات، بدون فراخوانی شبکه."""

import json
from dataclasses import dataclass
from datetime import datetime
from typing import Self, get_args
from uuid import UUID

from pydantic import Field, model_validator
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from app.fragment_source import Kind, Product
from app.rules import RuleModel
from app.shop import ConflictError, _clean
from app.ton_pricing import Nonnegative, Positive
from app.ton_queue import enqueue

PURCHASE_WALLET = UUID("af916ba5-62d6-49f2-a64b-1906b01bcb53")
KINDS: tuple[Kind, ...] = get_args(Kind)


class Limits(RuleModel):
    enabled: bool
    min_units: Nonnegative
    max_units: Nonnegative
    markup_bps: Nonnegative
    markup_toman: Nonnegative
    max_fee_toman: Nonnegative
    min_profit_toman: Nonnegative
    quote_seconds: int = Field(ge=0, lt=2**31)

    @model_validator(mode="after")
    def valid(self) -> Self:
        if self.enabled and (
            not 0 < self.min_units <= self.max_units
            or not self.quote_seconds
            or bool(self.markup_bps) == bool(self.markup_toman)
        ):
            raise ValueError("Incomplete pricing")
        return self


class Policy(RuleModel):
    order_nano: Positive
    auto_nano: Nonnegative
    minute_nano: Positive
    hour_nano: Positive
    day_nano: Positive
    drift_bps: int = Field(ge=0, le=10000)
    failures: int = Field(gt=0, lt=2**31)
    window_seconds: int = Field(gt=0, lt=2**31)
    warn_bps: int = Field(gt=0, le=10000)
    products: dict[Kind, Limits]

    @model_validator(mode="after")
    def valid(self) -> Self:
        if (
            set(self.products) != set(KINDS)
            or not self.auto_nano
            <= self.order_nano
            <= self.minute_nano
            <= self.hour_nano
            <= self.day_nano
        ):
            raise ValueError("Invalid coverage or caps")
        return self

    def limits(self, item: Product) -> Limits:
        rule = self.products[item.kind]
        units = item.winners or item.amount
        if not rule.enabled or not rule.min_units <= units <= rule.max_units:
            raise ConflictError
        return rule


@dataclass(frozen=True)
class Version:
    revision: int = 0
    value: Policy | None = None
    paused: bool = True
    cause: str = "unconfigured"
    at: datetime | None = None

    def active(self) -> Policy:
        if self.paused or not self.value:
            raise ConflictError
        return self.value


async def current(db: AsyncConnection, *, lock: bool = False) -> Version:
    if lock:
        await db.execute(
            text("SELECT pg_advisory_xact_lock(hashtext('shop.fragment_policy'))")
        )
    row = (
        await db.execute(
            text("SELECT * FROM shop.fragment_policy ORDER BY revision DESC LIMIT 1")
        )
    ).one_or_none()
    if not row:
        return Version()
    return Version(
        row.revision,
        Policy.model_validate(row.value) if row.value else None,
        row.paused,
        row.cause,
        row.at,
    )


async def emergency(db: AsyncConnection) -> bool:
    v = await current(db)
    return v.paused and v.cause in ("manual", "security", "failures")


async def save(
    db: AsyncConnection,
    actor: int,
    version: Version,
    action: str,
    reason: str,
    *,
    value: Policy | None = None,
) -> None:
    if version.revision != (await current(db, lock=True)).revision:
        raise ConflictError
    if action == "configure" and value:
        cause = version.cause
    elif (
        action == "resume"
        and version.paused
        and (version.value or version.cause != "unconfigured")
        and value is None
    ):
        cause = "" if version.value else "unconfigured"
    elif action in ("manual", "security", "failures") and value is None:
        cause = action
    else:
        raise ConflictError
    policy = value or version.value
    await db.execute(
        text("""
    INSERT INTO shop.fragment_policy(revision,actor,value,paused,cause,action,reason)
    VALUES(:v,:actor,CAST(:data AS jsonb),:paused,:cause,:action,:reason)
    """),
        {
            "v": version.revision + 1,
            "actor": actor,
            "data": policy.model_dump_json() if policy else "{}",
            "paused": bool(cause),
            "cause": cause,
            "action": action,
            "reason": _clean(reason, 1, 160),
        },
    )


async def used(db: AsyncConnection) -> dict[str, int]:
    # تعهد نامعلوم حتی پس از یک روز آزاد نمی‌شود. پس از تسویه فقط برداشت واقعی می‌ماند.
    row = (
        await db.execute(
            text("""
    WITH limits AS (
      SELECT CASE WHEN o.state IN ('reserved','unknown') THEN s.nano+s.fee_reserve
        WHEN o.state='delivered' THEN s.nano+r.fee_units ELSE r.fee_units END amount,
        r.at FROM shop.fragment_sales s JOIN shop.orders o ON o.id=s.order_id
        LEFT JOIN shop.order_results r ON r.order_id=o.id
        WHERE s.wallet=:wallet AND o.state IN ('reserved','unknown','delivered','failed')
    ) SELECT COALESCE(sum(amount) FILTER (WHERE at IS NULL OR at>now()-interval '1 minute'),0),
      COALESCE(sum(amount) FILTER (WHERE at IS NULL OR at>now()-interval '1 hour'),0),
      COALESCE(sum(amount) FILTER (WHERE at IS NULL OR at>now()-interval '24 hours'),0) FROM limits
    """),
            {"wallet": PURCHASE_WALLET},
        )
    ).one()
    return dict(
        zip(("minute_nano", "hour_nano", "day_nano"), map(int, row), strict=True)
    )


async def audit(
    db: AsyncConnection,
    actor: int,
    key: UUID,
    reason: str,
    detail: dict[str, object] | None = None,
    *,
    alert: bool = False,
) -> None:
    await db.execute(
        text("""INSERT INTO shop.fragment_audit(order_id,actor,reason,detail)
        VALUES(:key,:actor,:reason,CAST(:detail AS jsonb))"""),
        {
            "key": key,
            "actor": actor,
            "reason": reason,
            "detail": json.dumps(detail or {}),
        },
    )
    if alert:
        await enqueue(db, actor, "fragment", str(key), f"fragment:{key}:{reason}")


async def fault(
    db: AsyncConnection, actor: int, key: UUID, *, security: bool = False
) -> None:
    version = await current(db, lock=True)
    cause = "security" if security else "failures"
    await audit(db, actor, key, cause, alert=True)
    rules = version.value
    if version.cause in ("manual", "security", "failures"):
        return
    if not security and rules:
        count = await db.scalar(
            text("""
            SELECT count(DISTINCT order_id) FROM shop.fragment_audit WHERE reason='failures'
            AND at>=:changed AND at>clock_timestamp()-make_interval(secs=>:seconds)
            AND id>COALESCE((SELECT max(id) FROM shop.fragment_audit WHERE reason='delivered'),0)
        """),
            {"seconds": rules.window_seconds, "changed": version.at},
        )
        if count < rules.failures:
            return
    await save(db, actor, version, cause, "توقف خودکار خرید و پرداخت")
