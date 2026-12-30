"""هسته سفارش و گردش اعتبار مشترک. هر سرویس مدرک تحویل خودش را تطبیق می‌دهد."""

import json
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from uuid import UUID, uuid4

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from app.customers import CustomerAction, locked_profile
from app.rules import load_policy
from app.shop import ConflictError
from app.wallet import _now, post_trade, statement


class Stage(StrEnum):
    QUOTED = "quoted"
    CANCELLED = "cancelled"
    EXPIRED = "expired"
    RESERVED = "reserved"
    UNKNOWN = "unknown"
    DELIVERED = "delivered"
    FAILED = "failed"


@dataclass(frozen=True)
class Order:
    id: UUID
    user_id: int
    sandbox: bool
    service: str
    total: int
    payment_id: UUID
    created_at: datetime
    expires_at: datetime
    state: Stage


async def get_order(action: CustomerAction, key: UUID) -> Order:
    row = (
        (
            await action.db.execute(
                text("""
        SELECT * FROM shop.orders WHERE id=:id AND user_id=:uid FOR UPDATE
    """),
                {"id": key, "uid": action.profile.user_id},
            )
        )
        .mappings()
        .one_or_none()
    )
    if row is None:
        raise PermissionError
    return Order(**{**row, "state": Stage(row["state"])})


async def worker_account(db: AsyncConnection, key: UUID) -> CustomerAction:
    user = await db.scalar(
        text("SELECT user_id FROM shop.orders WHERE id=:id"), {"id": key}
    )
    if not user:
        raise LookupError
    policy = await load_policy(db)
    return CustomerAction(db, await locked_profile(db, user), policy)


async def _event(
    db: AsyncConnection,
    key: UUID,
    state: Stage,
    reason: str,
    reference: bytes | None = None,
    detail: dict[str, object] | None = None,
) -> None:
    await db.execute(
        text("""
        INSERT INTO shop.order_events(order_id,state,reason,reference,detail)
        VALUES(:id,:state,:reason,:ref,CAST(:detail AS jsonb))
    """),
        {
            "id": key,
            "state": state.value,
            "reason": reason,
            "ref": reference,
            "detail": json.dumps(detail or {}),
        },
    )


async def create_order(
    action: CustomerAction,
    key: UUID,
    service: str,
    total: int,
    created: datetime,
    expires: datetime,
    *,
    sandbox: bool,
    payment_id: UUID | None = None,
    pricing: dict[str, str | int] | None = None,
) -> Order:
    if type(total) is not int or total <= 0 or (action.profile.trial and not sandbox):
        raise ValueError("Invalid terms")
    await action.db.execute(
        text("""
        INSERT INTO shop.orders(id,user_id,service,total,payment_id,sandbox,created_at,expires_at)
        VALUES (:id,:uid,:service,:total,:payment,:test,:created,:expires)
    """),
        {
            "id": key,
            "uid": action.profile.user_id,
            "service": service,
            "total": total,
            "payment": payment_id or uuid4(),
            "test": sandbox,
            "created": created,
            "expires": expires,
        },
    )
    await _event(
        action.db,
        key,
        Stage.QUOTED,
        "quote",
        detail={"pricing": pricing} if pricing else None,
    )
    return await get_order(action, key)


async def _transition(
    db: AsyncConnection,
    order: Order,
    state: Stage,
    reason: str,
    reference: bytes | None = None,
    detail: dict[str, object] | None = None,
) -> Stage:
    changed = await db.scalar(
        text("""
        UPDATE shop.orders SET state=:state WHERE id=:id AND state=:old RETURNING id
    """),
        {"state": state.value, "id": order.id, "old": order.state.value},
    )
    if not changed:
        raise ConflictError
    await _event(db, order.id, state, reason, reference, detail)
    return state


async def cancel(action: CustomerAction, key: UUID) -> Stage:
    order = await get_order(action, key)
    if order.state != Stage.QUOTED:
        return order.state
    return await _transition(action.db, order, Stage.CANCELLED, "customer_cancelled")


async def expire(action: CustomerAction, order: Order) -> Stage:
    if (
        order.user_id != action.profile.user_id
        or order.state != Stage.QUOTED
        or await _now(action.db) < order.expires_at
    ):
        raise ConflictError
    return await _transition(action.db, order, Stage.EXPIRED, "quote_expired")


_PREPAID_SERVICES = {"fragment_stars", "fragment_premium"}


def quote_time(action: CustomerAction, order: Order, now: datetime) -> datetime:
    """مهلت پیشنهاد با زمان دریافت تأیید همان سفارش سنجیده می‌شود."""
    tap = action.confirmation
    if tap is None:
        return now
    if (
        order.service not in _PREPAID_SERVICES
        or order.id != tap.order_id
        or order.user_id != action.profile.user_id
        or not order.created_at <= tap.received_at <= now
    ):
        raise ConflictError
    return tap.received_at


async def prepaid(db: AsyncConnection, order: Order) -> bool:
    """سند همین مشتری و سفارش باید در تراکنش تأیید قبلی ثبت قطعی شده باشد."""
    if order.service not in _PREPAID_SERVICES:
        return False
    return bool(
        await db.scalar(
            text("""
        SELECT EXISTS (
            SELECT FROM shop.order_events e JOIN shop.journal j USING(order_id)
            WHERE e.order_id=:key AND e.state='reserved' AND e.detail->>'prepaid'='toman'
              AND e.detail->>'transaction'<>pg_current_xact_id()::text
              AND j.user_id=:uid AND j.sandbox=:sandbox AND j.amount=:debit
        )
        """),
            {
                "key": order.id,
                "uid": order.user_id,
                "sandbox": order.sandbox,
                "debit": -order.total,
            },
        )
    )


async def reserve(action: CustomerAction, order: Order) -> Stage:
    """زیر قفل حساب و موجودی سرویس، همان ردیف سفارش نقش کار پایدار را دارد."""
    if order.user_id != action.profile.user_id or order.state != Stage.QUOTED:
        raise ConflictError
    wallet = await statement(action, sandbox=order.sandbox)
    confirmed_at = quote_time(action, order, await _now(action.db))
    if confirmed_at >= order.expires_at:
        return await _transition(action.db, order, Stage.EXPIRED, "quote_expired")
    if not wallet.matches or wallet.available < order.total:
        raise ConflictError
    if order.service not in _PREPAID_SERVICES:
        return await _transition(action.db, order, Stage.RESERVED, "confirmed")
    transaction = await action.db.scalar(text("SELECT pg_current_xact_id()::text"))
    stage = await _transition(
        action.db,
        order,
        Stage.RESERVED,
        "confirmed",
        detail={
            "prepaid": "toman",
            "transaction": transaction,
            **(
                {"confirmed_at": confirmed_at.isoformat()}
                if action.confirmation
                else {}
            ),
        },
    )
    await post_trade(
        action, order.id, -order.total, wallet.balance, sandbox=order.sandbox
    )
    return stage


async def mark_dispatch(
    db: AsyncConnection, order: Order, reference: bytes, detail: dict[str, object]
) -> None:
    if order.state != Stage.RESERVED or not reference:
        raise ConflictError
    if order.service in _PREPAID_SERVICES and not await prepaid(db, order):
        raise ConflictError
    await _transition(db, order, Stage.UNKNOWN, "dispatch", reference, detail)


async def finish(
    action: CustomerAction,
    order: Order,
    *,
    delivered: bool,
    reason: str,
    receipt: bytes | None,
    cost: int,
    fee: int,
    fee_units: int,
    breakdown: dict[str, int] | None = None,
    earnings: dict[str, int] | None = None,
) -> Stage:
    if (
        order.user_id != action.profile.user_id
        or order.state not in {Stage.UNKNOWN, Stage.RESERVED}
        or (delivered and (not receipt or order.state != Stage.UNKNOWN))
        or (not delivered and cost != 0)
        or any(type(v) is not int or v < 0 for v in (cost, fee, fee_units))
    ):
        raise ConflictError
    wallet = await statement(action, sandbox=order.sandbox)
    paid = await prepaid(action.db, order)
    if not wallet.matches or (not paid and wallet.purchase_hold < order.total):
        raise ConflictError
    stage = Stage.DELIVERED if delivered else Stage.FAILED
    await action.db.execute(
        text("""
        INSERT INTO shop.order_results(order_id,receipt,cost,fee,profit,fee_units)
        VALUES (:id,:receipt,:cost,:fee,:profit,:units)
    """),
        {
            "id": order.id,
            "receipt": receipt,
            "cost": cost,
            "fee": fee,
            "profit": (order.total if delivered else 0) - cost - fee,
            "units": fee_units,
        },
    )
    await _transition(
        action.db,
        order,
        stage,
        reason,
        detail={
            **({"breakdown": breakdown} if breakdown else {}),
            **({"earnings": earnings} if earnings else {}),
        },
    )
    if paid and not delivered:
        await post_trade(
            action,
            order.id,
            order.total,
            wallet.balance,
            sandbox=order.sandbox,
            refund=True,
        )
    elif delivered and not paid:
        await post_trade(
            action, order.id, -order.total, wallet.balance, sandbox=order.sandbox
        )
    return stage
