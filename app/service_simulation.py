"""دو مسیر محلی برای تحویل ساختگی و بازیابی پاسخ گم‌شده. بدون شبکه یا امضا."""

import asyncio
import hashlib
import logging
import secrets
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from uuid import UUID

from pydantic import SecretStr
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncConnection

from app import orders
from app.fragment_dispatch import MarketPort
from app.private_data import PrivateData
from app.service_contracts import (
    samaritan_request,
    sample_response,
    telegram_request,
    verified,
)
from app.service_dispatch import Dispatcher, Evidence, Offer, Ticket
from app.service_sales import Sale, TrialSales
from app.shop import ConflictError, Shop
from app.wallet import _now

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Simulator:
    shop: Shop
    name: str
    sales: TrialSales

    async def prepare(self, sale: Sale) -> Offer:
        if (
            self.name != sale.policy.provider
            or not self.shop.trial_owner_id
            or sale.order.user_id != self.shop.trial_owner_id
            or not sale.order.sandbox
        ):
            raise PermissionError
        offer = Offer(
            Ticket.for_sale(sale),
            sale.item.units * sale.policy.unit_cost,
            sale.policy.fee,
            datetime.now(UTC) + timedelta(seconds=sale.policy.timeout_seconds),
        )

        if self.name == "trial-b":
            if sale.item.service == "stars":
                samaritan_request(offer, self.shop.trial_owner_id)
            elif sale.item.service in {"premium", "gift"}:
                telegram_request(sale.item)
        return offer

    async def _attempt(self, db: AsyncConnection, ticket: Ticket) -> Offer | None:
        key = await db.scalar(
            text("""
            SELECT id FROM shop.orders WHERE payment_id=:payment AND sandbox AND user_id=:actor
        """),
            {"payment": ticket.payment, "actor": self.shop.trial_owner_id},
        )
        if not key or not self.shop.trial_owner_id or self.name != ticket.provider:
            raise PermissionError
        account = await orders.worker_account(db, key)
        sale = await self.sales.read(account, key)
        if sale.order.state != orders.Stage.UNKNOWN or ticket != Ticket.for_sale(sale):
            return None
        row = (
            await db.execute(
                text("""
            SELECT detail,(detail->>'valid_until')::timestamptz AS deadline
            FROM shop.order_events WHERE order_id=:id AND state='unknown' AND reference=:ref
        """),
                {"id": key, "ref": ticket.payment.bytes},
            )
        ).one()
        return Offer(ticket, row.detail["cost"], row.detail["fee"], row.deadline)

    async def submit_once(self, offer: Offer) -> None:
        async with self.shop.engine.begin() as db:
            # همان قفل سفارش مانع رسیدن درخواست دیرهنگام پس از رد قطعی می‌شود.
            if (
                await self._attempt(db, offer.ticket) != offer
                or await _now(db) >= offer.valid_until
            ):
                return
            receipt = secrets.token_bytes(32)
            payment = offer.ticket.payment
            actor = self.shop.trial_owner_id
            response = sample_response(offer, actor, receipt)
            encrypted = (
                self.sales.data.encrypt(
                    response, purpose=f"service-evidence:{payment}", user_id=actor
                )
                if response
                else None
            )
            await db.execute(
                text("""
                INSERT INTO shop.service_simulated(payment_id,receipt,encrypted_response)
                VALUES (:payment,:receipt,:data) ON CONFLICT(payment_id) DO NOTHING
            """),
                {"payment": payment, "receipt": receipt, "data": encrypted},
            )
        if self.name == "trial-b":
            raise TimeoutError

    async def lookup(self, ticket: Ticket) -> Evidence | None:
        async with self.shop.engine.begin() as db:
            offer = await self._attempt(db, ticket)
            if offer is None:
                return None
            row = (
                await db.execute(
                    text("""
                SELECT receipt, encrypted_response FROM shop.service_simulated WHERE payment_id=:payment
            """),
                    {"payment": ticket.payment},
                )
            ).one_or_none()
            if row:
                receipt, encrypted = row
                actor = self.shop.trial_owner_id
                raw = (
                    self.sales.data.decrypt(
                        encrypted,
                        purpose=f"service-evidence:{ticket.payment}",
                        user_id=actor,
                    )
                    if encrypted
                    else None
                )
                if not verified(offer, actor, receipt, raw):
                    return None
                return Evidence(
                    ticket, "delivered", receipt, offer.cost, offer.fee, True
                )
            if await _now(db) < offer.valid_until:
                return None
            # فقط شبیه‌ساز محلی می‌تواند با قفل یکسان نبود ارسال و بسته بودن مهلت را اثبات کند.
            rejected = hashlib.sha256(b"trial-rejected" + ticket.payment.bytes).digest()
            return Evidence(ticket, "rejected", rejected, 0, 0, True)


async def serve_services(
    shop: Shop,
    data_key: SecretStr,
    *,
    market: MarketPort | None = None,
    live_market: MarketPort | None = None,
) -> None:
    async with asyncio.TaskGroup() as group:
        if shop.trial_owner_id:
            group.create_task(_legacy(shop, data_key))
        for supplier, sandbox in ((market, True), (live_market, False)):
            if supplier is not None:
                if supplier.shop is not shop or supplier.sandbox != sandbox:
                    raise PermissionError
                group.create_task(_customers(supplier))


async def _customers(market: MarketPort) -> None:
    worker = market.worker()
    cursor = None
    while True:
        try:
            cursor = await worker.pending(cursor)
        except (SQLAlchemyError, OSError, ConflictError, ValueError) as exc:
            logger.warning(
                "customer_queue_unavailable trial=%s type=%s",
                market.sandbox,
                type(exc).__name__,
            )
        await asyncio.sleep(2)


async def _legacy(shop: Shop, data_key: SecretStr) -> None:
    sales = TrialSales(PrivateData(data_key))
    worker = Dispatcher(
        shop.engine,
        sales,
        {name: Simulator(shop, name, sales) for name in ("trial-a", "trial-b")},
    )
    from app.fragment_dispatch import Dispatcher as Fragment
    from app.fragment_sales import Sales

    fragment = Fragment(shop, Sales(sales.data))
    fragment_cursor: UUID | None = None
    cursor: UUID | None = None
    while True:
        try:
            page = await worker.pending(after=cursor, actor=shop.trial_owner_id)
            for key in page:
                cursor = key
                await worker.process(key)
            fragment_cursor = await fragment.pending(fragment_cursor)
            if len(page) < 50:
                cursor = None
        except (
            SQLAlchemyError,
            OSError,
            ConflictError,
            PermissionError,
            ValueError,
        ) as exc:
            logger.warning("service_trial_unavailable type=%s", type(exc).__name__)
        await asyncio.sleep(2)
