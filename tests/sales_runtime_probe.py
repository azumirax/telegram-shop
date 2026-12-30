"""از main تا ثبت تسویه در PostgreSQL موقت، بدون اتصال به تلگرام یا کارگزار."""

import asyncio
import os
import secrets
import time
from contextlib import nullcontext
from dataclasses import asdict
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, patch
from uuid import UUID, uuid4

from aiogram import Bot, Dispatcher
from aiogram.types import Contact, Message, PhotoSize, Update
from fragment_customer_probe import FAST, NEW, Cache, Customer, configure
from fragment_market_probe import DEST, TARGET, Local
from pydantic import SecretStr
from receipt_flow_probe import _WHITE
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
from app.sms_ir import SmsClient, SmsPolicy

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
    local = Local(engine)
    local.numeric = False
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
    problems: dict[str, list[str]] = {"stars": [], "premium": ["delivery"]}

    async def broker(request: dict[str, Any]) -> dict[str, object]:
        action = request["action"]
        calls.append(action)
        if action == "ready":
            return {"kind": request["kind"], "issues": problems[request["kind"]]}
        if action == "quote":
            item = Product(**request["product"])
            if problems[item.kind]:
                raise OSError
            return asdict(await boundary.quote(item, myself=request["myself"])) | {
                "observed_until": int(time.time()) + 5
            }
        return {"stage": await boundary.worker().process(UUID(request["key"]))}

    revision = 1

    async def mode(name: str, *, grant: bool = False, success: bool = True) -> None:
        nonlocal revision
        approval: dict[str, object] = {}
        if name in {"limited", "public"}:
            status = await command(shop, settings, {"action": "status"})
            products = cast(dict[str, list[str]], status["products"])
            approval = {
                "policy_revision": status["policy_revision"],
                "products": [k for k, v in products.items() if not v],
            }
        state = await command(
            shop,
            settings,
            {
                **approval,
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

    sms = AsyncMock(return_value="sent")

    async def submit(**kwargs: Any) -> None:
        buyer.index += 1
        await buyer.feed(
            Update(
                update_id=buyer.index,
                message=Message(
                    message_id=buyer.index,
                    date=datetime.now(UTC),
                    chat=buyer.chat,
                    from_user=buyer.user,
                    **kwargs,
                ),
            )
        )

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
        snapshot = await command(shop, settings, {"action": "status"})
        assert snapshot["products"] == problems and snapshot["ready"]
        problems.update(stars=["rate"], premium=[])
        denied = await command(
            shop,
            settings,
            {
                "action": "set",
                "mode": "limited",
                "revision": revision,
                "confirmed": True,
                "grant_manager": False,
                "audience": [FAST],
                "products": ["stars"],
                "policy_revision": snapshot["policy_revision"],
            },
        )
        assert (
            not denied["ok"]
            and denied["reasons"] == ["changed"]
            and denied["revision"] == revision
            and denied["mode"] == "stopped"
        )
        problems.update(stars=[], premium=["delivery"])
        await mode("limited")
        buyer.bot.joined = False
        await buyer.say(BUTTONS["services"].label)
        assert buyer.dialog.page == "join"
        buyer.bot.joined = True
        await buyer.click("check_join")
        assert (
            "fg_buy_stars" in buyer.dialog.issued
            and "fg_buy_premium" not in buyer.dialog.issued
        )
        before_credit = await quote(buyer)
        assert "fg_pay" not in buyer.dialog.issued
        async with Customers(shop, buyer.bot).action(FAST) as a:
            assert not a.profile.eligible and not (await wallet.statement(a)).balance
            try:
                await boundary.worker().sales.confirm(a, before_credit)
            except PermissionError:
                pass
            else:
                raise AssertionError
        await buyer.click("sv_credit")
        await buyer.click("verify_phone")
        await submit(
            contact=Contact(
                user_id=FAST, phone_number="09000000000", first_name="نمونه"
            )
        )
        assert buyer.dialog.page == "otp" and sms.await_count == 1
        assert sms.await_args
        await buyer.say(sms.await_args.args[1])
        await buyer.click("card")
        await buyer.say("150000")
        await buyer.click("get_card")
        deposit = buyer.dialog.deposit
        assert deposit
        file_id = "test_image"
        photo = PhotoSize(file_id=file_id, file_unique_id=file_id, width=1, height=1)
        info = SimpleNamespace(
            file_unique_id=file_id, file_size=len(_WHITE), file_path="photos/sample.jpg"
        )
        with (
            patch.object(buyer.bot, "get_file", AsyncMock(return_value=info)),
            patch.object(
                buyer.bot,
                "download_file",
                AsyncMock(
                    side_effect=lambda path, destination, timeout: destination.write(
                        _WHITE
                    )
                ),
            ),
        ):
            await submit(photo=[photo])
        async with Customers(shop, buyer.bot).action(FAST) as a:
            assert not a.profile.trial and a.profile.verified_at
            assert not (await wallet.statement(a)).balance and not local.sent
            assert (await wallet.get_deposit(a, deposit)).state == wallet.State.REVIEW
            rev = await a.db.scalar(
                text("SELECT revision FROM shop.receipts WHERE deposit_id=:id"),
                {"id": deposit},
            )
        assert (
            await wallet.review(
                shop,
                NEW,
                FAST,
                deposit,
                amount=150000,
                revision=rev,
                transfer=uuid4().hex,
                reason="تطبیق ساختگی",
                bank_amount=150000,
                matched=True,
                resolved=False,
            )
            == wallet.State.SETTLED
        )
        await buyer.click("track")
        await buyer.click("sv_resume")
        await buyer.click("sv_quote")
        live = buyer.key
        assert live != before_credit
        assert "آزمایشی" not in buyer.bot.body and not local.sent
        await buyer.click("fg_pay")
        await delivered(live)
        report = await fragment_api.report(shop, NEW)
        assert not report["trial"]
        assert {i["id"]: i["state"] for i in cast(list[Any], report["orders"])} == {
            str(live): "delivered",
            str(before_credit): "cancelled",
        }
        await buyer.say(BUTTONS["orders"].label)
        await buyer.click("fg_history")
        await buyer.say(str(live))
        assert buyer.dialog.service_step == "receipt" and str(live) in buyer.bot.body
        problems.update(stars=["rate"], premium=[])
        await mode("public")
        await buyer.say(BUTTONS["services"].label)
        assert (
            "fg_buy_premium" in buyer.dialog.issued
            and "fg_buy_stars" not in buyer.dialog.issued
        )
        problems.update(stars=[], premium=["delivery"])
        await buyer.say(BUTTONS["services"].label)
        await buyer.click("fg_buy_stars")
        await buyer.say("5000")
        await buyer.say("@" + TARGET)
        await buyer.click("sv_quote")
        await buyer.click("sv_credit")
        await buyer.click("card")
        await buyer.say("300000")
        assert buyer.dialog.resume_sale
        problems.update(stars=["rate"], premium=[])
        await buyer.click("get_card")
        assert calls[-1] == "quote"
        async with engine.connect() as db:
            assert (
                await db.scalar(
                    text("SELECT count(*) FROM shop.deposits WHERE NOT sandbox")
                )
                == 1
            )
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
        patch.object(SmsClient, "send_status", sms),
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
