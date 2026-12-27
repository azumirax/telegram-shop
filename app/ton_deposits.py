"""فاکتور و تطبیق واریز آزمایشی. فقط ورودی داخلی شبیه‌ساز، بدون اتصال شبکه."""

import hashlib
import re
import secrets
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Annotated, Self
from uuid import UUID

from pydantic import ConfigDict, Field, model_validator
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from app.customers import CustomerAction, locked_profile
from app.rules import RuleModel, load_policy, owner_only
from app.shop import ConflictError, Shop
from app.ton_address import account_id
from app.ton_pricing import NANO, Instant, Nonnegative, Positive, RateBook, Rates
from app.ton_queue import enqueue
from app.ton_settings import TonSettings, load_settings
from app.wallet import State, post_trade, statement

_ZERO = bytes(32)
Hash = Annotated[bytes, Field(min_length=32, max_length=32, repr=False)]


def _account(address: str) -> bytes:
    return hashlib.sha256(account_id(address, testnet=True)).digest()


class TestWallet(RuleModel):
    """نشانی ثابت آزمایشی از تنظیمات خصوصی شبیه‌ساز می‌آید."""

    id: UUID
    address: str = Field(repr=False)

    @model_validator(mode="after")
    def validate_address(self) -> Self:
        _account(self.address)
        return self


@dataclass(frozen=True)
class Invoice:
    id: UUID
    wallet: UUID
    account: bytes = field(repr=False)
    user_id: int = field(repr=False)
    memo: str = field(repr=False)
    nano: int
    amount: int
    created_at: datetime
    expires_at: datetime
    state: State


# The reader already resolved the exact memo into invoice_id. A customer
# receipt also requires the matching final amount, wallet and journal credit.
CUSTOMER_CREDIT = """
    SELECT 1 FROM shop.ton_incoming t
    JOIN shop.journal j ON j.ton_invoice_id=t.invoice_id
    WHERE t.invoice_id=i.id AND t.wallet=i.wallet AND t.nano=i.nano
      AND t.outcome='credited' AND j.user_id=i.user_id AND j.sandbox=i.sandbox
      AND j.amount=i.amount
"""
# The importer must continue to reject a duplicate even under ledger drift.
_ANY_CREDIT = (
    "SELECT 1 FROM shop.ton_incoming t WHERE t.invoice_id=i.id AND t.outcome='credited'"
)

_READ = """
    SELECT i.id,i.wallet,i.account,i.user_id,i.memo,i.nano,i.amount,
           i.created_at,i.expires_at,
           CASE WHEN EXISTS ({credit})
                THEN 'settled'
                WHEN EXISTS (SELECT 1 FROM shop.ton_incoming t WHERE t.invoice_id=i.id)
                THEN 'review'
                WHEN i.expires_at<=clock_timestamp() THEN 'expired'
                ELSE 'open' END AS state
    FROM shop.ton_invoices i WHERE i.sandbox
"""


async def _lookup(
    db: AsyncConnection,
    *,
    memo: str | None = None,
    key: UUID | None = None,
    user: int | None = None,
) -> Invoice | None:
    result = await db.execute(
        text(
            _READ.format(credit=_ANY_CREDIT if memo is not None else CUSTOMER_CREDIT)
            + (
                " AND i.memo=:memo"
                if memo is not None
                else " AND i.id=:id AND i.user_id=:user"
            )
        ),
        {"memo": memo} if memo is not None else {"id": key, "user": user},
    )
    row = result.one_or_none()
    if row is None:
        return None
    return Invoice(
        row.id,
        row.wallet,
        row.account,
        row.user_id,
        row.memo,
        row.nano,
        row.amount,
        row.created_at,
        row.expires_at,
        State(row.state),
    )


async def get_invoice(action: CustomerAction, key: UUID) -> Invoice | None:
    if not action.profile.trial:
        raise PermissionError
    return await _lookup(action.db, key=key, user=action.profile.user_id)


def _credit(nano: int, rates: Rates, settings: TonSettings, now: datetime) -> int:
    if not settings.deposit_enabled or settings.pricing is None:
        raise PermissionError
    rates.require_live(now, settings.pricing)
    if (
        type(nano) is not int
        or settings.deposit_min_nano is None
        or settings.deposit_max_nano is None
        or not settings.deposit_min_nano
        <= nano
        <= min(settings.deposit_max_nano, rates.max_nano)
    ):
        raise ValueError("Invalid TON deposit amount")
    # One downward rounding in toman, without the sales markup.
    amount = (rates.base * nano) // NANO
    if not 0 < amount < 2**63:
        raise ValueError("Invalid deposit credit")
    return amount


async def invoice(
    action: CustomerAction,
    key: UUID,
    wallet: TestWallet,
    *,
    nano: int,
    market: RateBook,
    signer_memo: str | None = None,
) -> Invoice:
    if signer_memo is not None and not re.fullmatch("[A-F0-9]{32}", signer_memo):
        raise ValueError("Invalid testnet memo")
    prior = await get_invoice(action, key)
    account = _account(wallet.address)
    if prior is not None:
        if (
            (prior.wallet, prior.account, prior.nano)
            != (
                wallet.id,
                account,
                nano,
            )
            or type(nano) is not int
            or (signer_memo is not None and prior.memo != signer_memo)
        ):
            raise ConflictError
        return prior
    from app.ton_wallets import require_current

    await require_current(action, wallet)
    current = await load_settings(action.db)
    duration = current.value.deposit_seconds
    if (
        duration is None
        or not current.value.deposit_enabled
        or current.value.pricing is None
    ):
        raise PermissionError
    now: datetime = (
        await action.db.execute(text("SELECT clock_timestamp()"))
    ).scalar_one()
    rates = market.current(current.value.pricing)
    amount = _credit(nano, rates, current.value, now)
    record = Invoice(
        key,
        wallet.id,
        account,
        action.profile.user_id,
        signer_memo or secrets.token_hex(16).upper(),
        nano,
        amount,
        now,
        now + timedelta(seconds=duration),
        State.OPEN,
    )
    await action.db.execute(
        text("""
            INSERT INTO shop.ton_invoices
                (id,sandbox,user_id,wallet,revision,memo,account,nano,amount,created_at,expires_at,rates)
            VALUES (:key,true,:uid,:wallet,:revision,:memo,:account,:nano,:amount,:now,:expires,
                    CAST(:rates AS jsonb))
        """),
        {
            "key": key,
            "uid": record.user_id,
            "wallet": wallet.id,
            "revision": current.revision,
            "memo": record.memo,
            "account": account,
            "nano": nano,
            "amount": amount,
            "now": now,
            "expires": record.expires_at,
            "rates": rates.model_dump_json(),
        },
    )
    return record


class Incoming(RuleModel):
    """خروجی نرمال شبیه‌ساز زنجیره پس از بازسازی بایت‌های بدنه پیام."""

    model_config = ConfigDict(revalidate_instances="always")
    tx: Hash
    position: Positive
    previous_position: Nonnegative
    previous_tx: Hash
    destination: str = Field(repr=False)
    body: bytes = Field(repr=False)
    received_at: Instant
    nano: Positive
    testnet: bool
    final: bool
    internal: bool
    native: bool
    success: bool
    bounced: bool

    @model_validator(mode="after")
    def check_chain(self) -> Self:
        if (
            not self.testnet
            or self.position <= self.previous_position
            or ((self.previous_position == 0) != (self.previous_tx == _ZERO))
            or self.tx in (_ZERO, self.previous_tx)
        ):
            raise ValueError("Invalid testnet transaction")
        return self

    @property
    def memo(self) -> str | None:
        if not re.fullmatch(rb"\x00{4}[0-9A-F]{32}", self.body):
            return None
        return self.body[4:].decode("ascii")


class Outcome(StrEnum):
    CREDITED = "credited"
    MEMO = "memo"
    AMOUNT = "amount"
    LATE = "late"
    EARLY = "early"
    DESTINATION = "destination"
    DUPLICATE = "duplicate"
    INVALID = "invalid"


def _match(wallet: TestWallet, event: Incoming, record: Invoice | None) -> Outcome:
    if not event.final:
        raise ConflictError
    if not event.internal or not event.native or not event.success or event.bounced:
        return Outcome.INVALID
    try:
        destination = _account(event.destination)
    except ValueError:
        return Outcome.DESTINATION
    if destination != _account(wallet.address):
        return Outcome.DESTINATION
    if record is None or record.memo != event.memo:
        return Outcome.MEMO
    if record.wallet != wallet.id or record.account != destination:
        return Outcome.DESTINATION
    if record.state == State.SETTLED:
        return Outcome.DUPLICATE
    # Neither observation time nor local invoice status proves a late payment.
    if event.received_at < record.created_at:
        return Outcome.EARLY
    if event.received_at >= record.expires_at:
        return Outcome.LATE
    if record.nano != event.nano:
        return Outcome.AMOUNT
    return Outcome.CREDITED


@dataclass(frozen=True)
class Cursor:
    position: int = 0
    tx: bytes = field(default=_ZERO, repr=False)

    def follows(self, event: Incoming) -> bool:
        return (event.previous_position, event.previous_tx) == (self.position, self.tx)


async def _cursor(db: AsyncConnection, wallet: UUID) -> Cursor:
    row = (
        await db.execute(
            text("SELECT position,tx FROM shop.ton_cursors WHERE wallet=:wallet"),
            {"wallet": wallet},
        )
    ).one_or_none()
    return Cursor() if row is None else Cursor(row.position, row.tx)


async def checkpoint(shop: Shop, wallet: TestWallet) -> Cursor:
    if not shop.trial_owner_id:
        raise PermissionError
    async with shop.engine.connect() as db:
        return await _cursor(db, wallet.id)


async def _record(
    db: AsyncConnection, shop: Shop, wallet: TestWallet, event: Incoming
) -> Outcome:
    record = await _lookup(db, memo=event.memo) if event.memo is not None else None
    outcome = _match(wallet, event, record)
    action = None
    balance = 0
    if outcome == Outcome.CREDITED:
        assert record is not None
        policy = await load_policy(db)
        profile = await locked_profile(
            db, record.user_id, trial_owner_id=shop.trial_owner_id
        )
        action = CustomerAction(db, profile, policy)
        before = await statement(action, sandbox=True)
        if not before.matches:
            raise ConflictError
        balance = before.balance
    await db.execute(
        text("""
            INSERT INTO shop.ton_incoming(tx,wallet,position,invoice_id,nano,received_at,outcome)
            VALUES (:tx,:wallet,:position,:invoice,:nano,:received,:outcome)
        """),
        {
            "tx": event.tx,
            "wallet": wallet.id,
            "position": event.position,
            "invoice": record.id if record else None,
            "nano": event.nano,
            "received": event.received_at,
            "outcome": outcome.value,
        },
    )
    if action is not None and record is not None:
        await post_trade(action, record.id, record.amount, balance, sandbox=True)
    await enqueue(
        db, shop.trial_owner_id, outcome.value, event.tx.hex(), "in:" + event.tx.hex()
    )
    return outcome


async def apply_incoming(
    shop: Shop, wallet: TestWallet, event: Incoming, *, advance: bool = False
) -> Outcome:
    """استعلام تکی مسیر مشترک را اجرا می‌کند. فقط بازخوانی پیوسته نشانگر را جلو می‌برد."""
    if not shop.trial_owner_id:
        raise PermissionError
    event = Incoming.model_validate(event)
    if not event.final:
        raise ConflictError
    async with shop.engine.begin() as db:
        # Fixed lock order. A wallet can have no previous cursor or invoices.
        await db.execute(
            text(
                "SELECT pg_advisory_xact_lock(hashtext('shop.ton_cursors'),hashtext(:wallet))"
            ),
            {"wallet": str(wallet.id)},
        )
        await db.execute(
            text(
                "SELECT pg_advisory_xact_lock(hashtext('shop.ton_incoming'),hashtext(:tx))"
            ),
            {"tx": event.tx.hex()},
        )
        cursor = await _cursor(db, wallet.id)
        advancing = advance and event.position > cursor.position
        # A prior individual check may already have stored an intervening row.
        if advancing and (
            not cursor.follows(event)
            or await db.scalar(
                text("""SELECT EXISTS (SELECT 1 FROM shop.ton_incoming
                          WHERE wallet=:wallet AND position>:start AND position<:end)"""),
                {"wallet": wallet.id, "start": cursor.position, "end": event.position},
            )
        ):
            raise ConflictError
        if (
            event.received_at
            > (await db.execute(text("SELECT clock_timestamp()"))).scalar_one()
        ):
            raise ConflictError
        stored = (
            await db.execute(
                text("""SELECT tx,wallet,position,nano,received_at,outcome
                    FROM shop.ton_incoming WHERE tx=:tx OR
                    (wallet=:wallet AND position=:position) LIMIT 1"""),
                {"tx": event.tx, "wallet": wallet.id, "position": event.position},
            )
        ).one_or_none()
        if stored is not None:
            if (
                stored.tx,
                stored.wallet,
                stored.position,
                stored.nano,
                stored.received_at,
            ) != (
                event.tx,
                wallet.id,
                event.position,
                event.nano,
                event.received_at,
            ):
                raise ConflictError
            outcome = Outcome(stored.outcome)
        else:
            if event.position <= cursor.position:
                raise ConflictError
            outcome = await _record(db, shop, wallet, event)
        if advancing:
            await db.execute(
                text("""INSERT INTO shop.ton_cursors(wallet,position,tx)
                        VALUES (:wallet,:position,:tx)
                        ON CONFLICT (wallet) DO UPDATE
                        SET position=EXCLUDED.position,tx=EXCLUDED.tx"""),
                {"wallet": wallet.id, "position": event.position, "tx": event.tx},
            )
        return outcome


async def replay(
    shop: Shop, wallet: TestWallet, events: Iterable[Incoming]
) -> list[Outcome]:
    """هر گام جداگانه اتمیک است. سابقه ناقص یا بدون ورودی مثبت نیاز به بررسی دارد."""
    return [await apply_incoming(shop, wallet, event, advance=True) for event in events]


@dataclass(frozen=True)
class Reconciliation:
    credited_nano: int
    review_nano: int
    excluded_nano: int
    credited_toman: int
    journal_toman: int
    differences: int

    @property
    def matches(self) -> bool:
        return self.differences == 0 and self.credited_toman == self.journal_toman


async def reconcile(shop: Shop, actor: int, wallet: TestWallet) -> Reconciliation:
    async with shop.engine.begin() as db:
        await owner_only(shop, db, actor)
        row = (
            await db.execute(
                text("""
                SELECT coalesce(sum(t.nano) FILTER (WHERE t.outcome='credited'),0),
                       coalesce(sum(t.nano) FILTER (WHERE t.outcome NOT IN
                              ('credited','destination','invalid')),0),
                       coalesce(sum(t.nano) FILTER (WHERE t.outcome IN ('destination','invalid')),0),
                       coalesce(sum(i.amount),0), coalesce(sum(j.amount),0),
                       count(*) FILTER (WHERE t.outcome='credited' AND
                         (j.id IS NULL OR i.amount<>j.amount OR i.user_id<>j.user_id OR NOT j.sandbox
                          OR i.nano<>t.nano OR i.wallet<>t.wallet))
                FROM shop.ton_incoming t
                LEFT JOIN shop.ton_invoices i ON i.id=t.invoice_id AND t.outcome='credited'
                LEFT JOIN shop.journal j ON j.ton_invoice_id=i.id
                WHERE t.wallet=:wallet
            """),
                {"wallet": wallet.id},
            )
        ).one()
        return Reconciliation(*(int(value) for value in row))


@dataclass(frozen=True)
class Review:
    tx: bytes = field(repr=False)
    invoice_id: UUID | None
    received_at: datetime
    nano: int
    outcome: Outcome


async def review_queue(
    shop: Shop, actor: int, wallet: TestWallet, *, page: int = 1, size: int = 20
) -> list[Review]:
    if not 1 <= page <= 1_000_000 or not 1 <= size <= 30:
        raise ValueError("Invalid page")
    async with shop.engine.begin() as db:
        await owner_only(shop, db, actor)
        rows = await db.execute(
            text("""SELECT tx,invoice_id,received_at,nano,outcome FROM shop.ton_incoming
                    WHERE wallet=:wallet AND outcome<>'credited'
                    ORDER BY position DESC LIMIT :size OFFSET :offset"""),
            {"wallet": wallet.id, "size": size, "offset": (page - 1) * size},
        )
        return [
            Review(
                row.tx, row.invoice_id, row.received_at, row.nano, Outcome(row.outcome)
            )
            for row in rows
        ]
