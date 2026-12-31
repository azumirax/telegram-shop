"""پردازشگر سفارش آزمایشی. پس از مرز ارسال فقط استعلام همان پیام مجاز است."""

import asyncio
from dataclasses import dataclass
from datetime import datetime
from typing import Literal, Protocol
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from app import fragment_policy, orders
from app.orders import Stage
from app.shop import ConflictError
from app.ton_address import account_id
from app.ton_allocation import allocate
from app.ton_queue import enqueue
from app.ton_sales import Sale, TrialSales, check_risk, inventory
from app.ton_settings import load_settings
from app.wallet import _now


@dataclass(frozen=True, repr=False)
class Prepared:
    wallet: UUID
    payment: UUID
    destination: str
    memo: str
    nano: int
    fee_nano: int
    seqno: int
    valid_until: datetime
    message: bytes
    testnet: bool

    def check(self, sale: Sale, now: datetime) -> None:
        if (
            self.testnet is not True
            or self.wallet != sale.wallet
            or self.payment != sale.order.payment_id
            or self.destination != sale.address
            or self.memo != sale.memo
            or type(self.nano) is not int
            or self.nano != sale.price.nano
            or type(self.seqno) is not int
            or not 0 <= self.seqno < 2**32
            or self.valid_until.utcoffset() is None
            or self.valid_until <= now
            or type(self.message) is not bytes
            or len(self.message) != 32
            or not any(self.message)
        ):
            raise ValueError("Invalid prepared transfer")


@dataclass(frozen=True, repr=False)
class Evidence:
    wallet: UUID
    payment: UUID
    message: bytes
    testnet: bool
    final: bool
    outcome: Literal["delivered", "not_sent", "bounced"]
    receipt: bytes
    fee_nano: int
    destination: str
    memo: str
    nano: int
    outgoing: bytes | None
    incoming: bytes | None
    native: bool
    history_through: datetime | None = None

    def matches(self, sale: Sale, message: bytes) -> bool:
        if (
            self.final is not True
            or self.testnet is not True
            or self.native is not True
            or self.payment != sale.order.payment_id
            or self.wallet != sale.wallet
            or type(self.message) is not bytes
            or self.message != message
            or type(self.receipt) is not bytes
            or len(self.receipt) != 32
            or not any(self.receipt)
            or type(self.fee_nano) is not int
            or self.fee_nano < 0
            or type(self.nano) is not int
            or self.memo != sale.memo
        ):
            return False
        try:
            if account_id(self.destination, testnet=True) != account_id(
                sale.address, testnet=True
            ):
                return False
        except ValueError:
            return False
        if self.outcome == "not_sent":
            return self.outgoing is None and self.incoming is None and self.nano == 0
        return (
            self.outcome in ("delivered", "bounced")
            and self.nano == sale.price.nano
            and type(self.outgoing) is bytes
            and len(self.outgoing) == 32
            and any(self.outgoing)
            and type(self.incoming) is bytes
            and self.incoming == self.outgoing
        )


class TrialTransport(Protocol):
    """prepare نباید پخش کند. نتیجه قطعی فقط از پیگیری مستقل پیام در شبکه آزمایشی."""

    async def prepare(self, sale: Sale) -> Prepared: ...
    async def broadcast_once(self, prepared: Prepared) -> None: ...
    async def lookup(self, sale: Sale, message: bytes) -> Evidence | None: ...


@dataclass(frozen=True)
class Dispatcher:
    engine: AsyncEngine
    sales: TrialSales
    transport: TrialTransport
    timeout_seconds: int

    async def _claim(self, key: UUID, prepared: Prepared) -> bool:
        async with self.engine.begin() as db:
            account = await orders.worker_account(db, key)
            sale = await self.sales.read(account, key)
            if sale.order.state != Stage.RESERVED or await fragment_policy.emergency(
                db
            ):
                return False
            settings = await load_settings(db)
            stock = await inventory(db, sale.wallet)
            if await db.scalar(
                text("""
                SELECT EXISTS(SELECT 1 FROM shop.ton_sales s JOIN shop.orders o ON o.id=s.order_id
                    WHERE s.wallet=:wallet AND o.state='unknown')
            """),
                {"wallet": sale.wallet},
            ):
                return False
            now = await _now(db)
            try:
                prepared.check(sale, now)
                if settings.revision != sale.revision:
                    raise ValueError("Policy changed")
                rates = self.sales.rates.current(sale.price.policy)
                check_risk(
                    stock,
                    sale.price,
                    rates,
                    settings.value,
                    now,
                    prepared.fee_nano,
                    reserved=True,
                )
            except (ValueError, PermissionError, ConflictError):
                await orders.finish(
                    account,
                    sale.order,
                    delivered=False,
                    reason="preflight_failed",
                    receipt=None,
                    cost=0,
                    fee=0,
                    fee_units=0,
                )
                await enqueue(
                    db, sale.order.user_id, "failed", str(key), f"failed:{key}"
                )
                return False
            reused = await db.scalar(
                text("""
                SELECT EXISTS(SELECT 1 FROM shop.order_events e JOIN shop.ton_sales s ON s.order_id=e.order_id
                    WHERE s.wallet=:wallet AND e.state='unknown' AND
                    CAST(e.detail->>'seqno' AS bigint)>=:seqno AND
                    (e.detail->>'valid_until')::timestamptz>clock_timestamp())
            """),
                {"wallet": sale.wallet, "seqno": prepared.seqno},
            )
            if reused:
                return False
            await orders.mark_dispatch(
                db,
                sale.order,
                prepared.message,
                {
                    "seqno": prepared.seqno,
                    "valid_until": prepared.valid_until.isoformat(),
                    "fee_nano": prepared.fee_nano,
                    "rates": rates.model_dump(mode="json"),
                },
            )
            await enqueue(db, sale.order.user_id, "unknown", str(key), f"unknown:{key}")
        return True

    async def _resolve(self, key: UUID, result: Evidence) -> Stage:
        async with self.engine.begin() as db:
            account = await orders.worker_account(db, key)
            sale = await self.sales.read(account, key)
            if sale.order.state != Stage.UNKNOWN:
                return sale.order.state
            attempt = (
                await db.execute(
                    text("""
                SELECT reference,(detail->>'valid_until')::timestamptz AS deadline
                FROM shop.order_events WHERE order_id=:id AND state='unknown'
            """),
                    {"id": key},
                )
            ).one()
            if not attempt.reference or not result.matches(sale, attempt.reference):
                return Stage.UNKNOWN
            # A timeout or a negative lookup before expiry is not final proof.
            if result.outcome == "not_sent" and (
                result.history_through is None
                or result.history_through.utcoffset() is None
                or not attempt.deadline <= result.history_through <= await _now(db)
            ):
                return Stage.UNKNOWN
            stock = await inventory(db, sale.wallet)
            delivered = result.outcome == "delivered"
            cost, fee = stock.expense(
                sale.price.nano if delivered else 0, result.fee_nano
            )
            stage = await orders.finish(
                account,
                sale.order,
                delivered=delivered,
                reason=result.outcome,
                receipt=result.receipt,
                cost=cost,
                fee=fee,
                fee_units=result.fee_nano,
                breakdown=await allocate(db, sale.wallet, cost, fee),
            )

            await enqueue(
                db, sale.order.user_id, stage.value, str(key), f"{stage.value}:{key}"
            )
            return stage

    async def process(self, key: UUID) -> Stage:
        async with self.engine.begin() as db:
            account = await orders.worker_account(db, key)
            sale = await self.sales.read(account, key)
            message = await db.scalar(
                text("""
                SELECT reference FROM shop.order_events WHERE order_id=:id AND state='unknown'
            """),
                {"id": key},
            )
        state = sale.order.state
        try:
            if state == Stage.RESERVED:
                async with asyncio.timeout(self.timeout_seconds):
                    prepared = await self.transport.prepare(sale)
                if not await self._claim(key, prepared):
                    async with self.engine.begin() as db:
                        account = await orders.worker_account(db, key)
                        return (await orders.get_order(account, key)).state
                # The durable unknown event with its message identifier has committed.
                state = Stage.UNKNOWN
                message = prepared.message
                # توقف پس از ثبت قصد هم فقط اجازه پیگیری همان پیام را می‌دهد.
                async with self.engine.connect() as db:
                    if await fragment_policy.emergency(db):
                        return Stage.UNKNOWN
                async with asyncio.timeout(self.timeout_seconds):
                    await self.transport.broadcast_once(prepared)
            if state != Stage.UNKNOWN or not message:
                return state
            async with asyncio.timeout(self.timeout_seconds):
                result = await self.transport.lookup(sale, message)
        except OSError:
            return state
        if result is None:
            return Stage.UNKNOWN
        return await self._resolve(key, result)

    async def recover_one(self) -> Stage | None:
        async with self.engine.connect() as db:
            key = await db.scalar(
                text("""
                SELECT o.id FROM shop.orders o JOIN shop.ton_sales s ON o.id=s.order_id
                WHERE s.wallet=:wallet AND o.state IN ('reserved','unknown')
                ORDER BY (o.state='unknown') DESC,o.created_at,o.id LIMIT 1
            """),
                {"wallet": self.sales.wallet},
            )
        return await self.process(key) if key else None
