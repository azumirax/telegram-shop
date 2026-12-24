"""ثبت واریز و سند مالی در یک تراکنش، بدون تماس شبکه در زمان قفل."""

import hashlib
import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from uuid import UUID
from zoneinfo import ZoneInfo

from sqlalchemy import RowMapping, text
from sqlalchemy.ext.asyncio import AsyncConnection

from app.customers import CustomerAction, Profile, locked_profile
from app.rules import Method, Rules, load_policy, owner_only
from app.shop import ConflictError, Shop, _clean


class State(StrEnum):
    OPEN = "open"
    REVIEW = "review"
    SENDING = "sending"
    UNKNOWN = "unknown"
    SETTLED = "settled"
    REJECTED = "rejected"
    EXPIRED = "expired"


class LimitExceeded(ValueError):
    def __init__(self, remaining: int, *, full: bool):
        self.remaining = remaining
        self.full = full
        super().__init__("Daily limit exceeded")


class DuplicateTransfer(ConflictError):
    """این مرجع برای واریز دیگری استفاده شده است."""


@dataclass(frozen=True)
class Deposit:
    id: UUID
    user_id: int
    method: Method
    amount: int
    state: State
    created_at: datetime
    expires_at: datetime
    receipt_message: int | None
    destination: bytes | None = None


@dataclass(frozen=True)
class Statement:
    balance: int
    journal_total: int
    settled_total: int
    reserved: int
    remaining: int
    credited_today: int = 0

    @property
    def matches(self) -> bool:
        return self.balance == self.journal_total == self.settled_total


def start_of_day(now: datetime, minutes: int) -> datetime:
    if now.tzinfo is None or not 0 <= minutes < 1440:
        raise ValueError("Invalid clock")
    local = now.astimezone(ZoneInfo("Asia/Tehran"))
    start = local.replace(
        hour=minutes // 60, minute=minutes % 60, second=0, microsecond=0
    )
    if start > local:
        start -= timedelta(days=1)
    return start.astimezone(UTC)


def transfer_key(method: Method, value: str) -> bytes:
    # A card transfer entered manually must not also settle a receipt.
    prefix = "gateway:" if method == Method.GATEWAY else "bank:"
    value = (
        value.strip()
        .translate(str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789"))
        .upper()
    )
    if not re.fullmatch(r"[A-Z0-9]{6,96}", value):
        raise ValueError("Invalid settlement reference")
    return hashlib.sha256((prefix + value).encode("ascii")).digest()


def _limit(profile: Profile, rules: Rules) -> int:
    if profile.verified_at is None:
        return 0
    return (rules.full_limit if profile.full_at else rules.phone_limit) or 0


async def _now(db: AsyncConnection) -> datetime:
    now: datetime = (await db.execute(text("SELECT clock_timestamp()"))).scalar_one()
    return now


async def _event(
    db: AsyncConnection, key: UUID, state: State, actor: int | None, reason: str
) -> None:
    await db.execute(
        text("""
        WITH event AS (
            INSERT INTO shop.deposit_events(deposit_id,state,actor_id,reason)
            VALUES (:id,:state,:actor,:reason) RETURNING id,state,actor_id
        )
        INSERT INTO shop.notifications(event_id)
        SELECT e.id FROM event e JOIN shop.deposits d ON d.id=:id
        WHERE e.state='settled' OR (e.state='rejected' AND d.receipt_message IS NOT NULL)
            OR (e.state='review' AND
                (SELECT value->>'notify_owner' FROM shop.rules WHERE singleton)='true')
    """),
        {
            "id": key,
            "state": state.value,
            "actor": actor,
            "reason": _clean(reason, 1, 160),
        },
    )


async def _expire(db: AsyncConnection, uid: int, now: datetime) -> None:
    # No release after receiving evidence or before reconciliation with a provider.
    await db.execute(
        text("""
        WITH expired AS (
            UPDATE shop.deposits SET state='expired'
            WHERE user_id=:uid AND state='open' AND expires_at <= :now
            RETURNING id
        )
        INSERT INTO shop.deposit_events(deposit_id,state,reason)
        SELECT id,'expired','timeout' FROM expired
    """),
        {"uid": uid, "now": now},
    )


async def _statement(action: CustomerAction, now: datetime) -> Statement:
    uid = action.profile.user_id
    rules = action.policy.rules
    await _expire(action.db, uid, now)
    row = (
        await action.db.execute(
            text("""
        SELECT
            COALESCE((SELECT balance_after FROM shop.journal WHERE user_id=:uid
                        ORDER BY id DESC LIMIT 1),0) AS balance,
            COALESCE((SELECT sum(amount) FROM shop.journal WHERE user_id=:uid),0) AS journal,
            COALESCE((SELECT sum(amount) FROM shop.journal
                      WHERE user_id=:uid AND at >= :since),0) AS credited,
            COALESCE(sum(amount) FILTER (WHERE state='settled'),0) AS settled,
            COALESCE(sum(amount) FILTER (WHERE state IN ('open','review','sending','unknown')),0) AS held
        FROM shop.deposits WHERE user_id=:uid
    """),
            {"uid": uid, "since": start_of_day(now, rules.day_start_minutes)},
        )
    ).one()
    remaining = max(
        0, _limit(action.profile, rules) - int(row.credited) - int(row.held)
    )
    return Statement(
        row.balance,
        int(row.journal),
        int(row.settled),
        int(row.held),
        remaining,
        int(row.credited),
    )


async def statement(action: CustomerAction) -> Statement:
    return await _statement(action, await _now(action.db))


def _deposit(row: RowMapping) -> Deposit:
    return Deposit(
        row["id"],
        row["user_id"],
        Method(row["method"]),
        row["amount"],
        State(row["state"]),
        row["created_at"],
        row["expires_at"],
        row["receipt_message"],
        row["destination"],
    )


async def recent(action: CustomerAction) -> list[Deposit]:
    uid = action.profile.user_id
    await _expire(action.db, uid, await _now(action.db))
    rows = await action.db.execute(
        text("""
        SELECT id,user_id,method,amount,state,created_at,expires_at,receipt_message,destination
        FROM shop.deposits WHERE user_id=:uid
        ORDER BY (state IN ('open','review','sending','unknown')) DESC,created_at DESC LIMIT 10
    """),
        {"uid": uid},
    )
    return [_deposit(row) for row in rows.mappings()]


async def cancel_invoice(action: CustomerAction, key: UUID) -> State:
    record = await get_deposit(action, key)
    if record.method is not Method.CARD:
        raise PermissionError
    if record.state is not State.OPEN:
        return record.state
    await action.db.execute(
        text("UPDATE shop.deposits SET state='rejected' WHERE id=:key"), {"key": key}
    )
    await _event(action.db, key, State.REJECTED, record.user_id, "customer_cancelled")
    return State.REJECTED


async def find_deposit(db: AsyncConnection, key: UUID, uid: int) -> Deposit | None:
    row = (
        await db.execute(
            text("""
        SELECT id,user_id,method,amount,state,created_at,expires_at,receipt_message,destination
        FROM shop.deposits WHERE id=:key AND user_id=:uid
    """),
            {"key": key, "uid": uid},
        )
    ).one_or_none()
    if not row:
        return None
    return _deposit(row._mapping)


async def get_deposit(action: CustomerAction, key: UUID) -> Deposit:
    await _expire(action.db, action.profile.user_id, await _now(action.db))
    record = await find_deposit(action.db, key, action.profile.user_id)
    if record is None:
        raise PermissionError
    return record


def check_request(
    rules: Rules, profile: Profile, method: Method, amount: int, wallet: Statement
) -> None:
    if (
        not profile.verified_at
        or method not in rules.methods
        or not _limit(profile, rules)
    ):
        raise PermissionError
    if not wallet.matches:
        raise ConflictError
    if (
        type(amount) is not int
        or not rules.minimum
        or not rules.maximum
        or not rules.minimum <= amount <= rules.maximum
    ):
        raise ValueError("Invalid deposit amount")
    if amount > wallet.remaining:
        raise LimitExceeded(wallet.remaining, full=profile.full_at is not None)


async def _reserve(
    action: CustomerAction,
    key: UUID,
    method: Method,
    amount: int,
    actor: int,
    destination: bytes | None = None,
) -> Deposit:
    db, profile, rules = action.db, action.profile, action.policy.rules
    if (
        not isinstance(key, UUID)
        or type(amount) is not int
        or type(method) is not Method
    ):
        raise ValueError("Invalid request")
    now = await _now(db)
    wallet = await _statement(action, now)
    old = await find_deposit(db, key, profile.user_id)
    if old:
        if old.amount != amount or old.method != method:
            raise ConflictError
        return old
    check_request(rules, profile, method, amount, wallet)
    assert rules.invoice_minutes is not None
    expires = now + timedelta(minutes=rules.invoice_minutes)
    inserted = await db.scalar(
        text("""
        INSERT INTO shop.deposits(id,user_id,method,amount,state,created_at,expires_at,
                                  policy_revision,daily_limit,destination)
        VALUES (:id,:uid,:method,:amount,'open',:now,:expires,:revision,:cap,:destination)
        ON CONFLICT (id) DO NOTHING RETURNING id
    """),
        {
            "id": key,
            "uid": profile.user_id,
            "method": method.value,
            "amount": amount,
            "now": now,
            "expires": expires,
            "revision": action.policy.revision,
            "cap": _limit(profile, rules),
            "destination": destination,
        },
    )
    if not inserted:
        raise ConflictError
    await _event(db, key, State.OPEN, actor, "reserve")
    return Deposit(
        key,
        profile.user_id,
        method,
        amount,
        State.OPEN,
        now,
        expires,
        None,
        destination,
    )


async def invoice(
    action: CustomerAction,
    key: UUID,
    method: Method,
    amount: int,
    *,
    destination: bytes | None = None,
) -> Deposit:
    if method not in (Method.CARD, Method.GATEWAY):
        raise PermissionError
    return await _reserve(
        action, key, method, amount, action.profile.user_id, destination
    )


async def submit_receipt(action: CustomerAction, key: UUID, message_id: int) -> State:
    record = await get_deposit(action, key)
    if (
        record.method is not Method.CARD
        or type(message_id) is not int
        or message_id <= 0
    ):
        raise ValueError("Invalid receipt")
    if record.state is not State.OPEN:
        if record.receipt_message and record.receipt_message != message_id:
            raise ConflictError
        return record.state
    if await action.db.scalar(
        text("""
        SELECT 1 FROM shop.deposits WHERE user_id=:uid AND receipt_message=:mid
    """),
        {"uid": record.user_id, "mid": message_id},
    ):
        raise ConflictError
    await action.db.execute(
        text("""
        UPDATE shop.deposits SET receipt_message=:mid,state='review' WHERE id=:id
    """),
        {"mid": message_id, "id": key},
    )
    await _event(action.db, key, State.REVIEW, record.user_id, "receipt")
    return State.REVIEW


async def _post(
    action: CustomerAction,
    record: Deposit,
    transfer: str,
    actor: int | None,
    reason: str,
) -> State:
    db = action.db
    digest = transfer_key(record.method, transfer)
    # Serialize different customers using the same transfer. UNIQUE is the final guard.
    await db.execute(
        text("SELECT pg_advisory_xact_lock(:key)"),
        {"key": int.from_bytes(digest[:8], signed=True)},
    )
    used = await db.scalar(
        text("SELECT id FROM shop.deposits WHERE transfer=:key"), {"key": digest}
    )
    if used == record.id and record.state is State.SETTLED:
        return State.SETTLED
    if used:
        raise DuplicateTransfer
    allowed = {
        Method.MANUAL: (State.OPEN,),
        Method.CARD: (State.REVIEW,),
        Method.GATEWAY: (State.SENDING, State.UNKNOWN),
    }
    if record.state not in allowed[record.method]:
        raise ConflictError
    wallet = await statement(action)
    if not wallet.matches:
        raise ConflictError
    await db.execute(
        text("""
        UPDATE shop.deposits SET state='settled',transfer=:transfer WHERE id=:id
    """),
        {"id": record.id, "transfer": digest},
    )
    await _event(db, record.id, State.SETTLED, actor, reason)
    await db.execute(
        text("""
        INSERT INTO shop.journal(user_id,deposit_id,amount,balance_after)
        VALUES (:uid,:id,:amount,:balance)
    """),
        {
            "id": record.id,
            "amount": record.amount,
            "uid": record.user_id,
            "balance": wallet.balance + record.amount,
        },
    )
    return State.SETTLED


async def _staff_account(
    shop: Shop, db: AsyncConnection, actor: int, user_id: int
) -> CustomerAction:
    await owner_only(shop, db, actor)
    policy = await load_policy(db)
    return CustomerAction(db, await locked_profile(db, user_id), policy)


async def manual_credit(
    shop: Shop,
    actor: int,
    user_id: int,
    key: UUID,
    amount: int,
    transfer: str,
    reason: str,
) -> State:
    async with shop.engine.begin() as db:
        account = await _staff_account(shop, db, actor, user_id)
        record = await _reserve(account, key, Method.MANUAL, amount, actor)
        return await _post(account, record, transfer, actor, reason)


async def review(
    shop: Shop,
    actor: int,
    user_id: int,
    key: UUID,
    *,
    amount: int,
    transfer: str | None,
    reason: str,
) -> State:
    async with shop.engine.begin() as db:
        account = await _staff_account(shop, db, actor, user_id)
        record = await get_deposit(account, key)
        if (
            record.method is not Method.CARD
            or type(amount) is not int
            or amount != record.amount
        ):
            raise ConflictError
        if transfer is not None:
            return await _post(account, record, transfer, actor, reason)
        if record.state is State.REJECTED:
            return record.state
        if record.state is not State.REVIEW:
            raise ConflictError
        await db.execute(
            text("UPDATE shop.deposits SET state='rejected' WHERE id=:id"), {"id": key}
        )
        await _event(db, key, State.REJECTED, actor, reason)
        return State.REJECTED
