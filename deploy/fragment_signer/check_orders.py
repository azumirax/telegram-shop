"""آزمون مستقل روی PostgreSQL موقت و خالی. هیچ ربات یا کلید ورودی ندارد."""

import asyncio
import multiprocessing
import os
import secrets
import sys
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
from app.fragment_policy import PURCHASE_WALLET, audit, current, save, used
from app.fragment_sales import Sale, Sales
from app.fragment_source import Product
from app.orders import Stage, get_order, prepaid
from app.private_data import PrivateData
from app.rules import Method, change_policy, load_policy
from app.shop import ConflictError, Shop
from app.ton_sales import inventory, record_stock
from app.wallet import Statement, manual_credit, statement

from . import (
    Approval,
    Checkpoint,
    Claim,
    Limits,
    OfflineDevice,
    Order,
    Stop,
    order_store,
    sign_once,
)
from .__main__ import demo_invoice
from .order_store import OrderStore
from .reconcile import ChainResult, ProductResult, reconcile

OWNER = 7970020
CASES = {
    "stars": (Product("stars", "demo_self", 50), OWNER, 25_000_000),
    "premium": (Product("premium", "demo_user", 3), 123, 75_000_000),
    "giveaway_stars": (
        Product("giveaway_stars", "demo_channel", 1500, 3),
        -1000000000123,
        750_000_000,
    ),
    "giveaway_premium": (
        Product("giveaway_premium", "demo_channel", 6, 2),
        -1000000000123,
        300_000_000,
    ),
}


async def _prepare(
    engine: AsyncEngine, item: Product, secret: SecretStr
) -> tuple[Dispatcher, Sale]:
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
            "reference_toman": "0",
            "usdt_micro": "0",
        },
    )
    await _configure(shop, item)
    sales = Sales(PrivateData(secret))
    async with engine.begin() as db:
        await save(db, OWNER, await current(db), "resume", "آزمون")
        account = CustomerAction(
            db,
            await locked_profile(db, OWNER, trial_owner_id=OWNER),
            await load_policy(db),
        )
        key = uuid4()
        sale = await sales.issue(account, key, item)
        assert await sales.confirm(account, key) == Stage.RESERVED
    return Dispatcher(shop, sales), sale


async def _configure(shop: Shop, item: Product) -> None:
    parts = {
        "limits": {
            "order_nano": 10**9,
            "auto_nano": 0,
            "minute_nano": 10**9,
            "hour_nano": 10**9,
            "day_nano": 10**9,
        },
        "drift": {"drift_bps": 100},
        "circuit": {"failures": 2, "window_seconds": 300, "warn_bps": 9000},
        item.kind: {
            "enabled": True,
            "min_units": 50 if item.kind == "stars" else 1,
            "max_units": 12 if item.kind == "premium" else 5000,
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
    item, recipient, principal = CASES[sale.product.kind]
    order = Order(
        payment=payment,
        order=UUID(str(sale.order.id)),
        reference=payment.hex,
        kind=item.kind,
        target_id=recipient,
        recipient=item.target,
        units=item.amount,
        winners=item.winners,
        principal=principal,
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
        channel_admin=item.winners is not None,
    )
    limits = Limits(
        revision=order.revision,
        seqno=7,
        order_cap=10**9,
        auto_cap=0,
        minute_left=10**9,
        hour_left=10**9,
        day_left=10**9,
        available=10**9,
        quoted_cost=principal // 10000,
        current_cost=principal // 10000,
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


async def _reject_send(
    store: OrderStore, device: OfflineDevice, payment: UUID, reason: str
) -> None:
    with patch.object(order_store, "_offline_submit") as receiver:
        try:
            await store.send_once(payment, device)
        except Stop as exc:
            assert str(exc) == reason
        else:
            raise AssertionError
        receiver.assert_not_called()


async def _send(
    store: OrderStore, device: OfflineDevice, event: Claim, *, lose_reply: bool
) -> None:
    accept = order_store._offline_submit

    def receive(digest: bytes) -> bool:
        accepted = accept(digest)
        if lose_reply:
            raise TimeoutError("پاسخ ساختگی گم شد")
        return accepted

    with patch.object(order_store, "_offline_submit", side_effect=receive) as receiver:
        results = await asyncio.gather(
            store.send_once(event.payment, device),
            store.send_once(event.payment, device),
            return_exceptions=True,
        )
        receiver.assert_called_once_with(event.digest)
    assert results.count(None) == int(not lose_reply)
    assert all(
        result is None or (isinstance(result, Stop) and str(result) == "reconcile_only")
        for result in results
    )
    await _reject_send(store, device, event.payment, "reconcile_only")
    async with store.worker.shop.engine.begin() as db:
        rows = (
            await db.execute(
                text("""
            SELECT reason,detail FROM shop.fragment_audit WHERE order_id=:key
            AND reason IN ('offline_submit','offline_submitted') ORDER BY id
            """),
                {"key": event.order},
            )
        ).all()
        assert [row.reason for row in rows] == (
            ["offline_submit"]
            if lose_reply
            else ["offline_submit", "offline_submitted"]
        )
        assert event.digest is not None
        assert rows[0].detail["digest"] == event.digest.hex()
        assert rows[0].detail["attempt"] == str(event.attempt)
        assert rows[-1].detail == rows[0].detail
    assert await store.event(event.payment) == event


def _interrupt(secret: SecretStr, sale: Sale) -> None:
    """فقط در فرزند آزمون، بین امضای حافظه و ثبت نتیجه روی پایگاه موقت."""

    class Interrupted(OrderStore):
        async def record(self, claim: Claim, digest: bytes) -> None:
            os._exit(72)

    shop = Shop(Settings().engine(), OWNER, None, "مالک", "همکار", trial_owner_id=OWNER)
    worker = Dispatcher(shop, Sales(PrivateData(secret)))
    device = OfflineDevice()
    data = _witness(sale, device)
    store = Interrupted(worker, {data.order.payment: data}.__getitem__)
    asyncio.run(sign_once(data.order.payment, store, device))


async def _funded(account: CustomerAction, sale: Sale) -> Statement:
    credit = await statement(account, sandbox=True)
    assert credit.matches
    if sale.product.winners is None:
        assert await prepaid(account.db, await get_order(account, sale.order.id))
        assert credit.purchase_hold == 0 and credit.balance == 600000 - sale.order.total
    else:
        assert credit.purchase_hold == sale.order.total and credit.balance == 600000
    return credit


async def _recovery(worker: Dispatcher, sale: Sale, secret: SecretStr) -> None:
    child = multiprocessing.get_context("spawn").Process(
        target=_interrupt, args=(secret, sale)
    )
    child.start()
    await asyncio.to_thread(child.join, 30)
    if child.is_alive():
        child.terminate()
        await asyncio.to_thread(child.join)
    assert child.exitcode == 72
    payment = UUID(str(sale.order.payment_id))
    recovered = OrderStore(worker, {}.__getitem__)
    event = await recovered.event(payment)
    assert event and event.digest is None
    await _reject(recovered, OfflineDevice(), payment, "reconcile_only")
    assert await worker.process(sale.order.id) == Stage.UNKNOWN
    async with worker.shop.engine.begin() as db:
        account = await worker.account(db, sale.order.id)
        await _funded(account, sale)
        assert (
            await inventory(db, PURCHASE_WALLET)
        ).held == sale.trial_invoice.required_nanoton
        assert not await db.scalar(text("SELECT count(*) FROM shop.order_results"))
        assert (
            await db.scalar(
                text("SELECT count(*) FROM shop.order_events WHERE state='unknown'")
            )
            == 1
        )
        assert (
            await db.scalar(
                text("SELECT count(*) FROM shop.fragment_audit WHERE reason='unknown'")
            )
            == 1
        )
    print("قطع اجباری بعد از امضا، بازیابی قصد، یک هشدار و حفظ وضعیت مالی تایید شد.")


async def exercise(engine: AsyncEngine, case: str = "stars") -> None:
    secret = SecretStr(secrets.token_hex(32))
    item = CASES[
        "stars" if case in ("crash", "send_lost", "unbound", "legacy_chain") else case
    ][0]
    worker, sale = await _prepare(engine, item, secret)
    device = OfflineDevice()
    data = _witness(sale, device)
    payment, key = data.order.payment, data.order.order
    witnesses = {payment: data}
    store = OrderStore(worker, witnesses.__getitem__)
    # حتی با شاهد محلی، تایید سفارش بالای سقف خودکار باید در موتور ثبت شده باشد.
    await _reject(store, device, payment, "paused")
    assert await store.event(payment) is None
    approve = Change.model_validate(
        {
            "action": "approve",
            "revision": str(sale.revision),
            "order_id": key,
            "confirmed": True,
            "reason": "آزمون",
        }
    )
    if case == "unbound":
        for invalid in (None, bytes(32).hex()):
            try:
                await commit(
                    worker.shop, OWNER, approve, worker.sales, decision=invalid
                )
            except ConflictError:
                pass
            else:
                raise AssertionError
        async with engine.begin() as db:
            assert not await db.scalar(
                text("SELECT count(*) FROM shop.fragment_audit WHERE reason='approved'")
            )
            # شبیه‌سازی تایید قدیمی که اثر تصمیم به آن متصل نیست.
            await audit(db, OWNER, key, "approved", {"reason": "آزمون"})
        await _reject(store, device, payment, "paused")
        assert not await worker.claim(key)
        assert await store.event(payment) is None
        async with engine.begin() as db:
            account = await worker.account(db, key)
            await _funded(account, sale)
            assert (await inventory(db, PURCHASE_WALLET)).held == data.approval.reserved
            assert not await db.scalar(text("SELECT count(*) FROM shop.order_results"))
        print("تایید نامنطبق و قدیمی پیش از امضا رد شدند و وضعیت مالی حفظ شد.")
        return
    await commit(worker.shop, OWNER, approve, worker.sales, decision=sale.decision_hash)
    if case == "crash":
        await _recovery(worker, sale, secret)
        return
    await _reject_send(store, device, payment, "reconcile_only")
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
    chain = ChainResult(
        payment,
        secrets.token_bytes(32),
        event.digest,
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
        payment,
        payment.hex,
        item,
        data.order.target_id,
        secrets.token_bytes(32),
        item.winners is not None,
        True,
    )
    # حتی دو نتیجه ظاهرا معتبر پیش از ثبت قصد ارسال مجوز تسویه نیستند.
    assert await reconcile(store, payment, chain) == Stage.UNKNOWN
    assert await reconcile(store, payment, product) == Stage.UNKNOWN
    async with engine.begin() as db:
        assert not await db.scalar(
            text("""
            SELECT count(*) FROM shop.fragment_audit
            WHERE reason IN ('offline_chain','offline_product')
        """)
        )
    try:
        await store.record(replace(event, digest=None), event.digest)
    except Stop:
        pass
    else:
        raise AssertionError
    witnesses[payment] = replace(data, limits=replace(data.limits, paused=True))
    await _reject_send(store, device, payment, "paused")
    witnesses[payment] = data
    await _send(store, device, event, lose_reply=case == "send_lost")
    await worker.simulate_once(key)
    await worker.simulate_delivery(key)
    # بازگشایی ارتباط، بدون شاهد قبلی و با دستگاه تازه فقط برای پیگیری.
    await engine.dispose()
    async with engine.begin() as db:
        await save(db, OWNER, await current(db), "manual", "توقف آزمون")
    recovered = OrderStore(worker, {}.__getitem__)
    assert await recovered.event(payment) == event
    await _reject(recovered, OfflineDevice(), payment, "reconcile_only")
    await _reject_send(recovered, OfflineDevice(), payment, "reconcile_only")
    if case == "legacy_chain":
        async with engine.begin() as db:
            await audit(
                db,
                OWNER,
                key,
                "offline_chain",
                {
                    "attempt": str(event.attempt),
                    "proof": chain.transaction.hex(),
                    "fee": chain.fee,
                },
            )
        assert await reconcile(recovered, payment, product) == Stage.UNKNOWN
        assert await reconcile(recovered, payment, chain) == Stage.UNKNOWN
        await _reject_send(recovered, OfflineDevice(), payment, "reconcile_only")
        async with engine.begin() as db:
            account = await worker.account(db, key)
            await _funded(account, sale)
            assert (await inventory(db, PURCHASE_WALLET)).held == data.approval.reserved
            assert not await db.scalar(text("SELECT count(*) FROM shop.order_results"))
        print("مدرک قدیمی بدون اثر امضا برای تسویه کافی نبود و وضعیت مالی حفظ شد.")
        return
    await worker.simulate_once(key)
    await worker.simulate_delivery(key)
    assert await worker.process(key) == Stage.UNKNOWN
    for bad_chain in (
        replace(chain, signed_digest=bytes(32)),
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
        replace(
            product,
            product=replace(item, winners=1)
            if item.winners
            else replace(item, amount=100 if item.kind == "stars" else 6),
        ),
        replace(product, receipt=chain.transaction),
        replace(product, prepaid=not product.prepaid),
    ):
        assert await reconcile(recovered, payment, bad_product) == Stage.UNKNOWN
    async with engine.begin() as db:
        account = await worker.account(db, key)
        credit = await _funded(account, sale)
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
        assert counts.one() == (1, 1, 0, 0, int(item.winners is None))
    assert await asyncio.gather(
        reconcile(recovered, payment, product), reconcile(recovered, payment, product)
    ) == [Stage.DELIVERED, Stage.DELIVERED]
    assert await worker.process(key) == Stage.DELIVERED
    async with engine.begin() as db:
        account = await worker.account(db, key)
        settled = await statement(account, sandbox=True)
        assert settled.matches and not settled.purchase_hold
        assert settled.balance == credit.available == 600000 - sale.order.total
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
    print("ارسال آفلاین یک‌باره، حفظ رزرو، بازیابی و تطبیق دو شاهد ساختگی تایید شد.")


async def main() -> None:
    settings = Settings()
    if settings.environment != "test":
        raise PermissionError
    engine = settings.engine()
    try:
        await exercise(engine, sys.argv[1] if len(sys.argv) > 1 else "stars")
    finally:
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
