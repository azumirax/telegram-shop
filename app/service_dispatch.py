"""مرز تامین آزمایشی. پس از ثبت قصد ارسال فقط استعلام همان پرداخت مجاز است."""

import asyncio
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Literal, Protocol
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from app import orders
from app.orders import Stage
from app.service_sales import Sale, Selection, TrialSales
from app.service_settings import load_settings
from app.ton_pricing import check_cost
from app.wallet import _now


@dataclass(frozen=True)
class Ticket:
    provider: str
    revision: int
    payment: UUID
    item: Selection

    @classmethod
    def for_sale(cls, sale: Sale) -> "Ticket":
        return cls(
            sale.policy.provider, sale.revision, sale.order.payment_id, sale.item
        )


@dataclass(frozen=True)
class Offer:
    ticket: Ticket
    cost: int
    fee: int
    valid_until: datetime

    def check(self, sale: Sale, now: datetime) -> None:
        if (
            self.ticket != Ticket.for_sale(sale)
            or self.valid_until.utcoffset() is None
            or now >= self.valid_until
        ):
            raise ValueError("Invalid offer")
        check_cost(sale.order.total, self.cost, self.fee, sale.policy)


@dataclass(frozen=True)
class Evidence:
    ticket: Ticket
    outcome: Literal["delivered", "rejected"]
    receipt: bytes
    cost: int
    fee: int
    final: bool

    def matches(self, sale: Sale, cost: int, fee: int) -> bool:
        if (
            self.final is not True
            or self.ticket != Ticket.for_sale(sale)
            or type(self.receipt) is not bytes
            or len(self.receipt) != 32
            or not any(self.receipt)
            or type(self.cost) is not int
            or type(self.fee) is not int
        ):
            return False
        # رد دائمی کلید، بدون هزینه و بدون امکان اجرای بعدی. پیدا نشدن مدرک نیست.
        if self.outcome == "rejected":
            return self.cost == self.fee == 0
        return self.outcome == "delivered" and (self.cost, self.fee) == (cost, fee)


class TrialProvider(Protocol):
    """prepare فقط خواندنی است. submit_once باید قیمت و انقضای پیشنهاد را الزام کند.
    lookup فقط مدرک مستقل، نهایی و مقید به همین درخواست را برمی‌گرداند.
    """

    @property
    def name(self) -> str: ...
    async def prepare(self, sale: Sale) -> Offer: ...
    async def submit_once(self, offer: Offer) -> None: ...
    async def lookup(self, ticket: Ticket) -> Evidence | None: ...


@dataclass(frozen=True)
class Dispatcher:
    engine: AsyncEngine
    sales: TrialSales
    providers: Mapping[str, TrialProvider]

    async def _claim(self, key: UUID, offer: Offer | None) -> bool:
        async with self.engine.begin() as db:
            account = await orders.worker_account(db, key)
            sale = await self.sales.read(account, key)
            if sale.order.state != Stage.RESERVED:
                return False
            version = await load_settings(db, sale.item.service)
            try:
                if version.revision != sale.revision or offer is None:
                    raise ValueError("Settings changed or provider unavailable")
                offer.check(sale, await _now(db))
            except ValueError:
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
                return False
            await orders.mark_dispatch(
                db,
                sale.order,
                sale.order.payment_id.bytes,
                {
                    "cost": offer.cost,
                    "fee": offer.fee,
                    "valid_until": offer.valid_until.isoformat(),
                },
            )
            return True

    async def _resolve(self, key: UUID, proof: Evidence) -> Stage:
        async with self.engine.begin() as db:
            account = await orders.worker_account(db, key)
            sale = await self.sales.read(account, key)
            if sale.order.state != Stage.UNKNOWN:
                return sale.order.state
            event = (
                await db.execute(
                    text("""
                SELECT reference,detail FROM shop.order_events
                WHERE order_id=:key AND state='unknown'
            """),
                    {"key": key},
                )
            ).one()
            if event.reference != sale.order.payment_id.bytes or not proof.matches(
                sale, event.detail["cost"], event.detail["fee"]
            ):
                return Stage.UNKNOWN
            # یک رسید تکراری مجوز برداشت از سفارش دیگری نیست.
            await db.execute(
                text(
                    "SELECT pg_advisory_xact_lock(hashtext('shop.service_receipt'),hashtext(:r))"
                ),
                {"r": proof.receipt.hex()},
            )
            if await db.scalar(
                text("SELECT EXISTS(SELECT FROM shop.order_results WHERE receipt=:r)"),
                {"r": proof.receipt},
            ):
                return Stage.UNKNOWN
            return await orders.finish(
                account,
                sale.order,
                delivered=proof.outcome == "delivered",
                reason=proof.outcome,
                receipt=proof.receipt,
                cost=proof.cost,
                fee=proof.fee,
                fee_units=0,
            )

    async def process(self, key: UUID) -> Stage:
        async with self.engine.begin() as db:
            account = await orders.worker_account(db, key)
            sale = await self.sales.read(account, key)
            if (
                sale.order.state == Stage.QUOTED
                and await _now(db) >= sale.order.expires_at
            ):
                return await orders.expire(account, sale.order)
        stage = sale.order.state
        if stage not in (Stage.RESERVED, Stage.UNKNOWN):
            return stage
        provider = self.providers.get(sale.policy.provider)
        if provider is None or provider.name != sale.policy.provider:
            return stage
        timeout = sale.policy.timeout_seconds
        if stage == Stage.RESERVED:
            try:
                async with asyncio.timeout(timeout):
                    offer = await provider.prepare(sale)
            except (OSError, ValueError):
                # این استعلام هیچ اثر خارجی ندارد. فقط برنده قفل می‌تواند رزرو را آزاد کند.
                offer = None
            if not await self._claim(key, offer):
                async with self.engine.begin() as db:
                    account = await orders.worker_account(db, key)
                    return (await orders.get_order(account, key)).state
            assert offer is not None
            try:
                async with asyncio.timeout(timeout):
                    await provider.submit_once(offer)
            except (OSError, ValueError):
                # حتی پس از قطع پاسخ فقط وضعیت کلید ثبت‌شده خوانده می‌شود.
                return Stage.UNKNOWN
        try:
            async with asyncio.timeout(timeout):
                proof = await provider.lookup(Ticket.for_sale(sale))
        except (OSError, ValueError):
            return Stage.UNKNOWN
        return await self._resolve(key, proof) if proof else Stage.UNKNOWN

    async def pending(self, *, actor: int, after: UUID | None = None) -> list[UUID]:
        """صفحه‌بندی برای جلوگیری از سد شدن صف توسط نتیجه‌های قدیمی نامعلوم."""
        async with self.engine.connect() as db:
            return list(
                await db.scalars(
                    text("""
                SELECT o.id FROM shop.orders o JOIN shop.service_sales s ON s.order_id=o.id
                WHERE o.sandbox AND o.user_id=:actor AND (o.state IN ('reserved','unknown') OR (o.state='quoted' AND o.expires_at<=clock_timestamp()))
                AND (CAST(:cursor AS uuid) IS NULL OR o.id>:cursor)
                ORDER BY o.id LIMIT 50
            """),
                    {"cursor": after, "actor": actor},
                )
            )
