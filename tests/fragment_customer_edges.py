"""فقط PostgreSQL موقت و ساعت کنترل‌شده. مسیر واقعی ربات و ثبت مالی آزمایشی."""

import asyncio
import os
import secrets
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta
from unittest.mock import patch
from uuid import uuid4

from fragment_customer_probe import FAST, NEW, Customer, configure
from pydantic import SecretStr
from sqlalchemy import text

from app import fragment_dispatch, fragment_sales, orders, wallet
from app.appearance import BUTTONS
from app.config import Settings
from app.fragment_api import Change, commit
from app.fragment_policy import PURCHASE_WALLET, current
from app.fragment_sales import Offer, Sale
from app.fragment_source import Product
from app.orders import Stage
from app.ton_sales import Stock, inventory


@contextmanager
def clock(at: datetime) -> Iterator[None]:
    with (
        patch.object(wallet, "_now", return_value=at),
        patch.object(orders, "_now", return_value=at),
        patch.object(fragment_sales, "_now", return_value=at),
        patch.object(fragment_dispatch, "_now", return_value=at),
    ):
        yield


async def quote(c: Customer, units: int = 50) -> Sale:
    await c.say(BUTTONS["services"].label)
    await c.click("fg_buy_stars")
    await c.say(str(units))
    await c.say("@demo_user")
    await c.click("sv_quote")
    assert c.dialog.service_step == "quote"
    async with c.shop.engine.begin() as db:
        profile = await c.fulfil.account(db, c.key)
        sale = await c.fulfil.sales.read(profile, c.key)
        assert sale.invoice is not None
        assert sale.order.expires_at.timestamp() == sale.invoice.valid_until
        return sale


async def deadlines(c: Customer) -> None:
    for delay in (-1, 0, 1, 30, 60, 120, 180, 300, 600, 900, 1800):
        s = await quote(c)
        origin = s.order.expires_at if delay in (-1, 0, 1) else s.order.created_at
        at = origin + timedelta(seconds=delay)
        before = await c.account()
        if delay >= 120:
            c.restart()
        with clock(at):
            await c.click("sv_confirm")
            if at >= s.order.expires_at:
                assert await c.fulfil.status(s.order.id) == Stage.EXPIRED
                assert (
                    "sv_renew" in c.dialog.issued
                    and "sv_confirm" not in c.dialog.issued
                )
                assert await c.account() == before
                await c.click("sv_renew")
                assert c.key != s.order.id and c.dialog.service_step == "quote"
                assert await c.account() == before
                await c.click("sv_cancel")
            else:
                assert await c.fulfil.status(s.order.id) == Stage.RESERVED
                assert await c.fulfil.process(s.order.id) == Stage.DELIVERED
                assert (await c.account()).balance == before.balance - s.order.total
    print(
        "expiry_edges_ok before exact after elapsed=30,60,120,180,300,600,900,1800",
        flush=True,
    )


async def outage(c: Customer) -> None:
    s = await quote(c)
    before = await c.account()
    first = c.tap("sv_confirm")
    # قطع دریافت به‌روزرسانی پیش از ورود به ربات، سپس دریافت همان به‌روزرسانی.
    c.restart()
    assert await c.fulfil.status(s.order.id) == Stage.QUOTED
    await c.feed(first)
    assert await c.fulfil.claim(s.order.id)
    c.restart()
    await c.feed(first)
    assert await c.fulfil.status(s.order.id) == Stage.UNKNOWN
    # منتظر گزارش قطعی درون شبیه‌ساز می‌مانیم. تغییری در مبلغ و ارسال مجدد مجاز نیست.
    await c.fulfil.simulate_once(s.order.id)
    charged = await c.account()
    assert (
        charged.balance == before.balance - s.order.total and not charged.purchase_hold
    )
    with clock(s.order.expires_at + timedelta(minutes=30)):
        assert await c.fulfil.process(s.order.id) == Stage.UNKNOWN
        assert (await c.account()).balance == charged.balance
        await c.fulfil.simulate_delivery(s.order.id)
        assert await c.fulfil.process(s.order.id) == Stage.DELIVERED
        assert (await c.account()).balance == charged.balance
    print("lost_response_reconnect_and_late_delivery_ok", flush=True)


async def changes(c: Customer, *, margin_only: bool = False) -> None:
    cases: tuple[str, ...] = (
        "small",
        "principal",
        "ceiling",
        "drift",
        "margin",
        "offline",
    )
    if margin_only:
        cases = ("margin",)
    for case in cases:
        sale = await quote(c, 250 if case == "margin" else 50)
        before = await c.account()
        key = await c.accept(0)

        def price(
            product: Product, stock: Stock, *, case: str = case, sale: Sale = sale
        ) -> Offer:
            amount = sale.offer
            assert (
                product == sale.product and stock.held >= amount.nano + amount.reserve
            )
            if case == "offline":
                raise TimeoutError
            increase = 500 if case in {"drift", "margin"} else 10
            if case == "margin":
                # تغییر در بازه مجاز ۵ درصد و هزینه تازه بیشتر از قیمت فروش
                assert increase * 10000 <= amount.replacement * 500
                assert amount.replacement + increase > sale.order.total
            elif case == "drift":
                assert increase * 10000 > amount.replacement * 500
            return Offer(
                amount.nano + int(case == "principal"),
                amount.fee + 1000 if case != "ceiling" else amount.reserve + 1,
                amount.reserve + int(case == "ceiling"),
                amount.replacement + increase,
            )

        worker = fragment_dispatch.Dispatcher(
            c.shop, fragment_sales.Sales(c.fulfil.sales.data, price)
        )
        expected = Stage.DELIVERED if case == "small" else Stage.FAILED
        assert await worker.process(key) == expected
        after = await c.account()
        assert after.available == before.available - (
            sale.order.total if case == "small" else 0
        )
        assert after.purchase_hold == 0
    print("price_and_fee_ok", *cases, flush=True)


async def shortage(first: Customer, second: Customer) -> None:
    second.bot.joined = True
    for buyer in (first, second):
        uid = buyer.user.id
        if uid == NEW:
            await buyer.say("/start")
        await wallet.manual_credit(
            buyer.shop,
            uid,
            uid,
            uuid4(),
            300000 if uid == FAST else 600000,
            uuid4().hex,
            "آزمون",
        )
    async with first.shop.engine.begin() as db:
        version = await current(db)
    caps = {
        name: 10**10
        for name in ("order_nano", "auto_nano", "minute_nano", "hour_nano", "day_nano")
    }
    await commit(
        first.shop,
        FAST,
        Change.model_validate(
            {
                "action": "configure",
                "section": "limits",
                "value": caps,
                "confirmed": True,
                "revision": str(version.revision),
                "change_id": uuid4(),
                "reason": "آزمون کمبود",
            }
        ),
    )
    buyers = [first, second]
    offers = await asyncio.gather(*(quote(b, 10000) for b in buyers))
    before = [await b.account() for b in buyers]
    await asyncio.gather(*(b.click("sv_confirm") for b in buyers))
    states = [
        await b.fulfil.status(s.order.id) for b, s in zip(buyers, offers, strict=True)
    ]
    assert states.count(Stage.RESERVED) == 1 and states.count(Stage.QUOTED) == 1
    winner = states.index(Stage.RESERVED)
    loser = 1 - winner
    assert "sv_renew" in buyers[loser].dialog.issued
    assert await buyers[loser].account() == before[loser]
    assert (
        await buyers[winner].fulfil.process(offers[winner].order.id) == Stage.DELIVERED
    )
    assert (await buyers[winner].account()).balance == before[winner].balance - offers[
        winner
    ].order.total
    async with first.shop.engine.begin() as db:
        stock = await inventory(db, PURCHASE_WALLET)
        assert stock.held == 0 and 0 < stock.nano < offers[loser].nano
        assert not await db.scalar(
            text("select exists(select from shop.journal where not sandbox)")
        )
    print("stock_contention_ok one_winner no_real_journal", flush=True)


async def main() -> None:
    if (
        not __debug__
        or os.getenv("SHOP_ENVIRONMENT") != "test"
        or sys.argv[1:] not in ([], ["--margin"])
    ):
        raise PermissionError
    engine = Settings().engine()
    secret = SecretStr(secrets.token_hex(32))
    first = Customer(engine, FAST, secret, False)
    second = Customer(engine, NEW, secret, False)
    try:
        await configure(engine)
        if sys.argv[1:]:
            await changes(first, margin_only=True)
            return
        await deadlines(first)
        await outage(first)
        await changes(first)
        await shortage(first, second)
    finally:
        await first.bot.session.close()
        await second.bot.session.close()
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
