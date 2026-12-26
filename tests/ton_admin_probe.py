"""گزارش خواندنی داده‌های ساختگی دو آزمون قبلی در PostgreSQL موقت CI."""

import asyncio  # noqa: F401 - run_probe appends asyncio.run
from unittest.mock import patch

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from app import ton_admin
from app.shop import Shop


async def exercise(engine: AsyncEngine) -> None:
    async with engine.connect() as db:
        sale = (
            await db.execute(
                text("""
            SELECT o.id,o.user_id,s.wallet FROM shop.orders o
            JOIN shop.ton_sales s ON s.order_id=o.id
            WHERE o.sandbox AND o.user_id IN (919401,919402)
              AND o.state='delivered' AND o.service='ton'
        """)
            )
        ).one()
        wallet = await db.scalar(
            text("""
            SELECT DISTINCT wallet FROM shop.ton_invoices WHERE sandbox AND user_id=99003
        """)
        )
    user = sale.user_id
    seller = Shop(engine, user, None, "مالک", "مدیر", trial_owner_id=user)
    with patch.object(ton_admin, "SALE_WALLET", sale.wallet):
        result = await ton_admin.orders(seller, user, state="delivered", q=str(sale.id))
        assert result.total == 1
        row = result.items[0]
        assert row.paid == row.total == 371700 and row.receipt
        assert (row.cost, row.fee, row.profit) == (350000, 350, 21350)
        assert (await ton_admin.orders(seller, user, q=str(row.payment_id))) == result
        other = 919402 if user == 919401 else 919401
        second = Shop(engine, other, None, "مالک", "مدیر", trial_owner_id=other)
        assert not (await ton_admin.orders(second, other, q=str(sale.id))).items
    receiver = Shop(engine, 99003, None, "مالک", "مدیر", trial_owner_id=99003)
    with patch.object(ton_admin, "DEPOSIT_WALLET", wallet):
        queue = await ton_admin.deposits(receiver, 99003, state="review", size=2)
        assert queue.total == 5 and len(queue.items) == 2
        last = await ton_admin.deposits(receiver, 99003, state="review", page=3, size=2)
        assert last.total == 5 and len(last.items) == 1
        item = (await ton_admin.deposits(receiver, 99003, state="amount")).items[0]
        assert item.nano and item.expected_nano == item.nano + 1
        assert item.tx and (
            await ton_admin.deposits(receiver, 99003, q=item.tx)
        ).items == [item]
        assert (await ton_admin.deposits(receiver, 99003, state="credited")).total == 2
