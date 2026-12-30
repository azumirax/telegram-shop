"""از main تا ثبت تسویه در PostgreSQL موقت، بدون اتصال به تلگرام یا کارگزار."""

import asyncio
import os
import secrets
from contextlib import nullcontext
from dataclasses import asdict
from typing import Any, cast
from unittest.mock import AsyncMock, patch
from uuid import UUID, uuid4

from aiogram import Bot, Dispatcher
from fragment_customer_probe import FAST, NEW, Cache, Customer, configure
from fragment_market_probe import DEST, TARGET, Local
from pydantic import SecretStr
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from app import fragment_api, wallet
from app.appearance import BUTTONS
from app.bot import __main__ as startup
from app.config import Settings
from app.customers import Customers
from app.fragment_fulfilment import Market
from app.fragment_intents import Intents
from app.fragment_policy import LIVE_WALLET
from app.fragment_source import Product
from app.fragment_source.service import Service
from app.fragment_source.session import ServerSession
from app.private_data import PrivateData
from app.providers import Providers
from app.rules import Method, load_policy, write_rules
from app.sales_admin import command
from app.sms_ir import SmsPolicy

STAFF = FAST + 100


class Memory(Cache):
    def pubsub(self) -> Any:
        async def waiting(**kwargs: object) -> None:
            await asyncio.Event().wait()

        bus = AsyncMock()
        bus.get_message.side_effect = waiting
        return nullcontext(bus)


async def exercise(engine: AsyncEngine) -> None:
    if os.environ.get("SHOP_ENVIRONMENT") != "test" or not __debug__:
        raise PermissionError
    await configure(engine, stock_nano=300 * 10**9, order_nano=110 * 10**9)
    secret = SecretStr(secrets.token_hex(32))
    settings = Settings.model_validate(
        {
            "environment": "production",
            "production_allowed": True,
            "manager_id": STAFF,
            "owner_id": NEW,
            "data_key": secret,
            "db_password": "x" * 32,
            "redis_password": "x" * 32,
            "phone_ready": "true",
            "bot_token": "999:dummy",
            "phone_secret": "y" * 32,
            "card_number": "4242" * 4,
            "card_holder": "ساختگی",
        }
    )
    shop = settings.shop(engine)
    assert shop
    await Providers(
        shop, secret, phone_ready=True, panel_origin=settings.panel_origin
    ).initialize(NEW, "sms", SecretStr("fake-sms-key"))
    async with engine.begin() as db:
        rules = await load_policy(db, write=True)
        await write_rules(
            db,
            NEW,
            rules,
            rules.rules.model_copy(
                update={
                    "methods": (Method.MANUAL, Method.CARD),
                    "sms": SmsPolicy(template_id=12),
                }
            ),
            "آزمون",
        )
        await db.execute(
            text(
                "UPDATE shop.providers SET enabled=true,last_test_result='ok' WHERE name='sms'"
            )
        )
        await db.execute(
            text("""UPDATE shop.customers SET phone_suffix='0000',phone_digest=:phone,verified_at=clock_timestamp()
            WHERE user_id=:buyer"""),
            {"phone": secrets.token_bytes(32), "buyer": FAST},
        )
    local = Local(engine)
    local.lost = False
    local.received = local.settled = True
    boundary = Market(
        shop,
        Service(
            cast(ServerSession, local),
            Intents(
                shop, PrivateData(secret), NEW, customer_orders=True, sandbox=False
            ),
        ),
        local,
        (DEST,),
        sandbox=False,
    )
    calls = []

    async def broker(request: dict[str, Any]) -> dict[str, object]:
        action = request["action"]
        calls.append(action)
        if action == "ready":
            return {"issues": []}
        if action == "quote":
            return asdict(
                await boundary.quote(
                    Product(**request["product"]), myself=request["myself"]
                )
            )
        return {"stage": await boundary.worker().process(UUID(request["key"]))}

    revision = 1

    async def mode(name: str, *, grant: bool = False, success: bool = True) -> None:
        nonlocal revision
        state = await command(
            shop,
            settings,
            {
                "action": "set",
                "mode": name,
                "revision": revision,
                "confirmed": True,
                "grant_manager": grant,
                "audience": [FAST] if name == "limited" else [],
            },
        )
        assert state["ok"] == success, state["reasons"]
        revision += int(success)
        assert state["revision"] == revision

    async def delivered(key: UUID) -> None:
        async with asyncio.timeout(15):
            async with engine.connect() as db:
                while (  # noqa: ASYNC110 - استعلام نتیجه پایدار worker از اتصال مستقل
                    await db.scalar(
                        text("SELECT state FROM shop.orders WHERE id=:id"), {"id": key}
                    )
                    != "delivered"
                ):
                    await asyncio.sleep(0.15)

    cache = Memory()
    staff = Customer(engine, STAFF, secret, False, shop=shop)
    buyer = Customer(engine, FAST, secret, False, shop=shop)
    buyer.index = 200

    async def polling(dp: Dispatcher, bot: Bot, **kwargs: object) -> None:
        for c in (staff, buyer):
            c.cache = cache
            c.dp = dp
            await c.say(BUTTONS["services"].label)
            assert "fg_buy_stars" not in c.dialog.issued

        async def quote(c: Customer) -> UUID:
            await c.say(BUTTONS["services"].label)
            await c.click("fg_buy_stars")
            await c.say("250")
            await c.say("@" + TARGET)
            await c.click("sv_quote")
            return c.key

        await mode("test", grant=True)
        abandoned = await quote(staff)
        await staff.click("sv_credit")
        await staff.click("card")
        await staff.say("100000")
        assert staff.dialog.page == "quote"
        await staff.click("get_card")
        assert "4242" not in staff.bot.body
        await staff.click("sv_resume")
        await staff.click("sv_quote")
        assert staff.key != abandoned
        stale = staff.tap("sv_confirm")
        await mode("test")
        await staff.feed(stale)
        async with Customers(shop, staff.bot).action(STAFF) as a:
            assert (
                not a.profile.trial
                and not a.profile.eligible
                and not (await wallet.statement(a)).balance
            )
        await mode("test", grant=True)
        key = await quote(staff)
        await staff.click("sv_confirm")
        await delivered(key)
        assert not calls
        await mode("stopped")
        await mode("limited", success=False)
        async with engine.begin() as db:
            await db.execute(
                text("""INSERT INTO shop.fragment_policy(revision,actor,value,paused,cause,action,reason,sandbox)
                SELECT revision+1,actor,value,false,'','resume','آزمون',false FROM shop.fragment_policy ORDER BY revision DESC LIMIT 1""")
            )
            await db.execute(
                text("""INSERT INTO shop.ton_stock(source,wallet,sandbox,nano,cost,actor_id,reason)
                SELECT :fresh,:wallet,false,nano,cost,actor_id,reason FROM shop.ton_stock WHERE sandbox"""),
                {"wallet": LIVE_WALLET, "fresh": secrets.token_bytes(32)},
            )
        await mode("limited")
        async with Customers(shop, buyer.bot).action(FAST) as a:
            assert (
                not a.profile.trial
                and a.profile.verified_at
                and not (await wallet.statement(a)).balance
            )
        await wallet.manual_credit(
            shop, NEW, FAST, uuid4(), 150000, uuid4().hex, "واریز ساختگی"
        )
        live = await quote(buyer)
        assert "آزمایشی" not in buyer.bot.body and not local.sent
        await buyer.click("fg_pay")
        await delivered(live)
        report = await fragment_api.report(shop, NEW)
        assert not report["trial"] and len(cast(list[Any], report["orders"])) == 1
        await mode("public")
        await mode("test")
        async with engine.begin() as db:
            assert (
                await db.scalar(
                    text("SELECT count(*) FROM shop.journal WHERE order_id IS NOT NULL")
                )
                == 2
            )
            assert (
                await db.scalar(
                    text(
                        "SELECT count(DISTINCT sandbox) FROM shop.order_results r JOIN shop.orders o ON o.id=r.order_id"
                    )
                )
                == 2
            )
            assert await db.scalar(
                text(
                    "SELECT verified_at IS NULL FROM shop.customers WHERE user_id=:id"
                ),
                {"id": STAFF},
            )
        assert len(local.sent) == 1
        print("ورودی اصلی، دو دامنه، مدیر، لغو، شارژ، تأمین و تسویه موفق")

    with (
        patch.object(startup, "Settings", return_value=settings),
        patch.object(Settings, "engine", return_value=engine),
        patch.object(startup, "Redis", return_value=nullcontext(cache)),
        patch("app.bot.Bot", return_value=staff.bot),
        patch.object(Dispatcher, "start_polling", polling),
        patch(
            "app.fragment_provider.RemoteMarket._call", AsyncMock(side_effect=broker)
        ),
    ):
        await startup.main()


if __name__ == "__main__":
    asyncio.run(exercise(Settings().engine()))
