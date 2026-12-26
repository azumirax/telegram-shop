"""قرارداد واقعی PostgreSQL با کیف، کاربر و شبکه کاملا ساختگی."""

import asyncio
import secrets
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from unittest.mock import patch
from uuid import UUID, uuid4

from pydantic import SecretStr
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine

from app import orders
from app.customers import CustomerAction, locked_profile
from app.orders import Stage
from app.private_data import PrivateData
from app.rules import Method, change_policy, load_policy
from app.shop import ConflictError, Shop
from app.ton_dispatch import Dispatcher, Evidence, Prepared
from app.ton_history import history
from app.ton_pricing import NANO, Pricing, Rate, RateBook
from app.ton_reports import summary, tracking
from app.ton_sales import Sale, TrialSales, inventory, record_stock
from app.ton_settings import (
    TonSettings,
    change_settings,
    settings_for,
    settings_history,
)
from app.wallet import manual_credit, statement

_A = 919401
_B = 919402
_ADDRESS = "0QAAAQIDBAUGBwgJCgsMDQ4PEBESExQVFhcYGRobHB0eH_vs"
_FEE = 1_000_000
_POLICY = Pricing(
    min_nano=100_000_000,
    max_nano=2 * NANO,
    markup_bps=500,
    max_fee_toman=1000,
    min_profit_toman=1000,
    max_age_seconds=360,
    quote_seconds=60,
)


def now() -> datetime:
    return datetime.now(UTC)


async def offer() -> tuple[Rate, int]:
    at = now()
    return Rate(
        source="wallet",
        pair="TON/USDT",
        value=Decimal("2.4"),
        as_of=at,
        received_at=at,
        valid_until=at + timedelta(minutes=6),
    ), 2 * NANO


async def reference() -> Rate:
    at = now()
    return Rate(
        source="swap_wallet",
        pair="USDT/TOMAN",
        value=Decimal(295000),
        as_of=at,
        received_at=at,
        valid_until=at + timedelta(minutes=6),
    )


class Network:
    def __init__(self) -> None:
        self.calls = 0
        self.high = False
        self.result: Evidence | None = None
        self.prepared: Prepared | None = None
        self.offline = False

    async def prepare(self, sale: Sale) -> Prepared:
        if self.offline:
            raise TimeoutError
        return Prepared(
            sale.wallet,
            sale.order.payment_id,
            sale.address,
            sale.memo,
            sale.price.nano,
            4 * _FEE if self.high else _FEE,
            self.calls + 1,
            now() + timedelta(seconds=30),
            secrets.token_bytes(32),
            True,
        )

    async def broadcast_once(self, prepared: Prepared) -> None:
        self.prepared = prepared
        self.calls += 1
        raise TimeoutError

    async def lookup(self, sale: Sale, message: bytes) -> Evidence | None:
        return self.result

    def proof(self) -> Evidence:
        p = self.prepared
        assert p
        internal = secrets.token_bytes(32)
        return Evidence(
            p.wallet,
            p.payment,
            p.message,
            True,
            True,
            "delivered",
            secrets.token_bytes(32),
            500_000,
            p.destination,
            p.memo,
            p.nano,
            internal,
            internal,
            True,
        )


async def exercise(engine: AsyncEngine) -> None:
    shops = {
        uid: Shop(engine, uid, None, "مالک", "مدیر", trial_owner_id=uid)
        for uid in (_A, _B)
    }
    shop = shops[_A]
    async with engine.begin() as db:
        prior = await load_policy(db)
        await db.execute(
            text("INSERT INTO shop.customers(user_id) VALUES (:a),(:b)"),
            {"a": _A, "b": _B},
        )
    rules = prior.rules.model_copy(
        update={"methods": (Method.MANUAL,), "minimum": 1, "maximum": 650000}
    )
    active = await change_policy(shop, _A, prior.revision, rules, "شارژ شبیه سازی")
    original = await settings_for(shop, _A)
    cfg = TonSettings(pricing=_POLICY, sale_enabled=True, reserve_nano=10_000_000)
    changed = await change_settings(
        shop, _A, original.revision, cfg, "سیاست آزمون", confirmed=True
    )
    assert (await settings_history(shop, _A))[0].current == cfg
    try:
        for uid, owner_shop in shops.items():
            await manual_credit(
                owner_shop, uid, uid, uuid4(), 600000, uuid4().hex, "شارژ ساختگی"
            )
        await trade(engine, shop)
    finally:
        await change_policy(
            shop, _A, active.revision, prior.rules, "بازگشت پس از آزمون"
        )
        await change_settings(
            shop,
            _A,
            changed.revision,
            original.value,
            "بازگشت پس از آزمون",
            confirmed=True,
        )


async def trade(engine: AsyncEngine, shop: Shop) -> None:
    @asynccontextmanager
    async def user(uid: int) -> AsyncIterator[CustomerAction]:
        async with engine.begin() as db:
            policy = await load_policy(db)
            yield CustomerAction(
                db, await locked_profile(db, uid, trial_owner_id=uid), policy
            )

    rates = RateBook(offer, reference, now, timeout_seconds=2)
    await rates.refresh_if_due(_POLICY)
    sales = TrialSales(uuid4(), PrivateData(SecretStr(secrets.token_hex(32))), rates)
    network = Network()
    worker = Dispatcher(engine, sales, network, 3)
    await record_stock(
        shop,
        _A,
        sales.wallet,
        source=secrets.token_bytes(32),
        nano=930_000_000,
        cost=651000,
        reason="موجودی آزمون",
        confirmed=True,
    )

    async def issue(uid: int, half: bool = True) -> UUID:
        async with user(uid) as a:
            s = await sales.issue(
                a,
                uuid4(),
                address=_ADDRESS,
                memo="نمونه",
                fee_nano=_FEE,
                nano=NANO // 2 if half else None,
                budget=None if half else 148680,
            )
            assert s.price.total == (371700 if half else 148680)
            duplicate = await sales.issue(
                a,
                s.order.id,
                address=_ADDRESS,
                memo="نمونه",
                fee_nano=_FEE,
                nano=NANO // 2 if half else None,
                budget=None if half else 148680,
            )
            assert duplicate == s
            return s.order.id

    async def confirm(uid: int, key: UUID) -> Stage:
        async with user(uid) as a:
            return await sales.confirm(a, key)

    expired = await issue(_A)
    with (
        patch("app.ton_sales._now", return_value=now() + timedelta(minutes=2)),
        patch("app.orders._now", return_value=now() + timedelta(minutes=2)),
    ):
        assert await confirm(_A, expired) == Stage.EXPIRED
    cancelled = await issue(_A)
    async with user(_A) as a:
        assert await orders.cancel(a, cancelled) == Stage.CANCELLED
    assert await confirm(_A, cancelled) == Stage.CANCELLED
    high = await issue(_A)
    assert await confirm(_A, high) == Stage.RESERVED
    network.high = True
    assert await worker.process(high) == Stage.FAILED and network.calls == 0
    network.high = False
    keys = {uid: await issue(uid) for uid in (_A, _B)}
    try:
        await confirm(_B, keys[_A])
    except PermissionError:
        pass
    else:
        raise AssertionError("Cross-account access")
    results = await asyncio.gather(
        *(confirm(u, k) for u, k in keys.items()), return_exceptions=True
    )
    assert (
        results.count(Stage.RESERVED) == 1
        and sum(isinstance(r, ConflictError) for r in results) == 1
    )
    uid = list(keys)[results.index(Stage.RESERVED)]
    key = keys[uid]
    assert await confirm(uid, key) == Stage.RESERVED
    async with user(uid) as a:
        w = await statement(a)
        assert (
            w.balance == 600000 and w.available == 228300 and w.purchase_hold == 371700
        )
        assert (await inventory(a.db, sales.wallet)).held == 501_000_000
    network.offline = True
    assert await worker.process(key) == Stage.RESERVED
    network.offline = False
    await asyncio.gather(worker.process(key), worker.process(key))
    assert network.calls == 1
    fresh = Dispatcher(engine, sales, network, 3)
    assert await fresh.recover_one() == Stage.UNKNOWN
    snapshot = await summary(shop, _A, sales.wallet)
    assert snapshot.matches and snapshot.pending == 1 and snapshot.held_toman == 371700
    good = network.proof()
    for bad in [
        replace(
            good,
            outcome="not_sent",
            nano=0,
            outgoing=None,
            incoming=None,
            history_through=now(),
        ),
        replace(good, final=False),
        replace(good, nano=1),
        replace(good, incoming=None),
        replace(good, payment=uuid4()),
        replace(good, memo=""),
        replace(good, native=False),
        replace(good, testnet=False),
        replace(good, message=secrets.token_bytes(32)),
    ]:
        network.result = bad
        assert await fresh.recover_one() == Stage.UNKNOWN
    async with user(uid) as a:
        pending = await statement(a)
        assert pending == w
        entries, _ = await history(a, sales.wallet, invoices=False, page=1)
        assert (entries[0].id, entries[0].state) == (key, Stage.UNKNOWN)
    network.result = good
    await asyncio.gather(fresh.process(key), worker.process(key))
    assert await worker.process(key) == Stage.DELIVERED and network.calls == 1
    async with user(uid) as a:
        receipt = await tracking(a, key)
        assert (
            receipt.paid == 371700
            and receipt.receipt == good.receipt
            and receipt.balance_after == 228300
        )
        w2 = await statement(a)
        assert w2.matches and w2.balance == 228300 and not w2.purchase_hold
        assert w2.remaining == w.remaining and w2.credited_today == 600000
        assert (await statement(a, sandbox=False)).balance == 0
        stock = await inventory(a.db, sales.wallet)
        assert (stock.held, stock.nano, stock.cost) == (0, 429_500_000, 300650)
        assert (
            await a.db.execute(
                text(
                    "SELECT cost,fee,profit FROM shop.order_results WHERE order_id=:id"
                ),
                {"id": key},
            )
        ).one() == (350000, 350, 21350)
    small = [await issue(uid, False) for _ in range(2)]
    race = await asyncio.gather(
        *(confirm(uid, k) for k in small), return_exceptions=True
    )
    assert (
        race.count(Stage.RESERVED) == 1
        and sum(isinstance(r, ConflictError) for r in race) == 1
    )
    retry = small[race.index(Stage.RESERVED)]
    network.result = None
    assert await worker.process(retry) == Stage.UNKNOWN
    network.result = replace(network.proof(), outcome="bounced")
    assert await worker.process(retry) == Stage.FAILED
    assert network.calls == 2
    async with user(uid) as a:
        assert (await statement(a)) == w2
        stock = await inventory(a.db, sales.wallet)
        assert stock.cost == 300300 and stock.held == 0
        assert (
            await a.db.scalar(
                text("SELECT count(*) FROM shop.journal WHERE order_id=:id"),
                {"id": key},
            )
            == 1
        )
    for owner in (_A, _B):
        async with user(owner) as a:
            entries, more = await history(a, sales.wallet, invoices=False, page=1)
            expected = {high: Stage.FAILED} if owner == _A else {}
            if owner == uid:
                expected.update({key: Stage.DELIVERED, retry: Stage.FAILED})
            assert not more and {row.id: row.state for row in entries} == expected
            assert await history(a, uuid4(), invoices=False, page=1) == ([], False)
    totals = await summary(shop, _A, sales.wallet)
    assert totals.matches and not totals.pending and totals.held_toman == 0
    assert (totals.revenue, totals.cost, totals.fee, totals.profit) == (
        371700,
        350000,
        700,
        21000,
    )
    try:
        await summary(shop, _B, sales.wallet)
    except PermissionError:
        pass
    else:
        raise AssertionError("Report exposed")
    try:
        async with engine.begin() as db:
            await db.execute(
                text("UPDATE shop.journal SET amount=10 WHERE order_id=:id"),
                {"id": key},
            )
    except IntegrityError:
        pass
    else:
        raise AssertionError("Journal not immutable")
