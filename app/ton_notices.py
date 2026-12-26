"""صف پایدار اعلان. نتیجه نامعلوم تلگرام هیچ عملیات مالی را تکرار نمی‌کند."""

from dataclasses import dataclass, replace
from uuid import UUID

from aiogram import Bot
from aiogram.exceptions import (
    TelegramAPIError,
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramRetryAfter,
)
from sqlalchemy import text

from app.appearance import Appearance
from app.bot.dialog import Dialog
from app.bot.payment_views import heading, line, money, phrase, table
from app.bot.telegram import display
from app.bot.ton_customer import _quantity
from app.bot.views import View, choice
from app.rules import owner_only
from app.shop import Shop
from app.ton_runtime import DEPOSIT_WALLET, SALE_WALLET


@dataclass(frozen=True)
class Notice:
    event: str
    kind: str
    reference: str
    nano: int
    amount: int | None


async def _claim(shop: Shop) -> Notice | None:
    actor = shop.trial_owner_id
    async with shop.engine.begin() as db:
        await owner_only(shop, db, actor)
        await db.execute(
            text("""
            UPDATE shop.ton_notices SET state='unknown'
            WHERE state='sending' AND available_at<clock_timestamp()-interval '5 minutes'
        """)
        )
        row = (
            await db.execute(
                text("""
            WITH candidate AS (
                SELECT event FROM shop.ton_notices
                WHERE state='queued' AND recipient=:actor AND available_at<=clock_timestamp()
                ORDER BY available_at,event LIMIT 1 FOR UPDATE SKIP LOCKED
            ) UPDATE shop.ton_notices n SET state='sending',attempts=attempts+1,available_at=clock_timestamp()
            FROM candidate c WHERE n.event=c.event RETURNING n.event,n.kind,n.reference
        """),
                {"actor": actor},
            )
        ).one_or_none()
        if not row:
            return None
        if row.kind in {"low", "mismatch"}:
            return Notice(row.event, row.kind, "", int(row.reference), None)
        if row.kind in {"delivered", "unknown", "failed"}:
            details = (
                await db.execute(
                    text("""
                SELECT s.nano,o.total FROM shop.ton_sales s JOIN shop.orders o ON o.id=s.order_id
                WHERE s.wallet=:wallet AND o.sandbox AND o.user_id=:actor AND o.state=:kind AND o.id=:id
            """),
                    {
                        "wallet": SALE_WALLET,
                        "actor": actor,
                        "kind": row.kind,
                        "id": UUID(row.reference),
                    },
                )
            ).one_or_none()
        else:
            details = (
                await db.execute(
                    text("""
                SELECT t.nano,CASE WHEN t.outcome='credited' THEN j.amount END
                FROM shop.ton_incoming t LEFT JOIN shop.ton_invoices i ON t.invoice_id=i.id
                LEFT JOIN shop.journal j ON j.ton_invoice_id=i.id AND j.sandbox
                WHERE t.tx=:tx AND t.wallet=:wallet AND t.outcome=:kind
                AND (i.id IS NULL OR (i.user_id=:actor AND i.sandbox))
            """),
                    {
                        "wallet": DEPOSIT_WALLET,
                        "actor": actor,
                        "kind": row.kind,
                        "tx": bytes.fromhex(row.reference),
                    },
                )
            ).one_or_none()
        if not details:
            await db.execute(
                text("UPDATE shop.ton_notices SET state='skipped' WHERE event=:event"),
                {"event": row.event},
            )
            return None
        return Notice(row.event, row.kind, row.reference, details[0], details[1])


def render(app: Appearance, n: Notice, panel_url: str) -> View:
    key = (
        n.kind
        if n.kind
        in {
            "low",
            "mismatch",
            "delivered",
            "unknown",
            "failed",
            "credited",
            "late",
            "amount",
        }
        else "review"
    )
    v = heading(app, "ta_notice_" + key)
    line(v, app, "ta_demo")
    label = (
        "ta_sellable"
        if key in {"low", "mismatch"}
        else "ton_receive"
        if key in {"delivered", "unknown", "failed"}
        else "ton_received"
    )
    table(v, app, (label, phrase(app, "ton_unit", number=_quantity(n.nano)).plain))
    if n.amount is not None:
        table(
            v,
            app,
            (
                "ton_invoice_credit" if key == "credited" else "ta_amount",
                money(n.amount, app),
            ),
        )
    if n.reference:
        table(
            v,
            app,
            (
                "ton_order_id"
                if key in {"delivered", "unknown", "failed"}
                else "ton_tx_id",
                n.reference,
            ),
        )
        if app.buttons["ta_copy"].visible:
            v.keys.append(
                [
                    replace(
                        choice(app.buttons["ta_copy"], "ta_copy"), copy_text=n.reference
                    )
                ]
            )
    if panel_url.startswith("https://") and app.buttons["ta_web"].visible:
        v.keys.append([choice(app.buttons["ta_web"], "ta_web", url=panel_url + "#ton")])
    return v


async def deliver_next(shop: Shop, bot: Bot, panel_url: str) -> None:
    notice = await _claim(shop)
    if notice is None:
        return
    state, delay = "sent", 0
    try:
        view = render((await shop.snapshot()).appearance, notice, panel_url)
        await display(bot, shop.trial_owner_id, view, Dialog())
    except TelegramRetryAfter as error:
        state, delay = "queued", max(1, error.retry_after)
    except (TelegramBadRequest, TelegramForbiddenError):
        state = "failed"
    except (TelegramAPIError, OSError):
        state = "unknown"
    async with shop.engine.begin() as db:
        await db.execute(
            text("""
            UPDATE shop.ton_notices SET state=:state,available_at=clock_timestamp()+make_interval(secs=>:delay)
            WHERE event=:event AND state='sending'
        """),
            {"event": notice.event, "state": state, "delay": delay},
        )
