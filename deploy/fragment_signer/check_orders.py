"""آزمون مستقل روی PostgreSQL موقت و خالی. هیچ ربات یا کلید ورودی ندارد."""

import asyncio
import os
import secrets
from dataclasses import replace
from hashlib import sha256
from unittest.mock import patch
from uuid import UUID, uuid4

from pydantic import SecretStr
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine
from tonutils.contracts.wallet import WalletV5R1

from app.config import Settings
from app.customers import CustomerAction, locked_profile
from app.fragment_api import Change, commit
from app.fragment_dispatch import Dispatcher
from app.fragment_policy import PURCHASE_WALLET, current, save, used
from app.fragment_sales import Sale, Sales
from app.fragment_source import Product
from app.orders import Stage
from app.private_data import PrivateData
from app.rules import Method, change_policy, load_policy
from app.shop import Shop
from app.ton_sales import inventory, record_stock
from app.wallet import manual_credit, statement

from . import Approval, Checkpoint, Limits, OfflineDevice, Order, Stop, sign_once
from .__main__ import demo_invoice
from .order_store import OrderStore
from .reconcile import ChainResult, ProductResult, reconcile

OWNER = 7970020


async def _prepare(engine: AsyncEngine) -> tuple[Dispatcher, Sale]:
    if os.getenv("SHOP_ENVIRONMENT") != "test" or not __debug__:
        raise PermissionError
    shop = Shop(engine, OWNER, None, "مالک", "همکار", trial_owner_id=OWNER)
    async with engine.begin() as db:
        if await db.scalar(
            text("""
            SELECT EXISTS(SELECT FROM shop.customers) OR EXISTS(SELECT FROM shop.fragment_policy)
                OR EXISTS(SELECT FROM shop.ton_stock)
        """)
        ):
            raise PermissionError
        prior = await load_policy(db)
        await db.execute(
            text("INSERT INTO shop.customers(user_id) VALUES (:u)"), {"u": OWNER}
        )
    rules = prior.rules.model_copy(
        update={"methods": (Method.MANUAL,), "minimum": 1, "maximum": 650000}
    )
    await change_policy(shop, OWNER, prior.revision, rules, "آزمون امضاکننده")
    await manual_credit(shop, OWNER, OWNER, uuid4(), 600000, uuid4().hex, "آزمون")
    await record_stock(
        shop,
        OWNER,
        PURCHASE_WALLET,
        source=secrets.token_bytes(32),
        nano=10**9,
        cost=100000,
        reason="آزمون",
        confirmed=True,
        terms={
            "method": "ton",
            "purchase_toman": "100000",
            "trade_toman": "0",
            "withdrawal_toman": "0",
            "conversion_toman": "0",
        },
    )
    await _configure(shop)
    sales = Sales(PrivateData(SecretStr(secrets.token_hex(32))))
    async with engine.begin() as db:
        await save(db, OWNER, await current(db), "resume", "آزمون")
        account = CustomerAction(
            db,
            await locked_profile(db, OWNER, trial_owner_id=OWNER),
            await load_policy(db),
        )
        key = uuid4()
        sale = await sales.issue(account, key, Product("stars", "demo_self", 50))
        assert await sales.confirm(account, key) == Stage.RESERVED
    return Dispatcher(shop, sales), sale


async def _configure(shop: Shop) -> None:
    parts = {
        "limits": {
            "order_nano": 10**8,
            "auto_nano": 0,
            "minute_nano": 10**8,
            "hour_nano": 10**8,
            "day_nano": 10**8,
        },
        "drift": {"drift_bps": 100},
        "circuit": {"failures": 2, "window_seconds": 300, "warn_bps": 9000},
        "stars": {
            "enabled": True,
            "min_units": 50,
            "max_units": 5000,
            "markup_bps": 0,
            "markup_toman": 300,
            "max_fee_toman": 200,
            "min_profit_toman": 100,
            "quote_seconds": 300,
        },
    }
    for revision, (section, value) in enumerate(parts.items()):
        await commit(
            shop,
            OWNER,
            Change.model_validate(
                {
                    "action": "configure",
                    "section": section,
                    "change_id": uuid4(),
                    "value": value,
                    "revision": str(revision),
                    "confirmed": True,
                    "reason": "آزمون",
                }
            ),
        )


def _witness(sale: Sale, device: OfflineDevice) -> Checkpoint:
    payment = UUID(str(sale.order.payment_id))
    order = Order(
        payment=payment,
        order=UUID(str(sale.order.id)),
        reference=payment.hex,
        kind="stars",
        target_id=OWNER,
        recipient="demo_self",
        units=50,
        winners=None,
        principal=25_000_000,
        seqno=7,
        expires=int(sale.order.expires_at.timestamp()),
        revision=sale.revision,
    )
    amounts = (order.principal,)
    raw = demo_invoice(order, device.sender, amounts)
    proof = Approval(
        expected=order,
        sender=device.sender,
        network=-3,
        invoice_hash=sha256(raw).digest(),
        amounts=amounts,
        fee_estimate=sale.offer.fee,
        fee_reserve=sale.offer.reserve,
        reserved=order.principal + sale.offer.reserve,
        simulation_ok=True,
        channel_admin=False,
    )
    limits = Limits(
        revision=order.revision,
        seqno=7,
        order_cap=10**8,
        auto_cap=0,
        minute_left=10**8,
        hour_left=10**8,
        day_left=10**8,
        available=10**9,
        quoted_cost=2500,
        current_cost=2500,
        max_change_bps=100,
        paused=False,
        approved_payment=payment,
        approved_invoice_hash=proof.invoice_hash,
    )
    return Checkpoint(order, proof, raw, limits)


async def _reject(
    store: OrderStore, device: OfflineDevice, payment: UUID, reason: str
) -> None:
    with patch.object(WalletV5R1, "_build_signed_msg_cell") as signer:
        try:
            await sign_once(payment, store, device)
        except Stop as exc:
            assert str(exc) == reason
        else:
            raise AssertionError
        signer.assert_not_called()


async def exercise(engine: AsyncEngine) -> None:
    worker, sale = await _prepare(engine)
    device = OfflineDevice()
    data = _witness(sale, device)
    payment, key = data.order.payment, data.order.order
    witnesses = {payment: data}
    store = OrderStore(worker, witnesses.__getitem__)
    # حتی با شاهد محلی، تایید سفارش بالای سقف خودکار باید در موتور ثبت شده باشد.
    await _reject(store, device, payment, "paused")
    assert await store.event(payment) is None
    await commit(
        worker.shop,
        OWNER,
        Change.model_validate(
            {
                "action": "approve",
                "revision": str(sale.revision),
                "order_id": key,
                "confirmed": True,
                "reason": "آزمون",
            }
        ),
        worker.sales,
    )
    for denied, reason in (
        (replace(data.limits, seqno=8), "seqno"),
        (replace(data.limits, minute_left=data.approval.reserved - 1), "limit"),
        (replace(data.limits, approved_invoice_hash=bytes(32)), "limit"),
    ):
        witnesses[payment] = replace(data, limits=denied)
        await _reject(store, device, payment, reason)
        assert await store.event(payment) is None
    witnesses[payment] = data
    results = await asyncio.gather(
        sign_once(payment, store, device),
        sign_once(payment, store, device),
        return_exceptions=True,
    )
    assert sum(isinstance(item, Stop) for item in results) == 1
    event = await store.event(payment)
    assert event and event.digest is not None and event.digest in results
    try:
        await store.record(replace(event, digest=None), event.digest)
    except Stop:
        pass
    else:
        raise AssertionError
    # بازگشایی ارتباط، بدون شاهد قبلی و با دستگاه تازه فقط برای پیگیری.
    await engine.dispose()
    async with engine.begin() as db:
        await save(db, OWNER, await current(db), "manual", "توقف آزمون")
    recovered = OrderStore(worker, {}.__getitem__)
    assert await recovered.event(payment) == event
    await _reject(recovered, OfflineDevice(), payment, "reconcile_only")
    await worker.simulate_once(key)
    await worker.simulate_delivery(key)
    assert await worker.process(key) == Stage.UNKNOWN
    chain = ChainResult(
        payment,
        secrets.token_bytes(32),
        event.wallet,
        event.seqno,
        event.invoice_hash,
        data.approval.amounts,
        sale.offer.fee,
        -3,
        True,
        False,
    )
    product = ProductResult(
        payment, payment.hex, sale.product, OWNER, secrets.token_bytes(32), False, True
    )
    for bad_chain in (
        replace(chain, bounced=True),
        replace(chain, finalized=False),
        replace(chain, seqno=8),
        replace(chain, fee=sale.offer.reserve + 1),
        replace(chain, invoice_hash=bytes(32)),
        replace(chain, transaction=event.digest),
        replace(chain, network=-239),
    ):
        assert await reconcile(recovered, payment, bad_chain) == Stage.UNKNOWN
    assert await reconcile(recovered, payment, chain) == Stage.UNKNOWN
    await engine.dispose()
    assert await reconcile(recovered, payment, chain) == Stage.UNKNOWN
    for bad_product in (
        replace(product, delivered=False),
        replace(product, recipient_id=OWNER + 1),
        replace(product, product=replace(sale.product, amount=100)),
        replace(product, receipt=chain.transaction),
        replace(product, prepaid=True),
    ):
        assert await reconcile(recovered, payment, bad_product) == Stage.UNKNOWN
    async with engine.begin() as db:
        account = await worker.account(db, key)
        credit = await statement(account, sandbox=True)
        assert credit.matches and credit.purchase_hold == sale.order.total
        assert (await inventory(db, PURCHASE_WALLET)).held == data.approval.reserved
        assert set((await used(db)).values()) == {data.approval.reserved}
        counts = await db.execute(
            text("""
            SELECT (SELECT count(*) FROM shop.order_events WHERE state='unknown'),
                   (SELECT count(*) FROM shop.fragment_audit WHERE reason='offline_signed'),
                   (SELECT count(*) FROM shop.ton_simulated),
                   (SELECT count(*) FROM shop.order_results),
                   (SELECT count(*) FROM shop.journal WHERE order_id IS NOT NULL)
        """)
        )
        assert counts.one() == (1, 1, 0, 0, 0)
    assert await asyncio.gather(
        reconcile(recovered, payment, product), reconcile(recovered, payment, product)
    ) == [Stage.DELIVERED, Stage.DELIVERED]
    assert await worker.process(key) == Stage.DELIVERED
    async with engine.begin() as db:
        account = await worker.account(db, key)
        settled = await statement(account, sandbox=True)
        assert settled.matches and not settled.purchase_hold
        assert settled.balance == credit.balance - sale.order.total
        assert not (await inventory(db, PURCHASE_WALLET)).held
        assert (await current(db)).paused
        counts = await db.execute(
            text("""
            SELECT (SELECT count(*) FROM shop.fragment_audit WHERE reason='offline_chain'),
                   (SELECT count(*) FROM shop.fragment_audit WHERE reason='offline_product'),
                   (SELECT count(*) FROM shop.order_results WHERE receipt=:receipt AND fee_units=:fee),
                   (SELECT count(*) FROM shop.journal WHERE order_id=:key)
        """),
            {"key": key, "receipt": product.receipt, "fee": chain.fee},
        )
        assert counts.one() == (1, 1, 1, 1)
    print("رقابت، ثبت یکتا، حفظ رزرو، بازیابی و تطبیق دو شاهد ساختگی تایید شد.")


async def main() -> None:
    settings = Settings()
    if settings.environment != "test":
        raise PermissionError
    engine = settings.engine()
    try:
        await exercise(engine)
    finally:
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
