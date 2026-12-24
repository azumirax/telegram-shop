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
from aiogram.types import (
    InputRichBlockParagraph,
    InputRichBlockSectionHeading,
    RichTextCode,
)
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from app.bot.dialog import Dialog
from app.bot.telegram import display
from app.bot.verification import decision_view
from app.bot.views import View
from app.identity import purge
from app.phone import purge_expired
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
    receipt_message: int | None
    balance_after: int | None
    method: str
    owner: int
    notify: bool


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
                d.receipt_message,j.balance_after,d.method,
                (d.state='review' AND COALESCE(r.value->>'notify_owner','false')='true') AS notify
            FROM claimed c JOIN shop.deposit_events e ON c.event_id=e.id
            JOIN shop.deposits d ON e.deposit_id=d.id
            LEFT JOIN shop.journal j ON j.deposit_id=d.id
            CROSS JOIN shop.rules r
        """)
                )
            )
            .mappings()
            .one_or_none()
        )
        if row is None:
            return None
        return Notice(**row, owner=(await shop.lock_policy(db)).owner_id)


def _money(amount: int) -> str:
    return (
        f"{amount:,}".translate(str.maketrans("0123456789,", "۰۱۲۳۴۵۶۷۸۹٬")) + " تومان"
    )


async def send_notice(bot: Bot, n: Notice) -> None:
    if n.state == "review":
        if n.notify and n.receipt_message:
            await bot.copy_message(
                chat_id=n.owner,
                from_chat_id=n.user_id,
                message_id=n.receipt_message,
                caption=f"رسید کارت به کارت ‌ · ‌ {_money(n.amount)}\nشناسه پیگیری <code>{n.deposit_id}</code>",
                parse_mode="HTML",
                protect_content=True,
            )
        return
    if n.state == "settled":
        if n.balance_after is None:
            raise ValueError("Missing balance")
        method = {
            "card": "کارت به کارت",
            "manual": "شارژ دستی",
            "gateway": "بزن به کارت",
        }[n.method]
        title = "✅ کیف پولت شارژ شد"
        body = (
            f"{method} ‌ · ‌ {_money(n.amount)}\nموجودی جدید ‌ {_money(n.balance_after)}"
        )
    else:
        title = "رسیدت تایید نشد"
        body = "اگه واریز کردی، این شناسه رو برای پشتیبانی بفرست."
    view = View(
        f"<b>{title}</b>\n{body}\nشناسه پیگیری <code>{n.deposit_id}</code>",
        blocks=[
            InputRichBlockSectionHeading(size=3, text=title),
            InputRichBlockParagraph(text=body),
            InputRichBlockParagraph(
                text=["شناسه پیگیری ‌ ", RichTextCode(text=str(n.deposit_id))]
            ),
        ],
    )
    await display(bot, n.user_id, view, Dialog())


async def process(shop: Shop, bot: Bot) -> bool:
    n = await claim(shop)
    if n is None:
        return False
    state = "sent"
    delay = 0
    try:
        if n.state == "review" and not n.notify:
            state = "skipped"
        else:
            await send_notice(bot, n)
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


async def deliver(shop: Shop, bot: Bot) -> None:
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
                cleanup_at = loop.time() + 60
            sent = await identity_notice(shop, bot)
            if await process(shop, bot) or sent:
                continue
        except (SQLAlchemyError, OSError, ValueError, KeyError):
            logger.warning("notification_processing_failed")
        await asyncio.sleep(3)
