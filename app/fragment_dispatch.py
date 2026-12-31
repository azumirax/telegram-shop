"""ثبت پایدار پیش از ارسال. بازیابی فقط با استعلام مدرک همان خرید."""

import asyncio
from dataclasses import dataclass
from hashlib import sha256
from math import ceil
from typing import Protocol
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from app import orders
from app.customers import CustomerAction
from app.fragment_policy import PURCHASE_WALLET, audit, current, fault
from app.fragment_sales import Proposal, Sale, Sales
from app.fragment_source import Product
from app.orders import Stage
from app.sales_mode import control
from app.service_settings import trial_owner
from app.shop import ConflictError, Shop
from app.ton_allocation import allocate
from app.ton_queue import enqueue
from app.ton_sales import inventory
from app.wallet import _now


class MarketPort(Protocol):
    @property
    def shop(self) -> Shop: ...
    @property
    def sandbox(self) -> bool: ...
    def worker(self) -> "Dispatcher": ...
    async def quote(self, product: Product, *, myself: int | None) -> Proposal: ...
    async def verify(self, sale: Sale) -> None: ...
    async def process(self, worker: "Dispatcher", key: UUID) -> Stage: ...
    async def follow(self, worker: "Dispatcher", key: UUID) -> Stage: ...


async def release(
    account: CustomerAction, sale: Sale, reason: str, note: str = ""
) -> Stage:
    if sale.order.state != Stage.RESERVED:
        raise ConflictError
    await audit(
        account.db,
        sale.order.user_id,
        sale.order.id,
        reason,
        {"reason": note} if note else None,
    )
    return await orders.finish(
        account,
        sale.order,
        delivered=False,
        reason=reason,
        receipt=None,
        cost=0,
        fee=0,
        fee_units=0,
    )


def delivery(sale: Sale) -> bytes:
    # فقط در شبیه‌ساز. شامل شناسه پرداخت، سفارش، گیرنده، نوع، بسته و برندگان است.
    return sha256(b"sandbox:delivery:" + sale.digest).digest()


async def review_once(db: AsyncConnection, actor: int, key: UUID) -> None:
    """فقط زیر قفل همان سفارش، حتی پس از قطع فرایند پیش از اعلان."""
    if not await db.scalar(
        text("""SELECT EXISTS(SELECT FROM shop.fragment_audit
        WHERE order_id=:key AND reason='unknown')"""),
        {"key": key},
    ):
        await audit(db, actor, key, "unknown", alert=True)


async def settle(account: CustomerAction, sale: Sale, proof: bytes, paid: int) -> Stage:
    """فقط پس از تطبیق دو مدرک، زیر قفل همان سفارش."""
    if (
        (not sale.order.sandbox and sale.recipient is None)
        or sale.order.state != Stage.UNKNOWN
        or len(proof) != 32
        or type(paid) is not int
        or not 0 <= paid <= sale.offer.reserve
    ):
        raise ConflictError
    db = account.db
    await current(db, lock=True, sandbox=sale.order.sandbox)
    stock = await inventory(db, sale.wallet)
    cost, fee = stock.expense(sale.nano, paid)
    detail = await allocate(db, sale.wallet, cost, fee)
    earnings = None
    if sale.recipient:
        # ارزش موجودی مصرف‌شده با نرخ زمان صدور و کارمزد واقعی؛ بدون تماس با منبع.
        replacement = ceil(sale.offer.replacement_cost(sale.nano + paid))
        earnings = {
            "sale_profit": sale.order.total - replacement,
            "inventory_gain": replacement - cost - fee,
        }
        await enqueue(
            db,
            sale.order.user_id,
            "fragment_done",
            str(sale.order.id),
            f"fragment_done:{sale.order.id}",
        )
    await audit(db, sale.order.user_id, sale.order.id, "delivered")
    return await orders.finish(
        account,
        sale.order,
        delivered=True,
        reason="delivered",
        receipt=proof,
        cost=cost,
        fee=fee,
        fee_units=paid,
        breakdown=detail,
        earnings=earnings,
    )


async def lookup_allowed(db: AsyncConnection, key: UUID) -> bool:
    """ده بررسی خودکار در هر مرحله و یک نوبت اضافی به درخواست خصوصی مالک."""
    return bool(
        await db.scalar(
            text("""
        SELECT (count(*) FILTER (WHERE reason IN ('page_done','accepted'))=0
               AND greatest(count(*) FILTER (WHERE reason='customer_lookup'),
                            count(*) FILTER (WHERE reason='poll')) < 10)
            OR max(id) FILTER (WHERE reason='customer_recheck')
               > max(id) FILTER (WHERE reason IN ('customer_lookup','poll','page_done'))
        FROM shop.fragment_audit WHERE order_id=:key
          AND id>coalesce((SELECT max(id) FROM shop.fragment_audit
                    WHERE order_id=:key AND reason='customer_chain'),0)
    """),
            {"key": key},
        )
    )


async def wallet_busy(
    db: AsyncConnection,
    wallet: UUID = PURCHASE_WALLET,
    *,
    recovering: UUID | None = None,
) -> bool:
    """زیر قفل سیاست. فقط مصرف قطعی شماره کیف انتظار برای محصول را مستقل می‌کند."""
    return bool(
        await db.scalar(
            text("""
        SELECT EXISTS (
            SELECT FROM shop.fragment_sales s JOIN shop.orders o ON o.id=s.order_id
            WHERE s.wallet=:wallet AND (
                (o.state='reserved' AND o.id IS DISTINCT FROM CAST(:recovering AS uuid) AND EXISTS (
                    SELECT FROM shop.fragment_audit a WHERE a.order_id=o.id AND a.reason='preparing'
                )) OR (o.state='unknown' AND NOT EXISTS (
                    SELECT FROM shop.order_events e
                    JOIN shop.fragment_audit a ON a.order_id=e.order_id
                    LEFT JOIN shop.ton_simulated t ON t.payment_id=o.payment_id
                    WHERE e.order_id=o.id AND e.state='unknown' AND s.sandbox=o.sandbox
                        AND NOT (e.detail ? 'offline_attempt')
                        AND e.detail->>'fragment_wallet'=:name AND (
                            (s.recipient<>'customer' AND a.reason='transfer' AND a.actor=o.user_id
                              AND jsonb_typeof(e.detail->'seqno')='number'
                              AND e.reference=t.message AND t.fee<=s.fee_reserve
                              AND t.fee<=(e.detail->>'fee')::bigint)
                            OR (s.recipient='customer' AND a.reason='customer_chain'
                              AND EXISTS (SELECT FROM shop.fragment_audit b WHERE b.order_id=o.id
                                AND b.reason='customer_submit' AND b.actor=a.actor
                                AND b.detail->>'wallet'=:name
                                AND b.detail->'seqno'=e.detail->'customer_seqno'))
                        )
                ))
            )
        )
        """),
            {"wallet": wallet, "name": str(wallet), "recovering": recovering},
        )
    )


@dataclass(frozen=True)
class Dispatcher:
    shop: Shop
    sales: Sales
    market: MarketPort | None = None

    @property
    def actor(self) -> int:
        return self.shop.owner_id if self.market else self.shop.trial_owner_id

    async def account(self, db: AsyncConnection, key: UUID) -> CustomerAction:
        if (await control(db)).quarantine:
            raise PermissionError
        if self.market is None:
            await trial_owner(self.shop, db, self.actor)
        account = await orders.worker_account(db, key)
        if self.market is not None:
            if (
                self.market.shop is not self.shop
                or self.sales.customer_owner != self.actor
                or self.market.sandbox != self.sales.sandbox
                or (not self.market.sandbox and not self.shop.production_allowed)
            ):
                raise PermissionError
        elif account.profile.user_id != self.actor or self.sales.customer_owner:
            raise PermissionError
        return account

    async def claim(self, key: UUID) -> bool:
        if self.market is not None:
            raise PermissionError
        async with self.shop.engine.begin() as db:
            account = await self.account(db, key)
            version = await current(db, lock=True)
            try:
                sale = await self.sales.read(account, key)
            except ValueError:
                await fault(db, self.actor, key, security=True)
                return False
            if sale.order.state != Stage.RESERVED:
                return False
            now = await _now(db)
            if sale.order.expires_at <= now or sale.trial_invoice.valid_until <= int(
                now.timestamp()
            ):
                await release(account, sale, "expired")
                return False
            if not await version.accepts(db, sale.revision, sale.product.kind):
                await release(account, sale, "paused")
                return False
            if not sale.product.winners and not await orders.prepaid(db, sale.order):
                # رزرو پیش از ارتقا را بدون اجرای تازه و بدون برداشت می‌بندیم.
                await release(account, sale, "paused")
                return False
            if sale.needs_approval:
                return False
            if await wallet_busy(db):
                return False
            try:
                fresh, _ = await self.sales.recheck(db, version, sale)
            except (ValueError, ConflictError):
                await release(account, sale, "price")
                return False
            except OSError:
                # شکست منبع قیمت پیش از ارسال، هیچ تراکنشی در راه نیست.
                await release(account, sale, "unavailable")
                await fault(db, self.actor, key)
                return False
            seqno = int(
                await db.scalar(
                    text("""SELECT coalesce(max((detail->>'seqno')::bigint), -1)+1 FROM shop.order_events
            WHERE state='unknown' AND detail->>'fragment_wallet'=:wallet"""),
                    {"wallet": str(PURCHASE_WALLET)},
                )
            )
            if seqno >= 2**32:
                await fault(db, self.actor, key, security=True)
                return False
            await orders.mark_dispatch(
                db,
                sale.order,
                sale.digest,
                {
                    "fragment_wallet": str(PURCHASE_WALLET),
                    "seqno": seqno,
                    "fee": fresh.fee,
                },
            )
            return True

    async def simulate_once(self, key: UUID) -> None:
        """فقط یک بار بعد از commit قصد. روی مسیر استعلام هرگز صدا زده نمی‌شود."""
        async with self.shop.engine.begin() as db:
            account = await self.account(db, key)
            sale = await self.sales.read(account, key)
            v = await current(db, lock=True)
            if sale.order.state != Stage.UNKNOWN or not await v.accepts(
                db, sale.revision, sale.product.kind
            ):
                return
            event = (
                await db.execute(
                    text("""
             SELECT reference,detail FROM shop.order_events WHERE order_id=:key AND state='unknown'
            """),
                    {"key": key},
                )
            ).one()
            if "offline_attempt" in event.detail:
                return
            if sale.digest != event.reference:
                await fault(db, self.actor, key, security=True)
                return
            if sale.trial_invoice.valid_until <= int((await _now(db)).timestamp()):
                return
            # هزینه ساختگی متغیر زیر سقف، جدا از برآورد و ذخیره
            estimated = int(event.detail["fee"])
            paid = estimated - estimated // 10
            await db.execute(
                text("""
                INSERT INTO shop.ton_simulated(payment_id,message,fee) VALUES(:payment,:digest,:fee)
            """),
                {"payment": sale.order.payment_id, "digest": sale.digest, "fee": paid},
            )
            await audit(db, self.actor, key, "transfer")

    async def lookup(self, db: AsyncConnection, sale: Sale) -> bytes | None:
        # پاسخ قطعی محلی جدا از رخداد انتقال، از پیش در همان تمرین تایید می‌شود.
        proof: bytes | None = await db.scalar(
            text("""SELECT decode(detail->>'receipt','hex') FROM shop.fragment_audit
        WHERE order_id=:key AND reason='evidence'"""),
            {"key": sale.order.id},
        )

        return proof

    async def simulate_delivery(self, key: UUID) -> None:
        async with self.shop.engine.begin() as db:
            account = await self.account(db, key)
            sale = await self.sales.read(account, key)
            if sale.order.state == Stage.UNKNOWN and await db.scalar(
                text("""
                SELECT EXISTS(SELECT FROM shop.ton_simulated t JOIN shop.orders o USING(payment_id)
                    JOIN shop.order_events e ON e.order_id=o.id
                    WHERE t.payment_id=:payment AND t.message=:digest AND e.state='unknown'
                    AND NOT (e.detail ? 'offline_attempt'))
            """),
                {"payment": sale.order.payment_id, "digest": sale.digest},
            ):
                await audit(
                    db, self.actor, key, "evidence", {"receipt": delivery(sale).hex()}
                )

    async def status(self, key: UUID) -> Stage:
        if self.market is not None:
            return await self.market.follow(self, key)
        async with self.shop.engine.begin() as db:
            account = await self.account(db, key)
            order = await orders.get_order(account, key)
            if not order.service.startswith("fragment_"):
                raise PermissionError
            if order.state != Stage.UNKNOWN:
                return order.state
            try:
                sale = await self.sales.read(account, key)
            except ValueError:
                await fault(db, self.actor, key, security=True)
                return Stage.UNKNOWN
            transfer = (
                await db.execute(
                    text("""
            SELECT t.message,t.fee,e.reference,e.detail FROM shop.order_events e
            LEFT JOIN shop.ton_simulated t ON t.payment_id=:payment
            WHERE e.order_id=:key AND e.state='unknown'
            """),
                    {"payment": sale.order.payment_id, "key": key},
                )
            ).one()
            # حتی بعد از انقضا، نبود انتقال در شبیه‌ساز درباره امضاکننده چیزی ثابت نمی‌کند.
            if "offline_attempt" in transfer.detail:
                await review_once(db, self.actor, key)
                return Stage.UNKNOWN
            proof = await self.lookup(db, sale)
            if (
                transfer.reference != sale.digest
                or transfer.detail["fragment_wallet"] != str(PURCHASE_WALLET)
                or (
                    proof is not None
                    and (proof != delivery(sale) or not transfer.message)
                )
                or (
                    transfer.message
                    and (
                        transfer.message != sale.digest
                        or transfer.fee > sale.offer.reserve
                        or transfer.fee > transfer.detail["fee"]
                    )
                )
            ):
                await fault(db, self.actor, key, security=True)
                return Stage.UNKNOWN
            if proof is None:
                if transfer.message or sale.trial_invoice.valid_until > int(
                    (await _now(db)).timestamp()
                ):
                    await review_once(db, self.actor, key)
                    return Stage.UNKNOWN
                # فقط در شبیه‌ساز: نبود ارسال زیر همان قفل و پس از پایان مهلت، قطعی است.
                await fault(db, self.actor, key)
                return await orders.finish(
                    account,
                    order,
                    delivered=False,
                    reason="rejected",
                    receipt=None,
                    cost=0,
                    fee=0,
                    fee_units=0,
                )
            return await settle(account, sale, proof, transfer.fee)

    async def process(self, key: UUID) -> Stage:
        if self.market is not None:
            return await self.market.process(self, key)
        if await self.claim(key):
            try:
                await self.simulate_once(key)
                await self.simulate_delivery(key)
            except OSError:
                async with self.shop.engine.begin() as db:
                    await fault(db, self.actor, key)
                return Stage.UNKNOWN
        return await self.status(key)

    async def expire_unsent(self, action: CustomerAction, sale: Sale) -> Stage:
        """زیر قفل سفارش. حتی بدون نشست فقط نبود قطعی پخش و انقضای خود بسته معتبرند."""
        order = sale.order
        if order.sandbox or order.state != Stage.UNKNOWN or not sale.recipient:
            raise PermissionError
        db = action.db
        row = (
            await db.execute(
                text("""
                SELECT s.detail->>'digest' AS digest
                FROM shop.order_events e
                LEFT JOIN shop.fragment_audit s ON s.order_id=e.order_id AND s.reason='customer_submit'
                WHERE e.order_id=:key AND e.state='unknown'
                  AND (e.detail->>'customer_valid_until')::bigint <= extract(epoch FROM clock_timestamp())
                  AND NOT EXISTS (SELECT FROM shop.fragment_audit a WHERE a.order_id=e.order_id
                      AND a.reason IN ('customer_broadcast','customer_chain','transfer',
                                       'report_intent','accepted','customer_completion'))
                  AND (s.id IS NULL OR (s.actor=:actor AND EXISTS (
                      SELECT FROM shop.fragment_audit a WHERE a.order_id=e.order_id
                          AND a.reason='customer_sign' AND a.actor=:actor
                          AND a.id<s.id AND a.detail->>'digest'=encode(e.reference,'hex')
                  )))
                """),
                {"key": order.id, "actor": self.actor},
            )
        ).one_or_none()
        if row is None:
            await review_once(db, self.actor, order.id)
            return Stage.UNKNOWN
        if row.digest:
            await audit(
                db, self.actor, order.id, "customer_void", {"digest": row.digest}
            )
        return await orders.finish(
            action,
            order,
            delivered=False,
            reason="expired",
            receipt=None,
            cost=0,
            fee=0,
            fee_units=0,
        )

    async def _unreachable(self, key: UUID) -> None:
        """قطع سوکت پس از سفارش، مجوز پخش یا برگشت حدسی نیست."""
        async with self.shop.engine.begin() as db:
            account = await self.account(db, key)
            sale = await self.sales.read(account, key)
            if sale.order.state == Stage.RESERVED:
                # امضا تنها بعد از ثبت unknown مجاز است و دوباره همین ردیف را قفل می‌کند.
                scope = (await control(db)).scope(self.shop, sale.order.user_id)
                if (
                    not scope.enabled
                    or scope.sandbox != sale.order.sandbox
                    or scope.revision != sale.sales_revision
                ):
                    await release(account, sale, "paused")
            elif sale.order.state == Stage.UNKNOWN:
                if sale.order.sandbox:
                    await review_once(db, self.actor, key)
                else:
                    await self.expire_unsent(account, sale)

    async def pending(self, after: UUID | None) -> UUID | None:
        async with self.shop.engine.connect() as db:
            keys = (
                await db.scalars(
                    text("""
              SELECT o.id FROM shop.orders o JOIN shop.fragment_sales s ON s.order_id=o.id
              WHERE s.wallet=:wallet AND ((:customer AND s.recipient='customer')
                 OR (NOT :customer AND s.recipient<>'customer' AND o.user_id=:actor)) AND o.state IN ('reserved','unknown')
              AND (CAST(:after AS uuid) IS NULL OR o.id>:after) ORDER BY o.id LIMIT 25
            """),
                    {
                        "wallet": self.sales.wallet,
                        "actor": self.actor,
                        "after": after,
                        "customer": self.market is not None,
                    },
                )
            ).all()
        if self.market is None:
            for key in keys:
                await self.process(key)
        else:
            # محدودیت هم‌زمانی مستقل از قفل نوبت کیف و محدودیت نرخ نشست است.
            slots = asyncio.Semaphore(3)

            async def process_one(key: UUID) -> None:
                async with slots:
                    try:
                        await self.process(key)
                    except (ValueError, OSError, ConflictError):
                        await self._unreachable(key)

            await asyncio.gather(*(process_one(key) for key in keys))
        return keys[-1] if len(keys) == 25 else None
