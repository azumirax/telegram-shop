"""ثبت واریز و سند مالی در یک تراکنش، بدون تماس شبکه در زمان قفل."""

import hashlib
import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from uuid import UUID
from zoneinfo import ZoneInfo

from pydantic import SecretStr
from sqlalchemy import RowMapping, text
from sqlalchemy.ext.asyncio import AsyncConnection

from app.access import Permission
from app.customers import TRIAL_LIMIT, CustomerAction, Profile, locked_profile
from app.receipts import Photo, attach, record_event
from app.rules import Method, Rules, load_policy, owner_only
from app.sales_mode import control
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

    def __init__(self, related: UUID | None = None):
        self.related = related
        super().__init__("Duplicate transfer")


@dataclass(frozen=True)
class Deposit:
    id: UUID
    user_id: int
    method: Method
    amount: int
    state: State
    created_at: datetime
    receipt_message: int | None
    destination: bytes | None = None
    issue: bool = False
    has_image: bool = False
    reason: str = ""
    followed: bool = False
    sandbox: bool = False


@dataclass(frozen=True)
class Statement:
    balance: int
    journal_total: int
    settled_total: int
    reserved: int
    remaining: int
    credited_today: int = 0
    purchase_hold: int = 0

    @property
    def available(self) -> int:
        return self.balance - self.purchase_hold

    @property
    def matches(self) -> bool:
        return (
            self.balance == self.journal_total == self.settled_total
            and self.available >= 0
        )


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


def transfer_key(method: Method, value: str, *, sandbox: bool = False) -> bytes:
    # A card transfer entered manually must not also settle a receipt.
    prefix = "gateway:" if method == Method.GATEWAY else "bank:"
    if sandbox and method != Method.GATEWAY:
        prefix = "test:" + prefix
    value = (
        value.strip()
        .translate(str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789"))
        .upper()
    )
    if not re.fullmatch(r"[A-Z0-9]{6,96}", value):
        raise ValueError("Invalid settlement reference")
    return hashlib.sha256((prefix + value).encode("ascii")).digest()


def _limit(profile: Profile, rules: Rules) -> int:
    if profile.trial:
        return TRIAL_LIMIT
    if not profile.eligible:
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

    """),
        {
            "id": key,
            "state": state.value,
            "actor": actor,
            "reason": _clean(reason, 1, 160),
        },
    )


# مبنای تطبیق مستقل از دفترکل است. در رزرو قدیمی هنوز برداشت انجام نشده است.
ORDER_CHARGES = """
    SELECT o.user_id,o.sandbox,o.total,
        (o.state='delivered' OR coalesce(e.detail->>'prepaid'='toman',false)) AS paid
    FROM shop.orders o LEFT JOIN shop.order_events e
        ON e.order_id=o.id AND e.state='reserved'
    WHERE o.state IN ('delivered','reserved','unknown')
"""


async def _statement(
    action: CustomerAction, now: datetime, sandbox: bool = False
) -> Statement:
    uid = action.profile.user_id
    rules = action.policy.rules
    row = (
        await action.db.execute(
            text(f"""
        WITH purchases AS (
            SELECT * FROM ({ORDER_CHARGES}) c WHERE user_id=:uid AND sandbox=:test
        )
        SELECT
            COALESCE((SELECT balance_after FROM shop.journal WHERE user_id=:uid AND sandbox=:test
                        ORDER BY id DESC LIMIT 1),0) AS balance,
            COALESCE((SELECT sum(amount) FROM shop.journal WHERE user_id=:uid AND sandbox=:test),0) AS journal,
            COALESCE((SELECT sum(amount) FROM shop.journal
                      WHERE user_id=:uid AND sandbox=:test AND deposit_id IS NOT NULL AND at >= :since),0) AS credited,
            COALESCE(sum(amount) FILTER (WHERE state='settled'),0)
                + COALESCE((SELECT sum(i.amount) FROM shop.ton_invoices i
                    JOIN shop.ton_incoming t ON i.id=t.invoice_id
                    WHERE t.outcome='credited' AND i.user_id=:uid AND i.sandbox=:test),0)
                - COALESCE((SELECT sum(total) FROM purchases WHERE paid),0) AS settled,
            COALESCE((SELECT sum(total) FROM purchases WHERE NOT paid),0) AS purchase_hold,
            COALESCE(sum(amount) FILTER (WHERE state IN ('open','review','sending','unknown')),0) AS held
        FROM shop.deposits WHERE user_id=:uid AND sandbox=:test
    """),
            {
                "uid": uid,
                "test": sandbox,
                "since": start_of_day(now, rules.day_start_minutes),
            },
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
        int(row.purchase_hold),
    )


async def statement(
    action: CustomerAction, *, sandbox: bool | None = None
) -> Statement:
    return await _statement(
        action,
        await _now(action.db),
        action.profile.trial if sandbox is None else sandbox,
    )


def _deposit(row: RowMapping) -> Deposit:
    return Deposit(
        row["id"],
        row["user_id"],
        Method(row["method"]),
        row["amount"],
        State(row["state"]),
        row["created_at"],
        row["receipt_message"],
        row["destination"],
        row.get("issue", False),
        row.get("has_image", False),
        row.get("reason", ""),
        row.get("followed", False),
        row["sandbox"],
    )


_CUSTOMER_DEPOSITS = """
    SELECT id,user_id,method,amount,state,created_at,receipt_message,destination,d.sandbox,
        COALESCE(r.issue,false) AS issue,r.image IS NOT NULL AS has_image,
        EXISTS(SELECT 1 FROM shop.receipt_history h WHERE h.deposit_id=d.id AND
            h.event IN ('late','claim')) AS followed,
        COALESCE((SELECT e.reason FROM shop.deposit_events e WHERE e.deposit_id=d.id
                  AND e.state='rejected' AND d.receipt_message IS NOT NULL),'') AS reason
    FROM shop.deposits d LEFT JOIN shop.receipts r ON r.deposit_id=d.id
"""


async def recent(
    action: CustomerAction, *, sandbox: bool | None = None
) -> list[Deposit]:
    uid = action.profile.user_id
    rows = await action.db.execute(
        text(
            _CUSTOMER_DEPOSITS
            + """ WHERE user_id=:uid AND (CAST(:test AS boolean) IS NULL OR sandbox=:test)
        ORDER BY (state IN ('open','review','sending','unknown')) DESC,created_at DESC LIMIT 10
    """
        ),
        {"uid": uid, "test": sandbox},
    )
    return [_deposit(row) for row in rows.mappings()]


async def cancel_invoice(action: CustomerAction, key: UUID) -> State:
    record = await get_deposit(action, key)
    if record.method is not Method.CARD:
        raise PermissionError
    if record.state is not State.OPEN:
        return record.state
    if record.has_image or record.issue or record.receipt_message is not None:
        raise ConflictError
    closed = await action.db.scalar(
        text("""
            UPDATE shop.deposits SET state='rejected'
            WHERE id=:key AND user_id=:uid AND state='open' AND receipt_message IS NULL
            RETURNING id
        """),
        {"key": key, "uid": record.user_id},
    )
    if closed is None:
        return (await get_deposit(action, key)).state
    await _event(action.db, key, State.REJECTED, record.user_id, "customer_cancelled")
    return State.REJECTED


async def find_deposit(db: AsyncConnection, key: UUID, uid: int) -> Deposit | None:
    row = (
        await db.execute(
            text(
                _CUSTOMER_DEPOSITS
                + """ WHERE id=:key AND user_id=:uid
    """
            ),
            {"key": key, "uid": uid},
        )
    ).one_or_none()
    if not row:
        return None
    return _deposit(row._mapping)


async def get_deposit(action: CustomerAction, key: UUID) -> Deposit:
    record = await find_deposit(action.db, key, action.profile.user_id)
    if record is None or (action.scope and record.sandbox != action.scope.sandbox):
        raise PermissionError
    return record


def check_request(
    rules: Rules, profile: Profile, method: Method, amount: int, wallet: Statement
) -> None:
    if (
        not profile.eligible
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
    sandbox: bool = False,
) -> Deposit:
    db, profile, rules = action.db, action.profile, action.policy.rules
    if (
        not isinstance(key, UUID)
        or type(amount) is not int
        or type(method) is not Method
    ):
        raise ValueError("Invalid request")
    if method is Method.GATEWAY:
        if profile.trial and not sandbox:
            raise PermissionError
    else:
        sandbox = profile.trial
    if action.scope:
        action.scope.require(sandbox)
    now = await _now(db)
    wallet = await _statement(action, now, sandbox)
    old = await find_deposit(db, key, profile.user_id)
    if old:
        if old.amount != amount or old.method != method or old.sandbox != sandbox:
            raise ConflictError
        return old
    check_request(rules, profile, method, amount, wallet)
    inserted = await db.scalar(
        text("""
        INSERT INTO shop.deposits(id,user_id,method,amount,state,created_at,
                                  policy_revision,daily_limit,destination,sandbox)
        VALUES (:id,:uid,:method,:amount,'open',:now,:revision,:cap,:destination,:test)
        ON CONFLICT (id) DO NOTHING RETURNING id
    """),
        {
            "id": key,
            "uid": profile.user_id,
            "method": method.value,
            "amount": amount,
            "now": now,
            "revision": action.policy.revision,
            "cap": _limit(profile, rules),
            "destination": destination,
            "test": sandbox,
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
        None,
        destination,
        sandbox=sandbox,
    )


async def invoice(
    action: CustomerAction,
    key: UUID,
    method: Method,
    amount: int,
    *,
    destination: bytes | None = None,
    sandbox: bool = False,
) -> Deposit:
    if method not in (Method.CARD, Method.GATEWAY):
        raise PermissionError
    return await _reserve(
        action, key, method, amount, action.profile.user_id, destination, sandbox
    )


async def submit_receipt(
    action: CustomerAction, key: UUID, photo: Photo, secret: SecretStr
) -> State:
    record = await get_deposit(action, key)
    if record.method != Method.CARD or record.state not in (
        State.OPEN,
        State.REVIEW,
        State.REJECTED,
        State.EXPIRED,
    ):
        raise ConflictError
    late = record.state in (State.REJECTED, State.EXPIRED)
    attached = await attach(
        action.db,
        key,
        record.user_id,
        photo,
        secret,
        late=late,
        notify=action.policy.rules.notify_reviewers,
    )
    if not attached or record.state != State.OPEN:
        return record.state
    await action.db.execute(
        text("""
        UPDATE shop.deposits SET receipt_message=:mid,state='review' WHERE id=:id
    """),
        {"mid": photo.message_id, "id": key},
    )
    await _event(action.db, key, State.REVIEW, record.user_id, "receipt")
    return State.REVIEW


async def follow_up(action: CustomerAction, key: UUID) -> None:
    record = await get_deposit(action, key)
    if (
        record.method != Method.CARD
        or record.state not in {State.REJECTED, State.EXPIRED}
        or not record.has_image
        or record.issue
        or record.followed
    ):
        raise ConflictError
    await record_event(
        action.db, key, record.user_id, "claim", "payment_followup", issue=True
    )


async def history(
    action: CustomerAction, page: int = 1, size: int = 6
) -> tuple[list[Deposit], bool]:
    if not 1 <= page <= 1_000_000 or not 1 <= size <= 20:
        raise ValueError("Invalid page")
    result = await action.db.execute(
        text(
            _CUSTOMER_DEPOSITS
            + """ WHERE user_id=:uid AND sandbox=:scope
        ORDER BY created_at DESC,id DESC LIMIT :limit OFFSET :offset
    """
        ),
        {
            "uid": action.profile.user_id,
            "scope": action.profile.trial,
            "limit": size + 1,
            "offset": (page - 1) * size,
        },
    )
    rows = [_deposit(row) for row in result.mappings()]
    return rows[:size], len(rows) > size


async def post_trade(
    action: CustomerAction,
    key: UUID,
    amount: int,
    balance: int,
    *,
    sandbox: bool,
    refund: bool = False,
) -> None:
    """سند خرید، برگشت همان خرید یا واریز تطبیق‌یافته در همین تراکنش."""
    if (
        type(amount) is not int
        or not amount
        or (action.profile.trial and not sandbox)
        or (refund and amount < 0)
    ):
        raise ValueError("Invalid posting")
    await action.db.execute(
        text("""
        INSERT INTO shop.journal(user_id,order_id,ton_invoice_id,refund_order_id,amount,balance_after,sandbox)
        VALUES (:uid,:order_id,:invoice_id,:refund_id,:amount,:balance,:test)
        """),
        {
            "uid": action.profile.user_id,
            "order_id": key if amount < 0 else None,
            "invoice_id": key if amount > 0 and not refund else None,
            "refund_id": key if refund else None,
            "amount": amount,
            "balance": balance + amount,
            "test": sandbox,
        },
    )


async def _post(
    action: CustomerAction,
    record: Deposit,
    transfer: str,
    actor: int | None,
    reason: str,
) -> State:
    db = action.db
    if action.profile.trial and not record.sandbox:
        raise PermissionError
    digest = transfer_key(record.method, transfer, sandbox=record.sandbox)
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
        raise DuplicateTransfer(used)
    allowed = {
        Method.MANUAL: (State.OPEN,),
        Method.CARD: (State.OPEN,)
        if record.sandbox and action.scope and action.scope.sandbox and actor is None
        else (State.REVIEW,),
        Method.GATEWAY: (State.SENDING, State.UNKNOWN),
    }
    if record.state not in allowed[record.method]:
        raise ConflictError
    wallet = await statement(action, sandbox=record.sandbox)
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
        INSERT INTO shop.journal(user_id,deposit_id,amount,balance_after,sandbox)
        VALUES (:uid,:id,:amount,:balance,:test)
    """),
        {
            "id": record.id,
            "amount": record.amount,
            "uid": record.user_id,
            "balance": wallet.balance + record.amount,
            "test": record.sandbox,
        },
    )
    return State.SETTLED


async def test_credit(action: CustomerAction, key: UUID, amount: int) -> Deposit:
    """تأیید شبیه‌ساز فقط در دفتر تمرین، بدون نمایش کارت، تأیید رسید یا تماس بیرونی."""
    if not action.scope or not action.profile.trial:
        raise PermissionError
    action.scope.require(True)
    record = await invoice(action, key, Method.CARD, amount)
    await _post(action, record, key.hex, None, "تسویه خودکار آزمایشی")
    return await get_deposit(action, key)


async def _staff_account(
    shop: Shop, db: AsyncConnection, actor: int, user_id: int, permission: Permission
) -> CustomerAction:
    (await shop.lock_policy(db)).require(actor, permission)
    policy = await load_policy(db)
    state = await control(db)
    scope = state.scope(shop, user_id)
    if state.quarantine:
        raise PermissionError
    if permission == Permission.REVIEW_RECEIPT:
        if actor == user_id:
            raise PermissionError
        # پرونده باز همیشه در دامنه ثبت‌شده تسویه می‌شود.
        return CustomerAction(db, await locked_profile(db, user_id), policy)
    if scope.sandbox:
        state.scope(shop, actor).require(True)
    if actor == user_id and not (scope.sandbox and actor == shop.owner_id):
        raise PermissionError
    return CustomerAction(
        db,
        await locked_profile(
            db, user_id, trial_owner_id=user_id if scope.sandbox else 0
        ),
        policy,
        scope,
    )


async def manual_credit(
    shop: Shop,
    actor: int,
    user_id: int,
    key: UUID,
    amount: int,
    transfer: str,
    reason: str,
    *,
    sales_revision: int | None = None,
) -> State:
    async with shop.engine.begin() as db:
        account = await _staff_account(
            shop, db, actor, user_id, Permission.MANUAL_CREDIT
        )
        if not account.scope:
            raise PermissionError
        account.scope.require(account.profile.trial, sales_revision)
        record = await _reserve(account, key, Method.MANUAL, amount, actor)
        return await _post(account, record, transfer, actor, reason)


async def _details(
    action: CustomerAction, key: UUID, amount: int, revision: int
) -> tuple[Deposit, bool]:
    record = await get_deposit(action, key)
    if (
        record.method != Method.CARD
        or type(amount) is not int
        or amount != record.amount
    ):
        raise ConflictError
    row = (
        await action.db.execute(
            text("""
        SELECT revision,issue FROM shop.receipts WHERE deposit_id=:key
    """),
            {"key": key},
        )
    ).one_or_none()
    if revision != (row.revision if row else 0):
        raise ConflictError
    return record, bool(row and row.issue)


async def discrepancy(
    shop: Shop,
    actor: int,
    user_id: int,
    key: UUID,
    *,
    amount: int,
    revision: int,
    reason: str,
    resolved: bool,
    bank_amount: int | None = None,
    transfer: str | None = None,
) -> str:
    async with shop.engine.begin() as db:
        if resolved:
            await owner_only(shop, db, actor)
        account = await _staff_account(
            shop, db, actor, user_id, Permission.REVIEW_RECEIPT
        )
        record, issue = await _details(account, key, amount, revision)
        if (
            record.state
            not in (State.REVIEW, State.REJECTED, State.EXPIRED, State.SETTLED)
            or issue != resolved
        ):
            raise ConflictError
        reference = (
            transfer_key(Method.CARD, transfer, sandbox=record.sandbox)
            if transfer
            else None
        )
        related = (
            await db.scalar(
                text("SELECT id FROM shop.deposits WHERE transfer=:ref"),
                {"ref": reference},
            )
            if reference
            else None
        )
        event = "resolved" if resolved else "issue"
        await record_event(
            db,
            key,
            actor,
            event,
            reason,
            issue=not resolved,
            related=related,
            bank_amount=bank_amount,
            bank_ref=reference,
        )
        return event


async def review(
    shop: Shop,
    actor: int,
    user_id: int,
    key: UUID,
    *,
    amount: int,
    revision: int,
    transfer: str | None,
    reason: str,
    bank_amount: int | None,
    matched: bool,
    resolved: bool,
) -> State:
    if transfer is None:
        if resolved is not True or matched or bank_amount is not None:
            raise ValueError("Funds must be accounted for")
    elif (
        matched is not True
        or type(bank_amount) is not int
        or bank_amount <= 0
        or resolved
    ):
        raise ValueError("Bank confirmation required")
    duplicate = None
    async with shop.engine.begin() as db:
        account = await _staff_account(
            shop, db, actor, user_id, Permission.REVIEW_RECEIPT
        )
        record, issue = await _details(account, key, amount, revision)
        if (
            issue
            or record.state != State.REVIEW
            or not await db.scalar(
                text(
                    "SELECT image IS NOT NULL FROM shop.receipts WHERE deposit_id=:key"
                ),
                {"key": key},
            )
        ):
            raise ConflictError
        if transfer is None:
            await db.execute(
                text("UPDATE shop.deposits SET state='rejected' WHERE id=:key"),
                {"key": key},
            )
            await _event(db, key, State.REJECTED, actor, reason)
            await record_event(db, key, actor, "rejected", reason)
            return State.REJECTED
        reference = transfer_key(Method.CARD, transfer, sandbox=record.sandbox)
        if bank_amount == amount:
            try:
                state = await _post(account, record, transfer, actor, reason)
            except DuplicateTransfer as exc:
                duplicate = exc
            else:
                await record_event(
                    db,
                    key,
                    actor,
                    "settled",
                    reason,
                    bank_amount=bank_amount,
                    bank_ref=reference,
                )
                return state
        await record_event(
            db,
            key,
            actor,
            "duplicate" if duplicate else "mismatch",
            reason,
            issue=True,
            related=duplicate.related if duplicate else None,
            bank_amount=bank_amount,
            bank_ref=reference,
        )
    # Persist the discrepancy before reporting a conflict to either client.
    if duplicate:
        raise duplicate
    raise ConflictError
