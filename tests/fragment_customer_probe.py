"""تمرین جداگانه مشتری از مسیر aiogram تا دفترکل. فقط روی پایگاه خالی موقت."""

import asyncio
import json
import os
import secrets
import sys
import time
from datetime import UTC, datetime
from typing import cast
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

from aiogram import Bot, Dispatcher
from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import (
    AnswerCallbackQuery,
    DeleteMessage,
    EditMessageReplyMarkup,
    EditMessageText,
    GetChatMember,
    SendMessage,
    SendRichMessage,
    TelegramMethod,
)
from aiogram.types import (
    CallbackQuery,
    Chat,
    ChatMemberLeft,
    ChatMemberMember,
    ChatMemberOwner,
    InlineKeyboardMarkup,
    Message,
    Update,
    User,
)
from pydantic import SecretStr
from redis.asyncio import Redis
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from app import ton_deposits, ton_settings, wallet
from app.appearance import BUTTONS
from app.bot import Worker
from app.bot.dialog import Dialog
from app.config import Settings
from app.customers import CustomerAction, locked_profile
from app.fragment_api import Change, commit
from app.fragment_dispatch import Dispatcher as Fulfilment
from app.fragment_policy import PURCHASE_WALLET
from app.fragment_sales import Sales
from app.orders import Stage
from app.private_data import PrivateData
from app.rules import Channel, Method, change_policy, load_policy
from app.shop import Shop
from app.ton_deposits import Incoming, Outcome, TestWallet
from app.ton_pricing import RateBook
from app.ton_runtime import DEPOSIT_WALLET, SALE_WALLET, TonRuntime
from app.ton_sales import TrialSales, inventory, record_stock
from app.ton_simulation import _toman, _wallet

NEW = 8134001
FAST = 8134002
# نشانی ساختگی آزمون کیف در همین پروژه
ADDRESS = "0QAAAQIDBAUGBwgJCgsMDQ4PEBESExQVFhcYGRobHB0eH_vs"


def trial(engine: AsyncEngine, actor: int) -> Shop:
    return Shop(engine, actor, None, "مالک", "مدیر", trial_owner_id=actor)


async def configure(
    engine: AsyncEngine, *, stock_nano: int = 10**10, order_nano: int = 10**9
) -> None:
    shop = trial(engine, NEW)
    async with engine.begin() as db:
        if await db.scalar(
            text("""
            SELECT EXISTS(SELECT FROM shop.customers) OR EXISTS(SELECT FROM shop.orders)
            OR EXISTS(SELECT FROM shop.fragment_policy) OR EXISTS(SELECT FROM shop.ton_stock)
            OR EXISTS(SELECT FROM shop.journal) OR EXISTS(SELECT FROM shop.fragment_intents)
        """)
        ):
            raise PermissionError
        prior = await load_policy(db)
        await db.execute(
            text("INSERT INTO shop.customers(user_id) VALUES (:id)"), {"id": FAST}
        )
    rules = prior.rules.model_copy(
        update={
            "methods": (Method.MANUAL,),
            "minimum": 1,
            "maximum": 650000,
            "channels": (
                Channel(chat_id=-55, title="آزمایش", url="https://t.me/example"),
            ),
        }
    )
    await change_policy(
        shop, NEW, prior.revision, rules, "آزمون جدا", check_channels=AsyncMock()
    )
    await wallet.manual_credit(
        trial(engine, FAST), FAST, FAST, uuid4(), 300000, uuid4().hex, "آزمون"
    )
    await ton_settings.change_settings(
        shop,
        NEW,
        0,
        ton_settings.trial_defaults().model_copy(update={"deposit_enabled": True}),
        "آزمون",
        confirmed=True,
    )
    await record_stock(
        shop,
        NEW,
        PURCHASE_WALLET,
        source=secrets.token_bytes(32),
        nano=stock_nano,
        cost=1000000,
        reason="آزمون",
        confirmed=True,
        terms={
            "method": "ton",
            "purchase_toman": "1000000",
            "trade_toman": "0",
            "withdrawal_toman": "0",
            "conversion_toman": "0",
            "reference_toman": "0",
            "usdt_micro": "0",
        },
    )
    product = {
        "enabled": True,
        "markup_bps": 0,
        "markup_toman": 300,
        "max_fee_toman": 200,
        "min_profit_toman": 100,
        "quote_seconds": 90,
    }
    parts = {
        "limits": {
            "order_nano": order_nano,
            "auto_nano": order_nano,
            "minute_nano": stock_nano,
            "hour_nano": stock_nano,
            "day_nano": stock_nano,
        },
        "drift": {"drift_bps": 500},
        "circuit": {"failures": 3, "window_seconds": 300, "warn_bps": 9000},
        "stars": {**product, "min_units": 50, "max_units": 10000},
        "premium": {**product, "min_units": 1, "max_units": 12},
    }
    for revision, (section, value) in enumerate(parts.items()):
        await commit(
            shop,
            NEW,
            Change.model_validate(
                {
                    "action": "configure",
                    "section": section,
                    "change_id": uuid4(),
                    "value": value,
                    "revision": str(revision),
                    "confirmed": True,
                    "reason": "آزمون جدا",
                }
            ),
        )
    await commit(
        shop,
        NEW,
        Change.model_validate(
            {
                "action": "resume",
                "revision": str(len(parts)),
                "confirmed": True,
                "reason": "آزمون جدا",
            }
        ),
    )


class Cache:
    """جایگزین حافظه موقت با انقضا و ثبت یک‌باره مشابه Redis."""

    def __init__(self) -> None:
        self.rows: dict[str, tuple[str, float]] = {}

    async def get(self, key: str) -> str | None:
        value = self.rows.get(key)
        return value[0] if value and value[1] > time.monotonic() else None

    async def set(self, key: str, value: str, *, nx: bool = False, ex: int) -> bool:
        if nx and await self.get(key) is not None:
            return False
        self.rows[key] = (value, time.monotonic() + ex)
        return True


class Telegram(Bot):
    """فقط مرز Bot API. دکمه‌ها از کیبوردی گرفته می‌شوند که واقعا ارسال شده است."""

    def __init__(self, actor: int) -> None:
        super().__init__("999:dummy")
        self.joined = actor != NEW
        self.inline: InlineKeyboardMarkup | None = None
        self.body = ""
        self.index = 100

    async def __call__[T](
        self, method: TelegramMethod[T], request_timeout: int | None = None
    ) -> T:
        if isinstance(method, GetChatMember):
            is_bot = method.user_id == self.id
            member = User(id=method.user_id, is_bot=is_bot, first_name="آزمایش")
            if is_bot:
                return cast(T, ChatMemberOwner(user=member, is_anonymous=False))
            return cast(
                T,
                ChatMemberMember(user=member)
                if self.joined
                else ChatMemberLeft(user=member),
            )
        if (
            isinstance(method, SendRichMessage)
            or isinstance(method, EditMessageText)
            and method.rich_message
        ):
            raise TelegramBadRequest(
                method=cast(TelegramMethod[object], method),
                message="Bad Request: rich messages are not supported",
            )
        if isinstance(
            method, (EditMessageReplyMarkup, DeleteMessage, AnswerCallbackQuery)
        ):
            if isinstance(method, EditMessageReplyMarkup) and method.reply_markup:
                self.inline = method.reply_markup
            return cast(T, True)
        if isinstance(method, (SendMessage, EditMessageText)):
            if isinstance(method.reply_markup, InlineKeyboardMarkup):
                self.inline = method.reply_markup
            self.body = method.text or ""
            if isinstance(method, SendMessage):
                self.index += 1
                return cast(
                    T,
                    Message(
                        message_id=self.index,
                        chat=Chat(id=int(str(method.chat_id)), type="private"),
                        date=datetime.now(UTC),
                        text=self.body,
                    ),
                )
            return cast(T, True)
        raise AssertionError(type(method).__name__)


class Customer:
    def __init__(
        self,
        engine: AsyncEngine,
        actor: int,
        secret: SecretStr,
        real: bool,
        *,
        shop: Shop | None = None,
    ) -> None:
        self.user = User(id=actor, is_bot=False, first_name="آزمایش")
        self.chat = Chat(id=actor, type="private")
        self.bot = Telegram(actor)
        self.shop = shop or trial(engine, actor)
        self.secret = secret
        data = PrivateData(secret)
        self.runtime = TonRuntime(
            TrialSales(
                SALE_WALLET,
                data,
                RateBook(_wallet, _toman, lambda: datetime.now(UTC), timeout_seconds=2),
            ),
            TestWallet(id=DEPOSIT_WALLET, address=ADDRESS),
            500000,
        )
        self.fulfil = Fulfilment(self.shop, Sales(data))
        self.cache = Cache()
        self.index = 0
        self.real = real
        self.waits = {
            "reading": 0.0,
            "funding": 0.0,
            "fragment": 0.0,
            "chain": 0.0,
            "delivery": 0.0,
        }
        self.restart()

    def restart(self) -> None:
        worker = Worker(
            self.shop,
            cast(Redis, self.cache),
            "",
            data_key=self.secret,
            ton=self.runtime,
        )
        self.dp = Dispatcher(disable_fsm=True)
        self.dp.message.register(worker.handle)
        self.dp.callback_query.register(worker.handle)

    @property
    def dialog(self) -> Dialog:
        return Dialog.model_validate_json(
            self.cache.rows[f"tg:999:chat:{self.user.id}"][0]
        )

    @property
    def key(self) -> UUID:
        value = self.dialog.service_id
        assert value
        return value

    async def pause(self, duration: float, kind: str = "reading") -> None:
        if not self.real:
            return
        started = time.monotonic()
        await asyncio.sleep(duration)
        self.waits[kind] += time.monotonic() - started

    async def say(self, value: str, seconds: float = 0) -> None:
        await self.pause(seconds)
        self.index += 1
        await self.feed(
            Update(
                update_id=self.index,
                message=Message(
                    message_id=self.index,
                    chat=self.chat,
                    date=datetime.now(UTC),
                    from_user=self.user,
                    text=value,
                ),
            )
        )

    async def feed(self, event: Update) -> None:
        await self.dp.feed_update(self.bot, event)

    def tap(self, action: str) -> Update:
        keys = self.bot.inline
        assert keys
        cb = next(
            (
                k.callback_data
                for row in keys.inline_keyboard
                for k in row
                if k.callback_data and k.callback_data.partition(":")[2] == action
            ),
            None,
        )
        if not cb or action not in self.dialog.issued:
            raise AssertionError(
                (
                    action,
                    self.dialog.page,
                    self.dialog.service_step,
                    self.dialog.ton_step,
                )
            )
        self.index += 1
        return Update(
            update_id=self.index,
            callback_query=CallbackQuery(
                id=str(self.index),
                chat_instance="probe",
                from_user=self.user,
                data=cb,
                message=Message(
                    message_id=self.dialog.active,
                    chat=self.chat,
                    date=datetime.now(UTC),
                    reply_markup=keys,
                ),
            ),
        )

    async def click(self, action: str, seconds: float = 0) -> None:
        await self.pause(seconds)
        await self.feed(self.tap(action))

    async def refresh_rates(self) -> None:
        policy = ton_settings.trial_defaults().pricing
        assert policy
        await self.runtime.sales.rates.refresh_if_due(policy)

    async def account(self) -> wallet.Statement:
        async with self.shop.engine.begin() as db:
            user = self.user.id
            a = CustomerAction(
                db,
                await locked_profile(db, user, trial_owner_id=self.shop.trial_owner_id),
                await load_policy(db),
            )
            value = await wallet.statement(a, sandbox=True)
            assert value.matches
            return value

    async def fund(self) -> None:
        original = self.key
        await self.click("sv_credit", 9)
        await self.refresh_rates()
        await self.click("ton_deposit", 8)
        await self.say("0.1", 11)
        assert self.dialog.ton_step == "invoice" and self.dialog.ton_id
        async with self.shop.engine.begin() as db:
            uid = self.user.id
            a = CustomerAction(
                db,
                await locked_profile(db, uid, trial_owner_id=uid),
                await load_policy(db),
            )
            invoice = await ton_deposits.get_invoice(a, self.dialog.ton_id)
            assert invoice
        await self.pause(122, "funding")
        event = Incoming(
            tx=secrets.token_bytes(32),
            position=1,
            previous_position=0,
            previous_tx=bytes(32),
            destination=ADDRESS,
            body=bytes(4) + invoice.memo.encode("ascii"),
            received_at=datetime.now(UTC),
            nano=invoice.nano,
            testnet=True,
            final=True,
            internal=True,
            native=True,
            success=True,
            bounced=False,
        )
        assert (
            await ton_deposits.apply_incoming(self.shop, self.runtime.receiver, event)
            == Outcome.CREDITED
        )
        self.restart()
        await self.click("ton_check_deposit")
        assert self.dialog.ton_step == "credited" and self.key == original
        await self.click("sv_resume", 8)
        assert self.dialog.service_step == "quote" and self.key != original

    async def accept(self, think: float) -> UUID:
        assert self.dialog.service_step == "quote"
        key = self.key
        before = await self.account()
        await self.pause(think)
        # دو رویداد مجزای همان دکمه، سپس تکرار خود به‌روزرسانی تلگرام.
        first, second = self.tap("sv_confirm"), self.tap("sv_confirm")
        await asyncio.gather(self.feed(first), self.feed(second))
        await self.feed(first)
        assert self.key == key and self.dialog.service_step == "saved"
        after = await self.account()
        async with self.shop.engine.connect() as db:
            total = await db.scalar(
                text("SELECT total FROM shop.orders WHERE id=:id"), {"id": key}
            )
        assert total and after.balance == before.balance - total
        assert not after.purchase_hold
        return key

    async def complete(self, key: UUID) -> None:
        assert await self.fulfil.claim(key)
        await self.pause(1.7, "chain")
        await self.fulfil.simulate_once(key)
        # گم شدن پاسخ انتقال و از نو ساخته شدن پردازشگر.
        self.fulfil = Fulfilment(self.shop, Sales(PrivateData(self.secret)))
        assert await self.fulfil.process(key) == Stage.UNKNOWN
        await self.click("sv_track")
        assert (
            self.dialog.service_step == "unknown"
            and "sv_confirm" not in self.dialog.issued
        )
        await self.pause(2.4, "delivery")
        await self.fulfil.simulate_delivery(key)
        assert await self.fulfil.process(key) == Stage.DELIVERED
        assert await self.fulfil.status(key) == Stage.DELIVERED
        await self.click("fg_check")
        assert self.dialog.service_step == "receipt" and str(key) in self.bot.body
        await self.say(BUTTONS["orders"].label)
        await self.click("fg_history")
        await self.click("fg." + key.hex)
        assert self.dialog.service_step == "receipt" and self.key == key
        assert not (await self.account()).purchase_hold

    async def purchase(self) -> None:
        start = time.monotonic()
        if self.user.id == NEW:
            await self.say("/start")
            if self.dialog.page != "join":
                await self.say(BUTTONS["account"].label)
            assert self.dialog.page == "join"
            await self.click("check_join", 9)
            assert self.dialog.page == "join"
            self.bot.joined = True
            await self.click("check_join", 11)
            await self.say(BUTTONS["account"].label, 10)
            assert self.dialog.page == "account"
            await self.say(BUTTONS["services"].label, 8)
            await self.click("fg_buy_premium", 8)
            await self.click("sv_back", 17)
            await self.click("fg_buy_stars", 9)
            await self.click("fg_pick_250", 17)
            await self.click("sv_back", 8)
            await self.say("۵۰", 10)
            await self.say("@wrong_user", 11)
            assert self.dialog.hint == "sv_invalid_target"
            await self.say("@demo_user", 12)
            assert self.dialog.service_step == "verify"
            await self.pause(23)
            await self.pause(0.7, "fragment")
            await self.click("sv_quote")
            assert (
                self.dialog.service_step == "short"
                and "sv_confirm" not in self.dialog.issued
            )
            await self.fund()
            key = await self.accept(34)
        else:
            await self.say(BUTTONS["services"].label)
            await self.click("fg_buy_stars", 1.3)
            await self.say("50", 2.4)
            await self.say("@demo_user", 2.2)
            await self.pause(4.5)
            await self.pause(0.7, "fragment")
            await self.click("sv_quote")
            key = await self.accept(3.2)
        accepted = time.monotonic()
        await self.complete(key)
        elapsed = time.monotonic() - start
        result = {
            "group": "novice" if self.user.id == NEW else "experienced",
            "real_clock": self.real,
            "elapsed": round(elapsed, 3),
            "to_confirmation": round(accepted - start, 3),
            "processing": round(elapsed - sum(self.waits.values()), 3),
            "events": self.index,
            **{name: round(value, 3) for name, value in self.waits.items()},
        }
        print(json.dumps(result), flush=True)

    async def order(self, kind: str, amount: int) -> UUID:
        await self.say(BUTTONS["services"].label)
        await self.click("fg_buy_" + kind)
        await self.say(str(amount))
        await self.say("@demo_user")
        await self.click("sv_quote")
        return await self.accept(0)


async def race(first: Customer, second: Customer) -> None:
    for kind, amount in [("premium", 3), ("stars", 250)]:
        keys = await asyncio.gather(
            first.order("stars", 100), second.order(kind, amount)
        )
        assert keys[0] != keys[1]
        workers = [first.fulfil, second.fulfil]
        claims = await asyncio.gather(
            *(w.claim(k) for w, k in zip(workers, keys, strict=True))
        )
        assert sum(claims) == 1
        a = claims.index(True)
        b = 1 - a
        # قصد ارسال تا دریافت مدرک، شماره بعدی کیف را مسدود می‌کند.
        assert not await workers[b].claim(keys[b])
        await workers[a].simulate_once(keys[a])
        assert await workers[a].status(keys[a]) == Stage.UNKNOWN
        charged = await (first, second)[a].account()
        await workers[b].pending(None)
        assert await workers[b].status(keys[b]) == Stage.DELIVERED
        assert await workers[a].status(keys[a]) == Stage.UNKNOWN
        assert (
            charged == await (first, second)[a].account() and not charged.purchase_hold
        )
        await workers[a].simulate_delivery(keys[a])
        await workers[a].pending(None)
        for c, k in zip([first, second], keys, strict=True):
            assert await c.fulfil.status(k) == Stage.DELIVERED
            await c.click("sv_track")
            assert c.key == k and c.dialog.service_step == "receipt"
            assert not (await c.account()).purchase_hold
    async with first.shop.engine.begin() as db:
        row = (
            await db.execute(
                text("""
            SELECT count(*) n,count(distinct o.id) orders,count(distinct payment_id) payments,
                count(distinct s.reference) refs,count(distinct r.receipt) receipts,
                count(distinct (e.detail->>'seqno')) seqnos,
                bool_and(o.sandbox AND j.sandbox AND o.user_id=j.user_id AND o.total=-j.amount
                 AND r.fee_units=t.fee AND e.reference=t.message AND o.state='delivered'
                 AND s.recipient='demo_user') consistent
            FROM shop.orders o JOIN shop.fragment_sales s ON o.id=s.order_id
            JOIN shop.order_results r ON r.order_id=o.id
            JOIN shop.order_events e ON e.order_id=o.id AND e.state='unknown'
            JOIN shop.journal j ON j.order_id=o.id
            JOIN shop.ton_simulated t USING(payment_id)
        """)
            )
        ).one()
        assert row.consistent and tuple(row[:-1]) == (6,) * 6
        assert (await inventory(db, PURCHASE_WALLET)).held == 0
        assert not await db.scalar(
            text("select exists(select from shop.journal where not sandbox)")
        )
    print("race_ok linked_orders=6 paired_dispatch=2 real_entries=0", flush=True)


async def main() -> None:
    if (
        not __debug__
        or os.getenv("SHOP_ENVIRONMENT") != "test"
        or sys.argv[1:] not in (["--quick"], ["--realtime"])
    ):
        raise PermissionError
    engine = Settings().engine()
    real = sys.argv[1] == "--realtime"
    secret = SecretStr(secrets.token_hex(32))
    try:
        await configure(engine)
        for_actor = [Customer(engine, actor, secret, real) for actor in (FAST, NEW)]
        try:
            for c in for_actor:
                await c.purchase()
            await race(*for_actor)
        finally:
            for c in for_actor:
                await c.bot.session.close()
    finally:
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
