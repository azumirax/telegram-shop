"""آزمون کوتاه روی پایگاه خالی test، با ربات واقعی و پاسخ‌های کاملاً محلی."""

import asyncio
import json
import os
import secrets
import time
from collections.abc import Mapping
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from typing import cast
from unittest.mock import Mock, patch
from uuid import UUID

from aiogram import Dispatcher
from fragment_customer_probe import FAST, NEW, Customer, configure
from pydantic import SecretStr
from redis.asyncio import Redis
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine

from app import fragment_api, orders
from app.appearance import BUTTONS, MESSAGES
from app.bot import Worker
from app.config import Settings
from app.customers import Customers
from app.fragment_fulfilment import Chain, Delivery, Market, Plan
from app.fragment_intents import Intents
from app.fragment_sales import Offer
from app.fragment_source import Invoice, Product
from app.fragment_source.client import Payer
from app.fragment_source.connection import Connection
from app.fragment_source.inspection import (
    FeeEstimate,
    InvoiceExpectation,
    PaymentEvidence,
)
from app.fragment_source.service import Service
from app.fragment_source.session import Identity, ServerSession
from app.orders import Stage
from app.private_data import PrivateData
from app.sales_admin import command

DEST = "0:" + "12" * 32
TARGET = "ordinary_friend"
PRICES = {3: 16400000000, 6: 21900000000, 12: 39600000000}


def digest(s: str) -> bytes:
    return sha256(s.encode()).digest()


class Local:
    def __init__(self, engine: AsyncEngine):
        self.engine = engine
        self.payer = Payer("0:" + "13" * 32, "23" * 32, "YQ==")
        self.identity = Identity(999, self.payer)
        self.connection = Connection(
            timeout=5, spacing=0.00001, rate_floor=1, on_stop=lambda state: None
        )
        self.connection.authorize(expires_at=int(time.time()) + 600)
        self.references: dict[str, int] = {}
        self.signatures: set[str] = set()
        self.sent: set[bytes] = set()
        self.reports: set[str] = set()
        self.modes: dict[str, list[str]] = {}
        self.settled = False
        self.received = False
        self.lost = True
        self.reject = False
        self.interrupt = False
        self.revoke = False
        self.numeric = True
        self.wrong = False
        self.seqno = 7

    async def _price_locked(self, product: Product, *, customer: bool = False) -> int:
        assert customer and product.kind == "premium"
        return PRICES[product.amount]

    async def call(
        self, page: str, method: str, fields: Mapping[str, str | int]
    ) -> tuple[int, bytes]:
        data: dict[str, object] = {"ok": True}
        if method.startswith("search"):
            target = fields["query"]
            assert target in {TARGET, "ordinary_buyer"}
            data["found"] = {
                "username": target,
                "recipient": "token_" + str(target),
                **(
                    {"recipient_id": FAST if target == "ordinary_buyer" else 333}
                    if self.numeric
                    else {"name": "Example", "myself": False}
                ),
            }
        elif method == "updateStarsPrices":
            assert fields["stars"] == "0"
            amount = int(fields["quantity"]) * 20500000
            data["cur_price"] = (
                f'<span class="icon-ton">{amount // 10**9}<span class="mini-frac">.{amount % 10**9:09d}</span></span>'
            )
        elif method.startswith("init"):
            async with self.engine.connect() as db:
                # خواندن از اتصال دیگر دقیقاً در مرز ایجاد درخواست
                assert await db.scalar(
                    text("""SELECT EXISTS(SELECT FROM shop.orders o
                   JOIN shop.journal j ON j.order_id=o.id JOIN shop.fragment_intents i ON i.payment_id=o.payment_id
                   WHERE o.state='reserved' AND j.amount=-o.total AND o.user_id=:uid AND i.phase='requested' AND i.customer=o.user_id)"""),
                    {"uid": FAST},
                )
            price = (
                PRICES[int(fields["months"])]
                if "months" in fields
                else int(fields["quantity"]) * 20500000
            )
            ref = f"example-{len(self.references)}"
            self.references[ref] = price
            data.update(req_id=ref, amount=f"{price // 10**9}.{price % 10**9:09d}")
        elif method.startswith("get"):
            ref = str(fields["id"])
            data.update(
                id=ref,
                transaction={
                    "from": self.payer.address,
                    "validUntil": int(time.time()) + 150,
                    "messages": [
                        {
                            "address": DEST,
                            "amount": str(self.references[ref]),
                            "payload": "YQ==",
                        }
                    ],
                },
            )
        elif "id" in fields:
            ref = str(fields["id"])
            assert ref in self.references
            modes = self.modes.setdefault(ref, [])
            modes.append(str(fields["mode"]))
            data.update(id=ref, need_update=len(modes) == 1)
            if len(modes) == 1:
                data["mode"] = "done"
        else:
            assert method in ("updateStarsBuyState", "updatePremiumState")
        return 200, json.dumps(data).encode()

    async def _report_purchase(
        self, product: Product, fields: Mapping[str, str | int]
    ) -> bytes:
        ref = str(fields["id"])
        assert self.settled and ref not in self.reports and ref in self.references
        self.reports.add(ref)
        return json.dumps({"id": ref, "ok": True}).encode()

    async def price(self, product: Product, nano: int) -> tuple[Offer, int]:
        return Offer(nano, 500000, 5000000, (nano + 299999) // 300000), int(
            time.time()
        ) + 90

    async def preflight(
        self, invoice: Invoice, expected: InvoiceExpectation
    ) -> tuple[FeeEstimate, PaymentEvidence]:
        if self.reject:
            raise ValueError
        now = int(time.time())
        proof = PaymentEvidence(
            "-239",
            self.payer.address,
            self.payer.public_key,
            "ab" * 32,
            42,
            self.seqno,
            now,
            300 * 10**9,
            "af" * 32,
        )
        fee = 500000
        return FeeEstimate(
            proof.digest(invoice, expected, fee=fee, checked=now, expires=now + 45),
            fee,
            now,
            now + 45,
        ), proof

    async def sign_once(self, plan: Plan) -> bytes:
        ref = plan.invoice.req_id
        assert ref not in self.signatures
        self.signatures.add(ref)
        if self.interrupt:
            raise asyncio.CancelledError
        if self.revoke:
            self.connection.revoke()
        return bytes.fromhex("b5ee9c72") + digest(ref) * 3

    def verify_packet(self, plan: Plan, packet: bytes) -> bytes:
        assert packet[4:] == digest(plan.invoice.req_id) * 3
        return digest("signed" + plan.invoice.req_id)

    async def submit_once(self, packet: bytes) -> None:
        assert packet not in self.sent
        self.sent.add(packet)
        self.seqno += 1
        if self.lost:
            self.lost = False
            raise TimeoutError

    async def chain(self, plan: Plan, signed_body: bytes) -> Chain | None:
        ref = plan.invoice.req_id
        return (
            Chain(digest("from" + ref), digest("to" + ref), signed_body, 490000)
            if self.settled
            else None
        )

    async def delivery(self, expected: InvoiceExpectation) -> Delivery | None:
        if not self.received:
            return None
        return Delivery(
            expected.payment,
            expected.req_id,
            expected.product,
            expected.telegram_id + int(self.wrong)
            if expected.telegram_id is not None
            else None,
            digest("delivery" + expected.req_id),
            True,
            recipient_hash=digest("another" if self.wrong else expected.recipient),
        )


async def exercise(engine: AsyncEngine) -> None:
    await configure(engine, stock_nano=300 * 10**9, order_nano=110 * 10**9)
    secret = SecretStr(secrets.token_hex(32))
    settings = Settings(owner_id=NEW, manager_id=FAST, data_key=secret)
    shop = settings.shop(engine)
    assert shop
    await command(
        shop,
        settings,
        {
            "action": "set",
            "mode": "test",
            "grant_manager": True,
            "revision": 1,
            "confirmed": True,
            "audience": [],
        },
    )
    async with engine.begin() as db:
        await db.execute(
            text("""UPDATE shop.customers SET phone_suffix='0000',
            phone_digest=:fake,verified_at=clock_timestamp() WHERE user_id=:uid"""),
            {"fake": digest("fixture"), "uid": FAST},
        )
    local = Local(engine)

    def market() -> Market:
        return Market(
            shop,
            Service(
                cast(ServerSession, local),
                Intents(shop, PrivateData(secret), NEW, customer_orders=True),
            ),
            local,
            (DEST,),
        )

    c = Customer(engine, FAST, secret, False, shop=shop)
    c.user = c.user.model_copy(update={"username": "ordinary_buyer"})

    def restart() -> None:
        worker = Worker(
            shop, cast(Redis, c.cache), "", data_key=secret, market=market()
        )
        c.dp = Dispatcher(disable_fsm=True)
        c.dp.message.register(worker.handle)
        c.dp.callback_query.register(worker.handle)

    restart()

    async def quote(
        product: str = "stars", units: int = 250, *, myself: bool = False
    ) -> UUID:
        await c.say(BUTTONS["services"].label)
        await c.click("fg_buy_" + product)
        await c.say(str(units))
        if myself:
            await c.click("sv_self")
        else:
            await c.say("@" + TARGET)
        assert c.dialog.service_step == "verify"
        await c.click("sv_quote")
        assert c.dialog.service_step in {"short", "quote"}
        assert TARGET not in c.dialog.model_dump_json()
        return c.key

    async def balance() -> int:
        value = await c.account()
        assert not value.purchase_hold and value.matches
        return value.balance

    async def cancel(key: UUID) -> Stage:
        async with engine.begin() as db:
            action = await orders.worker_account(db, key)
            assert (
                not action.profile.trial
                and action.profile.user_id != shop.trial_owner_id
            )
            return await orders.cancel(action, key)

    async def confirm(key: UUID) -> Stage:
        fresh = await market().quote(Product("stars", TARGET, 50), myself=None)
        async with Customers(shop, c.bot).action(FAST) as action:
            return await market().worker().sales.confirm(action, key, proposal=fresh)

    def future() -> datetime:
        return datetime.now(UTC) + timedelta(minutes=5)

    try:
        start = await balance()
        await quote()
        await c.click("sv_cancel")
        assert await balance() == start and not local.references
        await quote(units=5000)
        assert c.dialog.service_step == "short" and "sv_confirm" not in c.dialog.issued
        assert not local.references and await balance() == start
        await quote()
        assert (
            MESSAGES["fg_confirm_debit"].plain in c.bot.body
            and "@" + TARGET in c.bot.body
        )
        key = await c.accept(0)
        after = await balance()
        assert after < start and not local.references
        restart()
        first = market().worker()
        other = market().worker()
        await asyncio.gather(first.process(key), other.process(key))
        assert len(local.sent) == len(local.references) == 1 and not local.reports
        assert await cancel(key) == Stage.UNKNOWN
        assert await other.process(key) == Stage.UNKNOWN and await balance() == after
        with patch("app.fragment_fulfilment._now", return_value=future()):
            assert (
                await first.process(key) == Stage.UNKNOWN and await balance() == after
            )
        # حتی فراخوانی اشتباه تسویه یا برگشت در لایه پایین‌تر نباید از قید پایگاه عبور کند.
        for delivered in (False, True):
            try:
                async with engine.begin() as db:
                    action = await orders.worker_account(db, key)
                    await orders.finish(
                        action,
                        await orders.get_order(action, key),
                        delivered=delivered,
                        reason="delivered" if delivered else "rejected",
                        receipt=digest("false") if delivered else None,
                        cost=0,
                        fee=0,
                        fee_units=0,
                    )
            except IntegrityError as exc:
                assert getattr(exc.orig, "sqlstate", None) == "23514"
            else:
                raise AssertionError
        assert await balance() == after
        local.settled = True
        assert await first.process(key) == Stage.UNKNOWN
        restart()
        assert await market().worker().process(key) == Stage.UNKNOWN
        assert local.modes["example-0"] == ["new", "done"] and len(local.reports) == 1
        await c.click("sv_track")
        assert (
            c.dialog.service_step == "unknown"
            and MESSAGES["fg_debited"].plain in c.bot.body
        )
        await quote("premium", 3, myself=True)
        original = c.user
        c.user = c.user.model_copy(update={"username": "changed_buyer"})
        await c.click("sv_confirm")
        assert await balance() == after and len(local.references) == 1
        c.user = original
        await quote("premium", 3, myself=True)
        second = await c.accept(0)
        local.received = True
        assert await other.process(second) == Stage.DELIVERED
        assert (
            list(await asyncio.gather(first.process(key), other.process(key)))
            == [Stage.DELIVERED] * 2
        )
        await c.click("sv_track")
        assert c.dialog.service_step == "receipt"
        local.reject = True
        before = await balance()
        await quote()
        refund = await c.accept(0)
        assert await balance() < before
        assert (
            await first.process(refund) == await other.process(refund) == Stage.FAILED
        )
        assert await balance() == before
        await c.click("sv_track")
        assert MESSAGES["fg_refunded"].plain in c.bot.body
        local.reject = False
        for months in (6, 12):
            await quote("premium", months)
            confirmed = await c.accept(0)
            await market().worker().pending(None)
            assert await cancel(confirmed) == Stage.DELIVERED
        assert len(local.sent) == len(local.signatures) == len(local.reports) == 4
        async with engine.connect() as db:
            assert (
                await db.scalar(
                    text(
                        "SELECT count(*) FROM shop.journal WHERE refund_order_id IS NOT NULL"
                    )
                )
                == 1
            )
            assert (
                await db.scalar(
                    text("SELECT count(*) FROM shop.journal WHERE order_id IS NOT NULL")
                )
                == 5
            )
            assert (
                await db.scalar(
                    text(
                        "SELECT count(*) FROM shop.order_results WHERE fee_units=490000 AND profit>0"
                    )
                )
                == 4
            )
            assert not await db.scalar(
                text("SELECT EXISTS(SELECT FROM shop.journal WHERE NOT sandbox)")
            )
            assert (
                await db.scalar(
                    text(
                        "SELECT count(*) FROM shop.fragment_audit WHERE reason='page_done'"
                    )
                )
                == 1
            )
            assert await db.scalar(
                text(
                    "SELECT count(*) FROM shop.ton_notices WHERE kind='fragment' AND recipient=:owner"
                ),
                {"owner": NEW},
            )
        before = await balance()
        await quote(units=50)
        interrupted = await c.accept(0)
        local.interrupt = True
        with suppress(asyncio.CancelledError):
            await first.process(interrupted)
        local.interrupt = False
        assert await market().worker().process(interrupted) == Stage.UNKNOWN
        assert (
            len(local.sent) == 4
            and len(local.signatures) == 5
            and await balance() < before
        )
        with patch("app.fragment_fulfilment._now", return_value=future()):
            assert await other.process(interrupted) == Stage.FAILED
        assert (
            await first.process(interrupted) == Stage.FAILED
            and await balance() == before
        )
        # ورود به مرحلهٔ امضا پیش از ابطال نشست مجوز پخش بسته را حفظ نمی‌کند.
        await quote(units=50)
        revoked = await c.accept(0)
        local.revoke = True
        assert await other.process(revoked) == Stage.FAILED
        assert len(local.sent) == 4 and len(local.signatures) == 6
        assert await balance() == before
        local.revoke = False
        local.connection.authorize(expires_at=int(time.time()) + 600)
        racing = await quote(units=50)
        result = await asyncio.gather(confirm(racing), cancel(racing))
        assert result[0] == result[1] and result[0] in {Stage.RESERVED, Stage.CANCELLED}
        if result[0] == Stage.RESERVED:
            assert await balance() < before
            local.reject = True
            assert await first.process(racing) == Stage.FAILED
            local.reject = False
        assert await balance() == before and len(local.sent) == 4
        await quote(units=50)
        mismatch = await c.accept(0)
        local.wrong = True
        assert await other.process(mismatch) == Stage.UNKNOWN
        charged = await balance()
        assert charged < before
        local.wrong = False
        async with engine.begin() as db:
            await db.execute(
                text("""
                INSERT INTO shop.fragment_audit(order_id,actor,reason,detail)
                SELECT :key,:owner,'customer_lookup','{}' FROM generate_series(1,10)
            """),
                {"key": mismatch, "owner": NEW},
            )
        assert await first.process(mismatch) == Stage.UNKNOWN
        with patch.object(fragment_api, "_shop", return_value=shop):
            await fragment_api.status(
                Mock(), Mock(actor_id=NEW), fragment_api.Lookup(order_id=mismatch)
            )
        assert await first.process(mismatch) == Stage.DELIVERED
        assert await balance() == charged and len(local.sent) == 5
        print("۵ تحویل، رقابت لغو، توقف پیش از ارسال، برگشت قطعی و کنترل تطبیق گیرنده")
    finally:
        await c.bot.session.close()


async def main() -> None:
    if not __debug__ or os.getenv("SHOP_ENVIRONMENT") != "test":
        raise PermissionError
    engine = Settings().engine()
    try:
        await exercise(engine)
    finally:
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
