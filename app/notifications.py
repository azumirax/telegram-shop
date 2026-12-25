"""اعلان مالی مستقل از منوی فعال. نتیجه نامعلوم هرگز مجوز ارسال مجدد نیست."""

import asyncio
import logging
from dataclasses import dataclass
from uuid import UUID

from aiogram import Bot
from aiogram.exceptions import (
    TelegramAPIError,
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramRetryAfter,
)
from pydantic import SecretStr
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from app.appearance import Appearance
from app.bot.dialog import Dialog
from app.bot.payment_views import money
from app.bot.telegram import display
from app.bot.verification import decision_view
from app.bot.views import View
from app.identity import purge
from app.phone import purge_expired
from app.receipt_delivery import process_receipt, sync_one
from app.rules import KycPolicy, load_policy
from app.shop import Shop

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Notice:
    event_id: int
    state: str
    deposit_id: UUID
    user_id: int
    amount: int
    reason: str
    balance_after: int | None
    method: str
    sandbox: bool = False


async def claim(shop: Shop) -> Notice | None:
    async with shop.engine.begin() as db:
        row = (
            (
                await db.execute(
                    text("""
            WITH selected AS (
                SELECT event_id FROM shop.notifications
                WHERE state='queued' AND available_at<=clock_timestamp()
                ORDER BY event_id LIMIT 1 FOR UPDATE SKIP LOCKED
            ), claimed AS (
                UPDATE shop.notifications n SET state='sending',attempts=attempts+1,
                    available_at=clock_timestamp()
                FROM selected WHERE n.event_id=selected.event_id RETURNING n.event_id
            )
            SELECT c.event_id,e.state,e.deposit_id,d.user_id,d.amount,
                e.reason,j.balance_after,d.method,d.sandbox
            FROM claimed c JOIN shop.deposit_events e ON c.event_id=e.id
            JOIN shop.deposits d ON e.deposit_id=d.id
            LEFT JOIN shop.journal j ON j.deposit_id=d.id
        """)
                )
            )
            .mappings()
            .one_or_none()
        )
        if row is None:
            return None
        return Notice(**row)


async def send_notice(bot: Bot, n: Notice, app: Appearance) -> None:
    if n.sandbox and n.state == "settled":
        message = app.messages["notice_gateway_test"].render(
            "", "", amount=money(n.amount, app), reference=str(n.deposit_id)
        )
    elif n.state == "settled":
        if n.balance_after is None:
            raise ValueError("Missing balance")
        message = app.messages["notice_success"].render(
            "",
            "",
            method=app.messages["pay_" + n.method].render("", "").plain,
            amount=money(n.amount, app),
            balance=money(n.balance_after, app),
            reference=str(n.deposit_id),
        )
    else:
        message = app.messages["notice_reject"].render(
            "", "", reason=n.reason, reference=str(n.deposit_id)
        )
    await display(bot, n.user_id, View(message.html, plain=message.plain), Dialog())


async def process(shop: Shop, bot: Bot) -> bool:
    n = await claim(shop)
    if n is None:
        return False
    state = "sent"
    delay = 0
    try:
        if n.state not in ("settled", "rejected"):
            state = "skipped"
        else:
            await send_notice(bot, n, (await shop.snapshot()).appearance)
    except TelegramRetryAfter as error:
        state, delay = "queued", max(1, error.retry_after)
    except (TelegramBadRequest, TelegramForbiddenError):
        state = "failed"
    except (TelegramAPIError, OSError):
        state = "unknown"
    async with shop.engine.begin() as db:
        await db.execute(
            text("""
            UPDATE shop.notifications SET state=:state,
                available_at=clock_timestamp()+make_interval(secs=>:delay)
            WHERE event_id=:event AND state='sending'
        """),
            {"state": state, "delay": delay, "event": n.event_id},
        )
    if state in ("unknown", "failed"):
        logger.warning("notification_delivery_%s", state)
    return True


async def identity_notice(shop: Shop, bot: Bot) -> bool:
    async with shop.engine.begin() as db:
        row = (
            await db.execute(
                text("""
            WITH selected AS (
                SELECT event_id FROM shop.identity_notices
                WHERE state='queued' AND available_at<=clock_timestamp()
                ORDER BY event_id LIMIT 1 FOR UPDATE SKIP LOCKED
            ), claimed AS (
                UPDATE shop.identity_notices n SET state='sending',available_at=clock_timestamp()
                FROM selected WHERE n.event_id=selected.event_id RETURNING n.event_id
            )
            SELECT n.event_id,c.user_id,l.event,l.reason,l.kind,c.policy,
                (l.event=c.state AND NOT EXISTS (SELECT 1 FROM shop.identity_cases newer
                WHERE newer.user_id=c.user_id AND newer.id>c.id)) AS relevant
            FROM claimed n JOIN shop.identity_log l ON l.id=n.event_id
            JOIN shop.identity_cases c ON c.id=l.case_id
        """)
            )
        ).one_or_none()
        if not row:
            return False
        rules = (await load_policy(db)).rules.model_copy(
            update={"kyc": KycPolicy.model_validate(row.policy)}
        )
    delay = 0
    status = "skipped"
    if row.relevant:
        try:
            view = decision_view(
                await shop.snapshot(), rules, row.event, row.reason, row.kind
            )
            await display(bot, row.user_id, view, Dialog())
            status = "sent"
        except TelegramRetryAfter as error:
            status, delay = "queued", max(1, error.retry_after)
        except (TelegramBadRequest, TelegramForbiddenError):
            status = "failed"
        except (TelegramAPIError, OSError):
            status = "unknown"
    async with shop.engine.begin() as db:
        await db.execute(
            text("""
            UPDATE shop.identity_notices SET state=:state,
                available_at=clock_timestamp()+make_interval(secs=>:delay)
            WHERE event_id=:event AND state='sending'
        """),
            {"state": status, "event": row.event_id, "delay": delay},
        )
    if status in ("unknown", "failed"):
        logger.warning("identity_notification_%s", status)
    return True


async def deliver(shop: Shop, bot: Bot, data_key: SecretStr) -> None:
    cleanup_at = 0.0
    loop = asyncio.get_running_loop()
    while True:
        try:
            if loop.time() >= cleanup_at:
                await purge(shop.engine)
                await purge_expired(shop.engine)
                async with shop.engine.begin() as db:
                    await db.execute(
                        text("""
                        UPDATE shop.notifications SET state='unknown'
                        WHERE state='sending' AND available_at<now()-interval '10 minutes'
                    """)
                    )
                    await db.execute(
                        text("""
                        UPDATE shop.identity_notices SET state='unknown'
                        WHERE state='sending' AND available_at<now()-interval '10 minutes'
                    """)
                    )
                    await db.execute(
                        text("""
                        UPDATE shop.receipt_delivery SET state='unknown'
                        WHERE state='sending' AND available_at<now()-interval '10 minutes'
                    """)
                    )
                cleanup_at = loop.time() + 60
            work = await sync_one(shop, bot)
            work |= await process_receipt(shop, bot, data_key)
            work |= await process(shop, bot)
            work |= await identity_notice(shop, bot)
            if work:
                continue
        except (SQLAlchemyError, OSError, ValueError, KeyError):
            logger.warning("notification_processing_failed")
        await asyncio.sleep(3)
