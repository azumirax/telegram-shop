"""برای هر خدمت با PostgreSQL جدا از عملیات واقعی و دو مشتری ساختگی."""

import asyncio
import secrets
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch
from uuid import UUID, uuid4

from fastapi import Request
from pydantic import SecretStr
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from app import orders
from app.auth import Session
from app.bot.service_management import _entry, _overview
from app.customers import CustomerAction, locked_profile
from app.orders import Stage
from app.private_data import PrivateData
from app.rules import Method, change_policy, load_policy
from app.service_dispatch import Dispatcher, Evidence, Offer, Ticket
from app.service_reports import history, report, tracking
from app.service_sales import Sale, Selection, TrialSales
from app.service_settings import ServiceSettings, change_settings, settings_for
from app.service_simulation import Simulator
from app.shop import ConflictError, Shop
from app.wallet import manual_credit, statement

ITEMS = (
    Selection(service="stars", units=100, peer=811),
    Selection(service="premium", units=3, peer=812),
    Selection(service="gift", units=1, gift=2, peer=813),
    Selection(service="boost", units=2, peer=-1000000000814),
    Selection(service="reaction", units=25, peer=-1000000000815, post=42),
)


class Faults:
    name = "trial-a"

    def __init__(self) -> None:
        self.mode = ""
        self.calls = 0
        self.proof: Evidence | None = None

    async def prepare(self, sale: Sale) -> Offer:
        if self.mode == "offline":
            raise TimeoutError
        return Offer(
            Ticket.for_sale(sale),
            370000 if self.mode == "price" else 360000,
            100 if self.mode == "fee" else 10,
            datetime.now(UTC) + timedelta(minutes=1),
        )

    async def submit_once(self, offer: Offer) -> None:
        self.calls += 1
        self.proof = Evidence(
            offer.ticket,
            "delivered",
            secrets.token_bytes(32),
            offer.cost,
            offer.fee,
            True,
        )
        raise TimeoutError

    async def lookup(self, ticket: Ticket) -> Evidence | None:
        if self.mode == "down":
            raise ConnectionError
        return self.proof


async def exercise(engine: AsyncEngine) -> None:
    owner = 939000
    shop = Shop(engine, owner, None, "مالک", "مدیر", trial_owner_id=owner)
    async with engine.begin() as db:
        prior = await load_policy(db)
    rules = prior.rules.model_copy(
        update={"methods": (Method.MANUAL,), "minimum": 1, "maximum": 650000}
    )
    policy = await change_policy(shop, owner, prior.revision, rules, "آزمون خدمات")
    try:
        for i, item in enumerate(ITEMS):
            await scenario(engine, item, owner + 2 * i)
    finally:
        await change_policy(
            shop, owner, policy.revision, prior.rules, "بازگشت از آزمون"
        )


async def scenario(engine: AsyncEngine, item: Selection, owner: int) -> None:
    users = (owner, owner + 1)
    shops = {u: Shop(engine, u, None, "مالک", "مدیر", trial_owner_id=u) for u in users}
    async with engine.begin() as db:
        await db.execute(
            text("INSERT INTO shop.customers(user_id) VALUES (:a),(:b)"),
            {"a": owner, "b": owner + 1},
        )
    for u in users:
        await manual_credit(shops[u], u, u, uuid4(), 600000, uuid4().hex, "آزمایش")
    shop = shops[owner]
    sales = TrialSales(PrivateData(SecretStr(secrets.token_hex(32))))
    faults = Faults()
    worker = Dispatcher(engine, sales, {"trial-a": faults})
    service = item.service

    @asynccontextmanager
    async def user(actor: int) -> AsyncIterator[CustomerAction]:
        async with engine.begin() as db:
            policy = await load_policy(db)
            yield CustomerAction(
                db, await locked_profile(db, actor, trial_owner_id=actor), policy
            )

    async def save(value: ServiceSettings) -> None:
        current = await settings_for(shop, owner, service)
        await change_settings(
            shop, owner, service, current.revision, value, "تنظیم نمونه", confirmed=True
        )

    async def issue(actor: int = owner) -> UUID:
        async with user(actor) as a:
            key = uuid4()
            sale = await sales.issue(a, key, item)
            assert sale.order.total == 361500
            assert sale == await sales.issue(a, key, item)
            return key

    async def confirm(key: UUID, actor: int = owner) -> Stage:
        async with user(actor) as a:
            return await sales.confirm(a, key)

    policy = ServiceSettings(
        enabled=True,
        min_units=50 if service == "stars" else 1,
        max_units=item.units,
        stock=2 * item.units,
        unit_cost=360000 // item.units,
        fee=10,
        max_fee_toman=20,
        markup_toman=1500,
        min_profit_toman=1200,
    )
    await save(policy)
    cancel = await issue()
    async with user(owner) as a:
        assert await orders.cancel(a, cancel) == Stage.CANCELLED
    assert await confirm(cancel) == Stage.CANCELLED
    expired = await issue()
    with (
        patch(
            "app.service_sales._now", return_value=datetime.now(UTC) + timedelta(days=2)
        ),
        patch("app.orders._now", return_value=datetime.now(UTC) + timedelta(days=2)),
    ):
        assert await confirm(expired) == Stage.EXPIRED
    for mode in ("price", "fee", "offline"):
        key = await issue()
        assert await confirm(key) == Stage.RESERVED
        faults.mode = mode
        assert await worker.process(key) == Stage.FAILED
        assert faults.calls == 0

    # اعتبار فقط برای یکی از دو سفارش کافی است.
    k1, k2 = await issue(), await issue()
    result = await asyncio.gather(confirm(k1), confirm(k2), return_exceptions=True)
    assert (
        result.count(Stage.RESERVED) == 1
        and sum(isinstance(r, ConflictError) for r in result) == 1
    )
    held = (k1, k2)[result.index(Stage.RESERVED)]
    stale = await issue()
    policy = policy.model_copy(update={"stock": item.units})
    await save(policy)
    with suppress(ConflictError):
        await confirm(stale)
        raise AssertionError("Stale policy")
    faults.mode = ""
    assert await worker.process(held) == Stage.FAILED
    assert faults.calls == 0

    rejected = await issue()
    assert await confirm(rejected) == Stage.RESERVED
    assert await worker.process(rejected) == Stage.UNKNOWN
    decline = faults.proof
    assert decline
    faults.proof = replace(decline, outcome="rejected", cost=0, fee=0)
    assert await worker.process(rejected) == Stage.FAILED
    async with user(owner) as a:
        wallet = await statement(a)
        assert wallet.matches and wallet.available == 600000

    # موجودی خدمت تنها برای یکی از دو مشتری کافی است.
    keys = [await issue(u) for u in users]
    with suppress(PermissionError):
        await confirm(keys[0], users[1])
        raise AssertionError("Cross-user access")
    stock_result = await asyncio.gather(
        *(confirm(k, u) for k, u in zip(keys, users, strict=True)),
        return_exceptions=True,
    )
    assert (
        stock_result.count(Stage.RESERVED) == 1
        and sum(isinstance(r, ConflictError) for r in stock_result) == 1
    )
    index = stock_result.index(Stage.RESERVED)
    uid, key = users[index], keys[index]
    assert await confirm(key, uid) == Stage.RESERVED
    faults.mode = "down"
    await asyncio.gather(worker.process(key), worker.process(key))
    assert faults.calls == 2
    # تغییر تامین‌کننده حین قطع پاسخ نباید مسیر پیگیری را عوض کند.
    await save(
        policy.model_copy(update={"provider": "trial-b", "stock": 2 * item.units})
    )
    recovered = Dispatcher(
        engine,
        sales,
        {"trial-a": faults, "trial-b": Simulator(shops[uid], "trial-b", sales)},
    )
    assert key in await recovered.pending(actor=uid)
    assert await recovered.process(key) == Stage.UNKNOWN
    original = faults.proof
    assert original and original.ticket.item == item
    faults.mode = ""
    for bad in (
        None,
        replace(original, final=False),
        replace(original, receipt=decline.receipt),
        replace(original, cost=1),
        replace(original, fee=3),
        replace(original, ticket=replace(original.ticket, payment=uuid4())),
        replace(
            original,
            ticket=replace(
                original.ticket, item=item.model_copy(update={"peer": item.peer + 1})
            ),
        ),
    ):
        faults.proof = bad
        assert await recovered.process(key) == Stage.UNKNOWN
    async with user(uid) as a:
        pending = await statement(a)
        assert (
            pending.matches
            and pending.purchase_hold == 361500
            and pending.available == 238500
        )
        assert (await tracking(a, key))["paid"] is None
    faults.proof = original
    await asyncio.gather(recovered.process(key), worker.process(key))
    assert await recovered.process(key) == Stage.DELIVERED and faults.calls == 2
    assert key not in await recovered.pending(actor=uid)
    async with user(uid) as a:
        paid = await statement(a)
        assert paid.balance == 238500 and paid.matches and not paid.purchase_hold
        assert (await statement(a, sandbox=False)).balance == 0
        assert (await tracking(a, key))["receipt"] == original.receipt
        assert (await history(a, 1))[0][0][0] == key
    # پاسخ گم‌شده شبیه‌ساز پایدار، با نمونه تازه و اثبات تنها یک تحویل
    second = users[1 - index]
    another = await issue(second)
    assert await confirm(another, second) == Stage.RESERVED

    def restarted() -> Dispatcher:
        return Dispatcher(
            engine, sales, {"trial-b": Simulator(shops[second], "trial-b", sales)}
        )

    assert await restarted().process(another) == Stage.UNKNOWN
    assert await restarted().process(another) == Stage.DELIVERED
    assert await restarted().process(another) == Stage.DELIVERED
    async with engine.connect() as db:
        assert (
            await db.scalar(
                text("""
            SELECT count(*) FROM shop.journal j JOIN shop.orders o ON j.order_id=o.id
            WHERE o.service=:service AND j.sandbox AND j.amount=-361500
        """),
                {"service": service},
            )
            == 2
        )
        assert (
            await db.scalar(
                text("""
            SELECT count(*) FROM shop.service_simulated t JOIN shop.orders o USING(payment_id)
            WHERE o.service=:service
        """),
                {"service": service},
            )
            == 1
        )
    request = Request(
        {"type": "http", "app": SimpleNamespace(state=SimpleNamespace(shop=shop))}
    )
    view = await report(
        request, Session(owner, "demo"), service, state=Stage.DELIVERED, q=key
    )
    assert (
        view["available"] == "0"
        and "1490" in str(view["items"])
        and original.receipt.hex() in str(view["items"])
    )
    assert "peer" not in str(view) and "destination" not in str(view)
    await _overview(shop, owner, service)
    assert (await _entry(shop, owner, service, None, 1, key))[0] is not None
    await save(ServiceSettings())
