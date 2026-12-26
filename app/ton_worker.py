"""پردازش مالک آزمایشی. بدون دسترسی به کلید، صرافی یا شبکه پرداخت."""

import asyncio
import json
import logging
from dataclasses import asdict
from time import monotonic

from aiogram import Bot
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from app import orders
from app.shop import ConflictError, Shop
from app.ton_deposits import reconcile
from app.ton_dispatch import Dispatcher
from app.ton_notices import deliver_next
from app.ton_queue import enqueue
from app.ton_reports import summary
from app.ton_runtime import SALE_WALLET, TonRuntime
from app.ton_settings import load_settings
from app.ton_simulation import Simulator
from app.ton_wallets import Reader, observe, receivers

logger = logging.getLogger(__name__)


async def audit(shop: Shop, runtime: TonRuntime) -> bool:
    actor = shop.trial_owner_id
    sales = await summary(shop, actor, SALE_WALLET)
    async with shop.engine.connect() as db:
        targets = await receivers(db, runtime.receiver)
    reports = [await reconcile(shop, actor, target) for target in targets]
    deposits = {
        key: sum(asdict(report)[key] for report in reports)
        for key in asdict(reports[0])
    }
    ok = sales.matches and all(report.matches for report in reports)
    async with shop.engine.begin() as db:
        last = (
            await db.execute(
                text("""
            SELECT at,matched,low_stock,(at AT TIME ZONE 'Asia/Tehran')::date
                <(clock_timestamp() AT TIME ZONE 'Asia/Tehran')::date AS new_day
            FROM shop.ton_checks ORDER BY at DESC LIMIT 1
        """)
            )
        ).one_or_none()
        if (
            not last
            or last.new_day
            or (ok, sales.low_stock) != (last.matched, last.low_stock)
        ):
            at = await db.scalar(
                text("""
                INSERT INTO shop.ton_checks(matched,low_stock,totals)
                VALUES(:ok,:low,CAST(:totals AS jsonb)) RETURNING at
            """),
                {
                    "ok": ok,
                    "low": sales.low_stock,
                    "totals": json.dumps(
                        {"sales": asdict(sales), "deposits": deposits}
                    ),
                },
            )
            if not ok:
                await enqueue(
                    db, actor, "mismatch", str(sales.available), f"mismatch:{at}"
                )
            if sales.low_stock and (not last or not last.low_stock):
                await enqueue(db, actor, "low", str(sales.available), f"low:{at}")
    return ok


async def expire_one(shop: Shop) -> None:
    async with shop.engine.begin() as db:
        key = await db.scalar(
            text("""
            SELECT o.id FROM shop.orders o JOIN shop.ton_sales s ON s.order_id=o.id
            WHERE o.sandbox AND o.user_id=:actor AND s.wallet=:wallet AND o.state='quoted'
              AND o.expires_at<=clock_timestamp() ORDER BY o.expires_at LIMIT 1
        """),
            {"actor": shop.trial_owner_id, "wallet": SALE_WALLET},
        )
        if key:
            account = await orders.worker_account(db, key)
            order = await orders.get_order(account, key)
            if order.state == orders.Stage.QUOTED:
                await orders.expire(account, order)


async def serve(
    shop: Shop,
    runtime: TonRuntime,
    bot: Bot,
    panel_url: str,
    *,
    reader: Reader | None = None,
) -> None:
    if not shop.trial_owner_id or runtime.sales.wallet != SALE_WALLET:
        raise PermissionError
    dispatcher = Dispatcher(
        shop.engine, runtime.sales, Simulator(shop.engine, shop.trial_owner_id), 5
    )
    book = runtime.sales.rates
    next_read = 0.0
    next_check = 0.0
    balanced = False
    while True:
        try:
            if reader is not None and monotonic() >= next_read:
                next_read = monotonic() + 60
                await observe(shop, runtime.receiver, reader)
            if monotonic() >= next_check:
                balanced = await audit(shop, runtime)
                next_check = monotonic() + 30
            async with shop.engine.connect() as db:
                settings = (await load_settings(db)).value
            if (
                balanced
                and (settings.sale_enabled or settings.deposit_enabled)
                and settings.pricing
            ):
                try:
                    await book.refresh_if_due(settings.pricing)
                except ValueError:
                    book.invalidate()
            else:
                book.invalidate()
            # Tracking a published message never depends on a new market price.
            if await dispatcher.recover_one():
                next_check = 0
            await expire_one(shop)
            await deliver_next(shop, bot, panel_url)
        except (
            SQLAlchemyError,
            ConflictError,
            PermissionError,
            ValueError,
            OSError,
        ) as error:
            book.invalidate()
            next_check = 0
            logger.warning("ton_trial_unavailable type=%s", type(error).__name__)
            await asyncio.sleep(5)
        await asyncio.sleep(2)
