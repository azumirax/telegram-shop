"""چهار خدمت، داده محلی، تکرار و قطع ارتباط روی PostgreSQL موقت."""

import asyncio
import secrets
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import replace
from unittest.mock import AsyncMock, patch
from uuid import UUID, uuid4

from pydantic import SecretStr
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from app import orders
from app.bot.fragment_customer import history, tracking
from app.customers import CustomerAction, locked_profile
from app.fragment_api import Change, commit, report
from app.fragment_dispatch import Dispatcher
from app.fragment_intents import Intents
from app.fragment_policy import (
    KINDS,
    PURCHASE_WALLET,
    Caps,
    Draft,
    Policy,
    current,
    save,
    used,
)
from app.fragment_sales import Offer, Sales, simulation
from app.fragment_source import Product
from app.orders import Stage
from app.private_data import PrivateData
from app.rules import Method, change_policy, load_policy
from app.shop import ConflictError, Shop
from app.ton_runtime import SALE_WALLET
from app.ton_sales import Stock, inventory
from app.wallet import manual_credit, statement


async def exercise(engine: AsyncEngine) -> None:
    owner = 7970010
    shop = Shop(engine, owner, None, "مالک", "همکار", trial_owner_id=owner)
    async with engine.begin() as db:
        prior = await load_policy(db)
        original = await inventory(db, SALE_WALLET)
        await db.execute(
            text("INSERT INTO shop.customers(user_id) VALUES (:u)"), {"u": owner}
        )
    rules = prior.rules.model_copy(
        update={"methods": (Method.MANUAL,), "minimum": 1, "maximum": 650000}
    )
    applied = await change_policy(
        shop, owner, prior.revision, rules, "آزمون خرید فرگمنت"
    )
    await manual_credit(shop, owner, owner, uuid4(), 600000, uuid4().hex, "آزمون")
    data = PrivateData(SecretStr(secrets.token_hex(32)))
    store = Intents(shop, data, owner)
    products = (
        Product("stars", "demo_self", 50),
        Product("premium", "demo_user", 3),
        Product("giveaway_stars", "demo_channel", 1500, 3),
        Product("giveaway_premium", "demo_channel", 6, 2),
    )
    payment = uuid4()
    assert sorted(
        await asyncio.gather(
            store.claim(payment, products[0]), store.claim(payment, products[0])
        )
    ) == [False, True]
    assert await store.prior(payment, products[0]) is None and not await store.claim(
        payment, products[0]
    )
    req = uuid4().hex
    await store.remember(payment, req)
    assert await store.prior(payment, products[0]) == req
    try:
        await store.remember(payment, uuid4().hex)
    except ConflictError:
        pass
    else:
        raise AssertionError
    sales = Sales(data)
    worker = Dispatcher(shop, sales)

    @asynccontextmanager
    async def user() -> AsyncIterator[CustomerAction]:
        async with engine.begin() as db:
            yield CustomerAction(
                db,
                await locked_profile(db, owner, trial_owner_id=owner),
                await load_policy(db),
            )

    async def change(action: str, **props: object) -> None:
        async with engine.connect() as db:
            revision = (await current(db)).revision
        body = Change.model_validate(
            {
                "action": action,
                "revision": str(revision),
                "confirmed": True,
                "reason": "آزمون",
                **props,
            }
        )
        decision = None
        if body.order_id is not None:
            async with user() as account:
                decision = (await sales.read(account, body.order_id)).decision_hash
        await commit(shop, owner, body, sales, decision=decision)

    async def quote(product: Product) -> UUID:
        async with user() as account:
            key = uuid4()
            sale = await sales.issue(account, key, product)
            assert sale.order.total == await sales.preview(account, product)
            assert await sales.issue(account, key, product) == sale
            return key

    async def confirm(key: UUID) -> Stage:
        async with user() as account:
            return await sales.confirm(account, key)

    async def balance() -> int:
        async with user() as account:
            wallet = await statement(account, sandbox=True)
            assert wallet.matches and wallet.available >= 0
            return wallet.available

    async def paused() -> bool:
        async with engine.connect() as db:
            return (await current(db)).paused

    assert await paused()
    source = {
        "method": "ton",
        "nano": "5000000000",
        "purchase_toman": "490000",
        "other_toman": "2000",
        "withdrawal_toman": "5000",
        "trade_toman": "3000",
        "conversion_toman": "0",
        "reference_toman": "0",
        "usdt_micro": "0",
        "source": uuid4().hex,
    }
    await change("supply", supply=source)
    await change(
        "supply",
        supply={
            **source,
            "source": uuid4().hex,
            "method": "usdt",
            "conversion_toman": "1000",
            "purchase_toman": "489000",
            "reference_toman": "240000",
            "usdt_micro": "2000000",
        },
    )
    limits = Policy.model_validate(
        {
            "order_nano": 10**9,
            "auto_nano": 10**9,
            "minute_nano": 10**10,
            "hour_nano": 10**10,
            "day_nano": 10**10,
            "failures": 2,
            "window_seconds": 300,
            "drift_bps": 500,
            "warn_bps": 9000,
            "products": {
                k: {
                    "enabled": True,
                    "min_units": 50 if k == "stars" else 1,
                    "max_units": 10000 if k != "premium" else 12,
                    "markup_bps": 0,
                    "markup_toman": 300,
                    "max_fee_toman": 200,
                    "min_profit_toman": 100,
                    "quote_seconds": 60,
                }
                for k in KINDS
            },
        }
    )

    async def set_caps(policy: Policy) -> None:
        await change(
            "configure",
            section="limits",
            change_id=uuid4(),
            value=policy.model_dump(include=set(Caps.model_fields)),
        )

    parts = Draft.from_policy(limits)
    snapshot = await report(shop, owner)
    assert snapshot["completed"] == [] and not snapshot["ready"]
    await set_caps(limits)
    snapshot = await report(shop, owner)
    assert (
        snapshot["completed"] == ["limits"]
        and not snapshot["ready"]
        and snapshot["paused"]
    )
    try:
        await change("resume")
    except ConflictError:
        pass
    else:
        raise AssertionError
    # دو ثبت با نسخه یکسان حتی با شناسه‌های متفاوت فقط یک برنده دارند.
    race = [
        Change.model_validate(
            {
                "revision": snapshot["revision"],
                "confirmed": True,
                "reason": "آزمون رقابت",
                "action": "configure",
                "change_id": uuid4(),
                "section": "drift",
                "value": {"drift_bps": 0},
            }
        )
        for _ in range(2)
    ]
    race_results = await asyncio.gather(
        *(commit(shop, owner, c) for c in race), return_exceptions=True
    )
    assert (
        race_results.count(None) == 1
        and sum(isinstance(v, ConflictError) for v in race_results) == 1
    )
    snapshot = await report(shop, owner)
    entries = snapshot["history"]
    assert isinstance(entries, list) and entries[0]["change_id"] == str(
        race[race_results.index(None)].change_id
    )
    assert snapshot["completed"] == ["limits", "drift"] and snapshot["paused"]
    await change("configure", section="drift", change_id=uuid4(), value=parts.drift)
    for k in KINDS:
        await change(
            "configure", section=k, change_id=uuid4(), value=limits.products[k]
        )
        partial = await report(shop, owner)
        assert not partial["ready"] and partial["paused"] and not partial["orders"]
        assert (
            partial["stock"] == snapshot["stock"]
            and partial["used"] == snapshot["used"]
        )
    try:
        await quote(products[0])
    except ConflictError:
        pass
    else:
        raise AssertionError
    await change("configure", section="circuit", change_id=uuid4(), value=parts.circuit)
    assert await paused()
    async with engine.begin() as db:
        assert (await current(db)).value == limits
    await change("resume")
    print("passed empty setup, all sections, stale revision, explicit zero, activation")
    for product in products:
        key = await quote(product)
        before = await balance()
        if not product.winners:
            # پیش از commit حتی با دیدن سند در همان تراکنش، ارسال مجاز نیست.
            async with user() as account:
                savepoint = await account.db.begin_nested()
                await sales.confirm(account, key)
                pending = await orders.get_order(account, key)
                try:
                    await orders.mark_dispatch(account.db, pending, b"no-dispatch", {})
                except ConflictError:
                    pass
                else:
                    raise AssertionError
                await savepoint.rollback()
            assert await balance() == before and not await worker.claim(key)
        assert set(await asyncio.gather(confirm(key), confirm(key))) == {Stage.RESERVED}
        async with user() as account:
            pending = await orders.get_order(account, key)
            paid = await orders.prepaid(account.db, pending)
            assert paid == (product.winners is None)
            account_state = await statement(account, sandbox=True)
            assert (
                account_state.matches
                and account_state.available == before - pending.total
            )
            assert account_state.purchase_hold == (0 if paid else pending.total)
        if product.kind == "stars":
            held_before = await balance()
            report_before = await report(shop, owner)
            await change(
                "configure",
                section="premium",
                change_id=uuid4(),
                value=limits.products["premium"].model_copy(
                    update={"markup_toman": 301}
                ),
            )
            after = await report(shop, owner)
            assert (
                after["stock"] == report_before["stock"]
                and after["used"] == report_before["used"]
            )
            assert held_before == await balance()
        with patch.object(Dispatcher, "simulate_delivery", side_effect=TimeoutError):
            assert await worker.process(key) == Stage.UNKNOWN
        held = await balance()
        assert await Dispatcher(shop, Sales(data)).process(key) == Stage.UNKNOWN
        assert await balance() == held
        await worker.simulate_delivery(key)
        assert set(await asyncio.gather(worker.status(key), worker.process(key))) == {
            Stage.DELIVERED
        }
        assert await balance() == held
        detail = (await report(shop, owner, key))["orders"]
        assert (
            isinstance(detail, list)
            and len(detail) == 1
            and len(detail[0]["receipt"]) == 64
        )
        async with engine.connect() as db:
            for table in ("journal", "order_results"):
                assert (
                    await db.scalar(
                        text(f"SELECT count(*) FROM shop.{table} WHERE order_id=:k"),
                        {"k": key},
                    )
                    == 1
                )
            assert (
                await db.scalar(
                    text(
                        "SELECT count(*) FROM shop.ton_simulated t JOIN shop.orders o USING(payment_id) WHERE o.id=:k"
                    ),
                    {"k": key},
                )
                == 1
            )
        key = await quote(product)
        before = await balance()
        await confirm(key)

        def stale(item: Product, stock: Stock) -> Offer:
            fresh = simulation(item, stock)
            return replace(fresh, replacement=fresh.replacement * 2)

        rejecting = Dispatcher(shop, Sales(data, stale))
        assert set(
            await asyncio.gather(rejecting.process(key), rejecting.process(key))
        ) == {Stage.FAILED}
        assert await balance() == before and not await paused()
        async with user() as account:
            failed = await orders.get_order(account, key)
            entries = await account.db.scalars(
                text("""
                    SELECT amount FROM shop.journal
                    WHERE order_id=:key OR refund_order_id=:key ORDER BY id
                """),
                {"key": key},
            )
            assert list(entries) == (
                [] if product.winners else [-failed.total, failed.total]
            )
        key = await quote(product)
        await confirm(key)
        await asyncio.gather(worker.process(key), worker.process(key))
        assert await worker.status(key) == Stage.DELIVERED
        print("passed", product.kind)
    summary = await report(shop, owner)
    assert isinstance(summary["orders"], list)
    for item in summary["orders"]:
        assert item["receipt"] is None
        if item["state"] == "delivered":
            assert int(item["profit"]) == int(item["total"]) - int(item["fee"]) - int(
                item["cost"]
            )
            assert int(item["fee_units"]) < int(item["fee_estimate"])
            assert item["breakdown"] and int(item["extras"]) > 0
    async with engine.begin() as db:
        assert await inventory(db, SALE_WALLET) == original
        assert (await inventory(db, PURCHASE_WALLET)).held == 0
    manual = limits.model_copy(update={"auto_nano": 0})
    await set_caps(manual)
    key = await quote(products[0])
    await confirm(key)
    assert await worker.process(key) == Stage.RESERVED
    await change("approve", order_id=key)
    assert await worker.process(key) == Stage.DELIVERED
    key = await quote(products[0])
    await confirm(key)
    await change("reject", order_id=key)
    assert await worker.process(key) == Stage.FAILED
    async with engine.begin() as db:
        await save(db, owner, await current(db), "manual", "توقف")
    await set_caps(limits)
    assert await paused()
    await change("resume")
    key = await quote(products[0])
    await confirm(key)
    assert await worker.claim(key)
    await worker.simulate_once(key)
    assert await worker.status(key) == Stage.UNKNOWN
    with patch.object(Dispatcher, "lookup", new=AsyncMock(return_value=b"forged")):
        assert await worker.status(key) == Stage.UNKNOWN
    assert await paused()
    await change(
        "configure", section="drift", change_id=uuid4(), value={"drift_bps": 0}
    )
    assert (await report(shop, owner))["cause"] == "security"
    await worker.simulate_delivery(key)
    assert await worker.status(key) == Stage.DELIVERED
    assert await paused()
    async with user() as account:
        assert (await history(account, 1))[0]
        assert (await tracking(account, key))["receipt"]
    await change("resume")
    async with engine.connect() as db:
        baseline = await used(db)
    unit = products[0]
    async with engine.begin() as db:
        offer = simulation(unit, await inventory(db, PURCHASE_WALLET))
    amount = offer.nano + offer.reserve
    for period in ("minute_nano", "hour_nano", "day_nano"):
        caps = {
            k: baseline[k] + amount for k in ("minute_nano", "hour_nano", "day_nano")
        }
        cap = caps[period]
        limited = limits.model_copy(
            update={
                "auto_nano": amount,
                "order_nano": amount,
                "minute_nano": cap,
                "hour_nano": cap,
                "day_nano": cap,
            }
        )
        await set_caps(limited)
        first, second = await quote(unit), await quote(unit)
        results = await asyncio.gather(
            confirm(first), confirm(second), return_exceptions=True
        )
        assert (
            results.count(Stage.RESERVED) == 1
            and sum(isinstance(v, ConflictError) for v in results) == 1
        )
        key = (first, second)[results.index(Stage.RESERVED)]
        await set_caps(limits)
        assert await worker.process(key) == Stage.FAILED

    def offline(item: Product, stock: Stock) -> Offer:
        raise TimeoutError

    for i in range(2):
        key = await quote(unit)
        await confirm(key)
        assert await Dispatcher(shop, Sales(data, offline)).process(key) == Stage.FAILED
        assert await paused() == bool(i)
        if not i:
            await change(
                "configure",
                section="premium",
                change_id=uuid4(),
                value=limits.products["premium"].model_copy(
                    update={"markup_toman": 302}
                ),
            )
    assert (await report(shop, owner))["cause"] == "failures"
    try:
        await report(shop, owner + 1)
    except PermissionError:
        pass
    else:
        raise AssertionError
    print("passed limits, history, denial, circuit")
    await change_policy(shop, owner, applied.revision, prior.rules, "پایان آزمون")
