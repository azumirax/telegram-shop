"""صف پایدار اعلان. نتیجه نامعلوم تلگرام هیچ عملیات مالی را تکرار نمی‌کند."""

from dataclasses import dataclass
from html import escape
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
from app.fragment_connection_notice import CONNECTION_KIND, CONNECTION_MESSAGES
from app.rules import load_policy, owner_only
from app.sales_mode import control
from app.shop import Shop
from app.ton_runtime import DEPOSIT_WALLET, SALE_WALLET


@dataclass(frozen=True)
class Notice:
    event: str
    kind: str
    reference: str
    nano: int
    amount: int | None
    service: str = ""
    state: str = ""
    latest: str = ""
    cause: str = ""
    sandbox: bool = True
    buyer: int | None = None
    support: str = ""


async def _claim(shop: Shop) -> Notice | None:
    actor = shop.owner_id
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
                WHERE state='queued' AND (recipient=:actor OR kind='fragment_done') AND available_at<=clock_timestamp()
                ORDER BY available_at,event LIMIT 1 FOR UPDATE SKIP LOCKED
            ) UPDATE shop.ton_notices n SET state='sending',attempts=attempts+1,available_at=clock_timestamp()
            FROM candidate c WHERE n.event=c.event RETURNING n.event,n.kind,n.reference,n.recipient
        """),
                {"actor": actor},
            )
        ).one_or_none()
        if not row:
            return None
        if row.kind == "fragment_done":
            # Only this kind can ever target a customer. Bind both the event
            # and its audience to the settled order, never to a supplied chat.
            order = (
                await db.execute(
                    text("""
                SELECT o.user_id,o.sandbox,s.sales_revision
                FROM shop.orders o JOIN shop.fragment_sales s ON s.order_id=o.id
                JOIN shop.order_results r ON r.order_id=o.id
                JOIN shop.fragment_audit a ON a.order_id=o.id AND a.reason='customer_completion'
                WHERE o.id=CAST(:ref AS uuid) AND o.state='delivered'
                  AND s.recipient='customer' AND s.sandbox=o.sandbox AND o.user_id=:buyer
                  AND a.detail->>'receipt'=encode(r.receipt,'hex')
                  AND :event='fragment_done:'||o.id::text
            """),
                    {"ref": row.reference, "buyer": row.recipient, "event": row.event},
                )
            ).one_or_none()
            state = await control(db)
            if order and not state.quarantine:
                scope = state.scope(shop, order.user_id)
                # A real order remains the buyer's after sales stop. A revoked
                # manager must not receive messages from a previous trial.
                if (not order.sandbox and shop.production_allowed) or (
                    order.sandbox
                    and scope.enabled
                    and scope.sandbox
                    and scope.revision == order.sales_revision
                ):
                    return Notice(
                        row.event,
                        row.kind,
                        "",
                        0,
                        None,
                        sandbox=order.sandbox,
                        buyer=order.user_id,
                        support=(await load_policy(db)).rules.support or "",
                    )
            await db.execute(
                text("UPDATE shop.ton_notices SET state='skipped' WHERE event=:event"),
                {"event": row.event},
            )
            return None
        if row.kind == CONNECTION_KIND:
            if row.reference in CONNECTION_MESSAGES:
                return Notice(row.event, row.kind, row.reference, 0, None)
            await db.execute(
                text("UPDATE shop.ton_notices SET state='skipped' WHERE event=:event"),
                {"event": row.event},
            )
            return None
        if row.kind == "fragment":
            detail = (
                await db.execute(
                    text("""
                SELECT s.nano,o.total,o.state,o.service,o.sandbox,EXISTS(SELECT FROM shop.fragment_audit
                    WHERE order_id=o.id AND reason='transfer') transferred
                FROM shop.fragment_sales s JOIN shop.orders o ON o.id=s.order_id
                WHERE s.sandbox=o.sandbox AND (o.user_id=:actor OR s.recipient='customer') AND o.id=:key
            """),
                    {"key": UUID(row.reference), "actor": actor},
                )
            ).one_or_none()
            reason = row.event.rsplit(":", 1)[-1]
            if detail and (
                reason in {"security", "failures", "limit"}
                or detail.state in {"reserved", "unknown"}
            ):
                latest = (
                    "transfer"
                    if detail.transferred and detail.state == "unknown"
                    else detail.state
                )
                return Notice(
                    row.event,
                    row.kind,
                    row.reference,
                    detail.nano,
                    detail.total,
                    detail.service.removeprefix("fragment_"),
                    detail.state,
                    latest,
                    "review" if reason == "unknown" else reason,
                    detail.sandbox,
                )
            await db.execute(
                text("UPDATE shop.ton_notices SET state='skipped' WHERE event=:event"),
                {"event": row.event},
            )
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
                WHERE t.tx=:tx AND (t.wallet=:wallet OR t.wallet IN (SELECT id FROM shop.ton_wallets WHERE role='receive')) AND t.outcome=:kind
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
    if n.kind == "fragment_done":
        view = heading(app, "fg_live_receipt")
        contact = app.buttons["contact_support"]
        if n.support and contact.visible:
            view.keys.append([choice(contact, "contact_support", url=n.support)])
        else:
            # The persistent keyboard already has the support route. Do not
            # generate an invalid callback tied to a different active dialog.
            label = app.buttons["support"].label
            return View(f"{view.text}\n{escape(label)}", plain=f"{view.plain}\n{label}")
        return view
    if n.kind == CONNECTION_KIND:
        return heading(app, "fn_connection", CONNECTION_MESSAGES[n.reference])
    if n.kind == "fragment" and n.amount is not None:
        view = heading(app, "fn_title")
        if n.sandbox:
            line(view, app, "ta_demo")
        table(
            view,
            app,
            ("ton_order_id", n.reference),
            ("fn_product", phrase(app, "fn_" + n.service).plain),
            ("ta_amount", money(n.amount, app)),
            ("ton_receive", phrase(app, "ton_unit", number=_quantity(n.nano)).plain),
            ("fn_status_label", phrase(app, "fn_" + n.state).plain),
            ("fn_cause", phrase(app, "fn_" + n.cause).plain),
            ("fn_latest", phrase(app, "fn_" + n.latest).plain),
        )
        line(view, app, "fn_decide" if n.cause == "wait" else "fn_check")
        for button, suffix in (("fn_detail", ""), ("fn_status", "/status")):
            if panel_url.startswith("https://") and app.buttons[button].visible:
                view.keys.append(
                    [
                        choice(
                            app.buttons[button],
                            button,
                            url=f"{panel_url}#sales/{n.reference}{suffix}",
                        )
                    ]
                )
        return view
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
        audience = shop.owner_id
        if notice.kind == "fragment_done":
            if notice.buyer is None:
                raise PermissionError
            audience = notice.buyer
        await display(bot, audience, view, Dialog())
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


async def serve_notices(shop: Shop, bot: Bot, panel_url: str) -> None:
    """ارسال هشدار خصوصی به روشن بودن فروش مستقل TON وابسته نیست."""
    import asyncio

    from sqlalchemy.exc import SQLAlchemyError

    while True:
        try:
            await deliver_next(shop, bot, panel_url)
        except (SQLAlchemyError, OSError, ValueError, PermissionError):
            pass
        await asyncio.sleep(2)
