"""اتصال موتور محلی، اعلان و تطبیق روی PostgreSQL موقت CI، بدون شبکه."""

import asyncio  # noqa: F401 - used by run_probe
import secrets
from datetime import UTC, datetime
from uuid import uuid4

from pydantic import SecretStr
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from app.config import Settings
from app.customers import CustomerAction, locked_profile
from app.orders import Stage
from app.rules import load_policy
from app.shop import ConflictError, Shop
from app.ton_deposits import Incoming, Outcome, apply_incoming
from app.ton_dispatch import Dispatcher
from app.ton_notices import _claim
from app.ton_operations import Review, review, supplies
from app.ton_reports import summary
from app.ton_runtime import SALE_WALLET
from app.ton_settings import change_settings, settings_for, trial_defaults
from app.ton_simulation import Simulator, build
from app.ton_trial import issue, setup
from app.ton_wallet_api import Registry
from app.ton_worker import audit

_ADDRESS = "0QAAAQIDBAUGBwgJCgsMDQ4PEBESExQVFhcYGRobHB0eH_vs"


async def exercise(engine: AsyncEngine) -> None:
    actor = 919411
    shop = Shop(engine, actor, None, "مالک", "مدیر", trial_owner_id=actor)
    config = Settings(
        environment="staging",
        db_password=SecretStr("a" * 30),
        redis_password=SecretStr("b" * 30),
        owner_id=actor,
        trial_owner_id=actor,
        data_key=SecretStr(secrets.token_hex(32)),
        ton_trial_receiver=_ADDRESS,
    )
    runtime = build(config, shop)
    assert runtime is not None
    async with engine.begin() as db:
        await db.execute(
            text("INSERT INTO shop.customers(user_id) VALUES (:actor)"),
            {"actor": actor},
        )
    old = await settings_for(shop, actor)
    await change_settings(
        shop,
        actor,
        old.revision,
        trial_defaults().model_copy(
            update={"sale_enabled": True, "deposit_enabled": True}
        ),
        "آزمون پردازشگر",
        confirmed=True,
    )
    await setup(shop)
    await setup(shop)
    items = (await supplies(shop, actor))["items"]
    assert isinstance(items, list) and len(items) == 1
    memo = secrets.token_hex(16).upper()
    plan = {
        "network": -3,
        "slot": 2,
        "amount": 100000000,
        "memo": memo,
        "payment_id": uuid4().hex,
        "version": "testnet-v5r1-1",
    }
    info = await issue(shop, runtime, plan)
    assert info["amount_toman"] == 70800
    event = Incoming(
        tx=secrets.token_bytes(32),
        position=1,
        previous_position=0,
        previous_tx=bytes(32),
        destination=_ADDRESS,
        body=bytes(4) + memo.encode(),
        received_at=datetime.now(UTC),
        nano=100000000,
        testnet=True,
        final=True,
        internal=True,
        native=True,
        success=True,
        bounced=False,
    )
    for _ in range(2):
        assert (
            await apply_incoming(shop, runtime.receiver, event, advance=True)
            == Outcome.CREDITED
        )
    second = event.model_copy(
        update={
            "tx": secrets.token_bytes(32),
            "position": 2,
            "previous_position": 1,
            "previous_tx": event.tx,
            "body": b"",
        }
    )
    assert (
        await apply_incoming(shop, runtime.receiver, second, advance=True)
        == Outcome.MEMO
    )
    tx = second.tx.hex()
    decision = Review(
        revision="0",
        tx=tx,
        evidence="REF-11",
        decision="pending",
        reason="بررسی",
        confirmed=True,
    )
    assert (await review(shop, actor, tx, decision))["revision"] == "1"
    try:
        await review(shop, actor, tx, decision)
    except ConflictError:
        pass
    else:
        raise AssertionError("review replay")
    extra = event.model_copy(
        update={
            "tx": secrets.token_bytes(32),
            "position": 3,
            "previous_position": 2,
            "previous_tx": second.tx,
            "body": bytes(4) + b"F" * 32,
        }
    )
    await issue(shop, runtime, {**plan, "memo": "F" * 32, "payment_id": uuid4().hex})
    extra = extra.model_copy(update={"received_at": datetime.now(UTC)})
    assert (
        await apply_incoming(shop, runtime.receiver, extra, advance=True)
        == Outcome.CREDITED
    )
    key = uuid4()
    async with engine.begin() as db:
        profile = await locked_profile(db, actor, trial_owner_id=actor)
        action = CustomerAction(db, profile, await load_policy(db))
        sale = await runtime.sales.issue(
            action,
            key,
            address=_ADDRESS,
            memo="",
            nano=100000000,
            fee_nano=runtime.fee_nano,
        )
        assert sale.order.total == 74340
        assert await runtime.sales.confirm(action, key) == Stage.RESERVED
    wallets = Registry(shop, actor, config.panel_origin, _ADDRESS)
    held = await wallets.status()
    assert held["blocked"] and held["reserved"] != "0" and held["unknown"] == "0"
    sim = Simulator(engine, actor)
    runner = Dispatcher(engine, runtime.sales, sim, 3)
    prepared = await sim.prepare(sale)
    assert await runner._claim(key, prepared)
    uncertain = await wallets.status()
    assert uncertain["blocked"] and uncertain["unknown"] == "1"
    await sim.broadcast_once(prepared)
    await sim.broadcast_once(prepared)
    assert (
        await Dispatcher(
            engine, runtime.sales, Simulator(engine, actor), 3
        ).recover_one()
        == Stage.DELIVERED
    )
    assert await runner.recover_one() is None
    assert await audit(shop, runtime)
    report = await summary(shop, actor, SALE_WALLET)
    assert report.revenue == report.debited == 74340 and report.stock.held == 0
    assert report.cost == 70080 and report.fee == 351 and report.profit == 3909
    notices = [await _claim(shop) for _ in range(4)]
    assert sorted(n.kind for n in notices if n) == [
        "credited",
        "credited",
        "delivered",
        "memo",
    ]
    assert await _claim(shop) is None
    async with engine.connect() as db:
        assert await db.scalar(text("SELECT count(*) FROM shop.ton_simulated")) == 1
        assert (
            await db.scalar(
                text(
                    "SELECT sum(amount) FROM shop.journal WHERE user_id=:actor AND sandbox"
                ),
                {"actor": actor},
            )
            == 67260
        )
        assert not await db.scalar(
            text(
                "SELECT count(*) FROM shop.journal WHERE user_id=:actor AND NOT sandbox"
            ),
            {"actor": actor},
        )
