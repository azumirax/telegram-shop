"""کنترل مستقل تعهد ثبت‌شده. درخواست کارگزار فقط مرجع و اثر را تعیین می‌کند."""

import asyncio
import os
import time
from dataclasses import asdict
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from app import orders
from app.fragment_fulfilment import Plan, restore_plan
from app.fragment_intents import reference
from app.fragment_policy import LIVE_WALLET, audit, current
from app.fragment_provider import request
from app.fragment_sales import Sales
from app.fragment_source import decode_response
from app.private_data import PrivateData
from app.sales_mode import require_paid, require_running
from app.shop import Shop
from deploy.fragment_review import destinations
from deploy.fragment_signer.purchase import check

from .market_rpc import APP_UID, AUTH_UID, AUTHORITY, DEVICE, production, serve


async def committed(
    db: AsyncConnection, shop: Shop, data: PrivateData, key: UUID, sender: str
) -> tuple[Plan, int]:
    """از دفتر و فاکتور رمز شدهٔ همان مشتری بازسازی کن، هیچ مبلغ ورودی را نپذیر."""
    check(shop.production_allowed, "scope")
    action = await orders.worker_account(db, key)
    sales = Sales(data, customer_owner=shop.owner_id, sandbox=False)
    sale = await sales.read(action, key)
    check(
        sale.order.state == orders.Stage.UNKNOWN
        and not sale.order.sandbox
        and sale.recipient is not None,
        "order",
    )
    await require_paid(db, key, False)
    event = (
        await db.execute(
            text("""
        SELECT reference,detail FROM shop.order_events WHERE order_id=:key AND state='unknown'
    """),
            {"key": key},
        )
    ).one()
    plan = restore_plan(
        sale, event.detail["customer_plan"], data, sender, destinations()
    )
    check(
        event.reference == plan.estimate.digest
        and event.detail["fragment_wallet"] == str(LIVE_WALLET)
        and event.detail["customer_seqno"] == plan.evidence.seqno
        and plan.estimate.fee_nanoton <= sale.offer.reserve
        and plan.expected.total_limit_nanoton == sale.nano + sale.offer.reserve
        and plan.invoice.payment_nanoton == sale.nano,
        "scope",
    )
    check(
        await db.scalar(
            text("""
        SELECT EXISTS(SELECT FROM shop.fragment_intents WHERE payment_id=:payment
           AND customer=:customer AND phase='identified' AND reference=:reference)
    """),
            {
                "payment": plan.expected.payment,
                "customer": sale.order.user_id,
                "reference": reference(plan.expected.req_id),
            },
        ),
        "order",
    )
    await sales.recheck(db, await current(db, sandbox=False), sale)
    plan.check(int(time.time()))
    price_until = event.detail.get("customer_price_until")
    check(type(price_until) is int and price_until > 0, "clock")
    return plan, price_until


def envelope(plan: Plan, price_until: int) -> dict[str, object]:
    expected = asdict(plan.expected)
    expected["payment"] = str(plan.expected.payment)
    return {
        "action": "sign",
        "price_until": price_until,
        "expected": expected,
        "plan": decode_response(plan.encode().encode()),
    }


class Authority:
    def __init__(self, shop: Shop, data: PrivateData):
        self.shop = shop
        self.data = data

    async def handle(self, query: dict[str, object]) -> dict[str, object]:
        await require_running(self.shop)
        if query == {"action": "check"}:
            return await request(DEVICE, 0, query, seconds=4)
        check(
            query.keys() == {"action", "payment", "sender", "digest"}
            and query["action"] == "authorize",
            "scope",
        )
        payment = UUID(query["payment"])
        check(str(payment) == query["payment"] and payment.int != 0, "scope")
        async with self.shop.engine.begin() as db:
            key = (
                await db.execute(
                    text("""
               SELECT o.id FROM shop.orders o JOIN shop.fragment_sales s ON s.order_id=o.id
               WHERE o.payment_id=:payment AND NOT o.sandbox AND NOT s.sandbox AND s.wallet=:wallet
            """),
                    {"payment": payment, "wallet": LIVE_WALLET},
                )
            ).scalar_one()
            plan, price_until = await committed(
                db, self.shop, self.data, key, query["sender"]
            )
            check(time.time() < price_until, "clock")
            check(
                plan.estimate.digest.hex() == query["digest"]
                and plan.expected.payment == payment,
                "scope",
            )
            check(
                not await db.scalar(
                    text("""
                SELECT EXISTS(SELECT FROM shop.fragment_audit WHERE order_id=:key
                   AND reason IN ('customer_sign','customer_submit','customer_broadcast'))
            """),
                    {"key": key},
                ),
                "order",
            )
            await audit(
                db,
                self.shop.owner_id,
                key,
                "customer_sign",
                {"digest": query["digest"]},
            )
        # قطع بعد از این نقطه به صدور اجازهٔ تازه یا امضای دوباره نمی‌انجامد.
        plan.check(int(time.time()))
        check(time.time() < price_until, "clock")
        return await request(DEVICE, 0, envelope(plan, price_until), seconds=8)


async def main() -> None:
    shop, data = production("market_authority")
    try:
        await require_running(shop)
        uid = int(os.environ["CONNECT_UID"])
        check(
            uid > 0 and uid not in {APP_UID, AUTH_UID} and os.geteuid() == AUTH_UID,
            "scope",
        )
        await serve(AUTHORITY, uid, Authority(shop, data).handle)
    finally:
        await shop.engine.dispose()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except Exception:  # noqa: BLE001 - خطاهای خصوصی چاپ نمی‌شوند.
        raise SystemExit(1) from None
