"""Independent receipt delivery and reconciliation of all Telegram copies."""

import logging
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID
from zoneinfo import ZoneInfo

from aiogram import Bot
from aiogram.exceptions import (
    TelegramAPIError,
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramNotFound,
    TelegramRetryAfter,
)
from aiogram.types import BufferedInputFile, InlineKeyboardMarkup
from pydantic import SecretStr
from sqlalchemy import text

from app.access import AccessPolicy, Permission
from app.bot.dialog import rows
from app.bot.formatting import code_entities, rtl_prose
from app.bot.payment_views import DIGITS, money
from app.bot.telegram import _unsupported, inline
from app.bot.views import View, choice
from app.receipts import image
from app.rules import load_policy
from app.shop import Shop

logger = logging.getLogger(__name__)


def _recipients(policy: AccessPolicy) -> list[int]:
    ids = [policy.owner_id]
    if policy.manager_id and policy.allows(
        policy.manager_id, Permission.REVIEW_RECEIPT
    ):
        ids.append(policy.manager_id)
    return ids


@dataclass(frozen=True)
class _Photo:
    key: UUID
    revision: int
    view: View

    def markup(self, simple: bool) -> InlineKeyboardMarkup | None:
        if not self.view.keys:
            return None
        return inline(
            self.view, f"rc:{self.key.hex}:{self.revision}", simple, no_styles=simple
        )


async def _photo(
    shop: Shop, actor: int, key: UUID, *, automatic: bool = False
) -> _Photo:
    app = (await shop.snapshot()).appearance
    async with shop.engine.begin() as db:
        access = await shop.lock_policy(db)
        access.require(actor, Permission.REVIEW_RECEIPT)
        if automatic and not (await load_policy(db)).rules.notify_reviewers:
            raise PermissionError
        row = (
            await db.execute(
                text("""
                SELECT d.user_id,d.amount,d.state,d.sandbox,r.issue,r.revision,r.received_at,
                       c.verified_at,c.full_at
                FROM shop.receipts r JOIN shop.deposits d ON d.id=r.deposit_id
                JOIN shop.customers c ON c.user_id=d.user_id
                WHERE d.id=:key AND d.method='card' AND r.image IS NOT NULL
            """),
                {"key": key},
            )
        ).one_or_none()
        if not row or (automatic and row.state != "review" and not row.issue):
            raise LookupError
    level = "full" if row.full_at else "verified" if row.verified_at else "unverified"
    if row.sandbox:
        level = "trial"
    status = "issue" if row.issue else row.state
    at = row.received_at.astimezone(ZoneInfo("Asia/Tehran"))
    message = app.messages["notice_photo"].render(
        "",
        "",
        uid=str(row.user_id),
        level=app.messages["acct_" + level].render("", "").plain,
        amount=money(row.amount, app),
        reference=str(key),
        time=at.strftime("%Y/%m/%d %H:%M").translate(DIGITS),
        status=app.messages["pay_" + status].render("", "").plain,
    )
    actions = {}
    if row.issue:
        if actor == access.owner_id:
            actions = {"f_resolve": "x"}
    elif row.state == "review":
        actions = {"f_approve": "a", "f_reject": "r", "f_issue": "i"}
    view = View(message.html, plain=message.plain)
    view.keys = [
        [choice(app.buttons[k], actions[k]) for k in group]
        for group in rows(app, (k for k in actions if app.buttons[k].visible))
    ]
    return _Photo(key, row.revision, view)


async def _publish(
    shop: Shop,
    bot: Bot,
    actor: int,
    key: UUID,
    *,
    data: bytes | None = None,
    message: int | None = None,
    automatic: bool = False,
) -> tuple[int, int]:
    # Only a definitive formatting rejection permits one plain request.
    simple = False
    while True:
        # Recheck access and current revision before the fallback as well.
        photo = await _photo(shop, actor, key, automatic=automatic)
        caption = rtl_prose(photo.view.plain) if simple else photo.view.text
        entities = code_entities(photo.view.text, caption) if simple else []
        mode = None if simple else "HTML"
        try:
            if message is not None:
                await bot.edit_message_caption(
                    chat_id=actor,
                    message_id=message,
                    caption=caption,
                    caption_entities=entities or None,
                    parse_mode=mode,
                    reply_markup=photo.markup(simple),
                )
                return message, photo.revision
            assert data is not None
            sent = await bot.send_photo(
                chat_id=actor,
                photo=BufferedInputFile(data, filename="receipt.jpg"),
                caption=caption,
                caption_entities=entities or None,
                parse_mode=mode,
                reply_markup=photo.markup(simple),
                protect_content=True,
            )
            return sent.message_id, photo.revision
        except TelegramBadRequest as error:
            reason = error.message.lower()
            if message is not None and "message is not modified" in reason:
                return message, photo.revision
            if simple or not _unsupported(reason, using_rich=False):
                raise
            simple = True


async def send_receipt(
    shop: Shop,
    bot: Bot,
    actor: int,
    key: UUID,
    data_key: SecretStr,
    *,
    automatic: bool = False,
) -> None:
    data = await image(shop, actor, key, data_key)
    message, revision = await _publish(
        shop, bot, actor, key, data=data, automatic=automatic
    )
    async with shop.engine.begin() as db:
        # Persist the revision actually sent, even when a decision raced with Telegram.
        await db.execute(
            text("""
            INSERT INTO shop.receipt_messages(deposit_id,actor_id,message_id,revision)
            VALUES (:key,:actor,:message,:revision)
        """),
            {
                "key": key,
                "actor": actor,
                "message": message,
                "revision": revision,
            },
        )
    await sync_one(shop, bot, actor=actor, message=message)


async def process_receipt(shop: Shop, bot: Bot, data_key: SecretStr) -> bool:
    async with shop.engine.begin() as db:
        job = (
            await db.execute(
                text("""
                SELECT deposit_id,actor_id FROM shop.receipt_delivery
                WHERE state='queued' AND available_at<=clock_timestamp()
                ORDER BY available_at,actor_id LIMIT 1 FOR UPDATE SKIP LOCKED
            """)
            )
        ).one_or_none()
        if not job:
            return False
        params = {"key": job.deposit_id, "actor": job.actor_id}
        if not job.actor_id:
            recipients = _recipients(await shop.lock_policy(db))
            if (await load_policy(db)).rules.notify_reviewers:
                await db.execute(
                    text("""
                    INSERT INTO shop.receipt_delivery(deposit_id,actor_id)
                    VALUES (:key,:actor) ON CONFLICT DO NOTHING
                """),
                    [{"key": job.deposit_id, "actor": actor} for actor in recipients],
                )
            await db.execute(
                text(
                    "DELETE FROM shop.receipt_delivery WHERE deposit_id=:key AND actor_id=:actor"
                ),
                params,
            )
            return True
        await db.execute(
            text("""
            UPDATE shop.receipt_delivery SET state='sending',available_at=clock_timestamp()
            WHERE deposit_id=:key AND actor_id=:actor
        """),
            params,
        )
    state, delay = "sent", 0
    try:
        await send_receipt(
            shop, bot, job.actor_id, job.deposit_id, data_key, automatic=True
        )
    except (PermissionError, LookupError):
        state = "skipped"
    except TelegramRetryAfter as error:
        state, delay = "queued", max(1, error.retry_after)
    except (TelegramBadRequest, TelegramForbiddenError, TelegramNotFound, ValueError):
        state = "failed"
    except (OSError, TelegramAPIError):
        state = "unknown"
    async with shop.engine.begin() as db:
        await db.execute(
            text("""
            UPDATE shop.receipt_delivery SET state=:state,
                available_at=clock_timestamp()+make_interval(secs=>:delay)
            WHERE deposit_id=:key AND actor_id=:actor AND state='sending'
        """),
            {**params, "state": state, "delay": delay},
        )
    if state in ("unknown", "failed"):
        logger.warning("receipt_delivery_%s", state)
    return True


@dataclass(frozen=True)
class _Copy:
    deposit_id: UUID
    actor_id: int
    message_id: int
    available_at: datetime


async def _claim_copy(shop: Shop, actor: int, message: int) -> _Copy | None:
    async with shop.engine.begin() as db:
        allowed = _recipients(await shop.lock_policy(db))
        row = (
            (
                await db.execute(
                    text("""
                WITH stale AS (
                    SELECT m.actor_id,m.message_id FROM shop.receipt_messages m
                    JOIN shop.receipts r USING (deposit_id)
                    WHERE (m.revision<>r.revision OR m.actor_id NOT IN (:owner,:reviewer))
                      AND (CAST(:actor AS bigint)=0 OR (m.actor_id=:actor AND m.message_id=:message))
                      AND m.available_at<=clock_timestamp()
                    ORDER BY m.available_at LIMIT 1 FOR UPDATE OF m SKIP LOCKED
                )
                UPDATE shop.receipt_messages m
                SET available_at=clock_timestamp()+interval '5 minutes'
                FROM stale s WHERE m.actor_id=s.actor_id AND m.message_id=s.message_id
                RETURNING m.deposit_id,m.actor_id,m.message_id,m.available_at
            """),
                    {
                        "owner": allowed[0],
                        "reviewer": allowed[-1],
                        "actor": actor,
                        "message": message,
                    },
                )
            )
            .mappings()
            .one_or_none()
        )
        return _Copy(**row) if row else None


async def _retire(bot: Bot, copy: _Copy, *, revoked: bool) -> None:
    if revoked:
        try:
            await bot.delete_message(chat_id=copy.actor_id, message_id=copy.message_id)
            return
        except TelegramBadRequest:
            pass
    # Telegram may refuse to delete a message older than 48 hours.
    await bot.edit_message_reply_markup(
        chat_id=copy.actor_id, message_id=copy.message_id, reply_markup=None
    )


async def sync_one(shop: Shop, bot: Bot, *, actor: int = 0, message: int = 0) -> bool:
    copy = await _claim_copy(shop, actor, message)
    if copy is None:
        return False
    delay = 0
    revision = None
    try:
        try:
            _, revision = await _publish(
                shop, bot, copy.actor_id, copy.deposit_id, message=copy.message_id
            )
        except (PermissionError, LookupError):
            await _retire(bot, copy, revoked=True)
        except TelegramBadRequest:
            await _retire(bot, copy, revoked=False)
    except TelegramRetryAfter as error:
        delay = max(1, error.retry_after)
    except (TelegramBadRequest, TelegramForbiddenError, TelegramNotFound):
        # A missing or permanently inaccessible message cannot be synchronized.
        logger.warning("receipt_edit_unavailable")
    except (TelegramAPIError, OSError):
        # Edits, unlike sends, are idempotent. Resume after a transient failure.
        delay = 30
    async with shop.engine.begin() as db:
        params = {
            "actor": copy.actor_id,
            "message": copy.message_id,
            "lease": copy.available_at,
        }
        if revision is None and not delay:
            await db.execute(
                text("""
                DELETE FROM shop.receipt_messages WHERE actor_id=:actor AND message_id=:message
                    AND available_at=:lease
            """),
                params,
            )
        else:
            await db.execute(
                text("""
                UPDATE shop.receipt_messages SET revision=COALESCE(:revision,revision),
                  available_at=clock_timestamp()+make_interval(secs=>:delay)
                WHERE actor_id=:actor AND message_id=:message AND available_at=:lease
            """),
                {**params, "revision": revision, "delay": delay},
            )
    return True
