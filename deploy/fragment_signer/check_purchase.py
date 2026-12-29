"""کنترل‌های خرید محدود، فقط داخل شبکه بسته و با حساب و داده موقت."""

import asyncio
import json
import os
import secrets
import unittest
from dataclasses import replace
from datetime import UTC, datetime
from hashlib import sha256
from unittest.mock import AsyncMock, Mock, patch
from uuid import uuid4

from nacl.signing import SigningKey
from pydantic import SecretStr
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine
from ton_core import Cell, ExternalMessage, PublicKey, WalletV5Data, WalletV5Params
from tonutils.contracts.wallet import WalletV5R1

from app.config import Settings
from app.fragment_dispatch import Dispatcher
from app.fragment_intents import Intents
from app.fragment_policy import PURCHASE_WALLET
from app.fragment_sales import Sales
from app.fragment_source import account_id
from app.fragment_source.client import UnsignedClient
from app.fragment_source.connection import Unavailable
from app.fragment_source.inspection import InvoiceExpectation
from app.fragment_source.session import Identity
from app.orders import Order, Stage
from app.private_data import PrivateData
from app.shop import Shop
from app.ton_sales import inventory
from deploy.fragment_review import _encode, _wallet, destinations, payment_fee
from deploy.fragment_review import check as examples

from . import Stop, chain, check_key_vault, owner_recovery, owner_sign
from .check_orders import OWNER
from .owner_recovery import (
    confirm_receipt,
    evidence,
    follow_fragment,
    notify_unknown,
    receipt_binding,
    reconcile,
)
from .owner_store import OwnerStore, Purchase
from .purchase import WALLET, Plan, Scope, capture, digest, strict_message

_SIGNED = b"s" * 32


def sample(
    vault: check_key_vault.KeyVaultTest | None = None,
    req_id: str = "sample-id",
) -> tuple[Plan, dict[str, object]]:
    case = examples.EstimateTest()
    case.setUp()
    if vault:
        case.address = vault.address.decode("ascii")
        public = PublicKey(bytes(SigningKey(vault.seed[:32]).verify_key))
        case.info["data"] = _encode(
            WalletV5Data(public, case.sub, seqno=37).serialize()
        )
        case.payer = _wallet(case.address, case.info).payer
    case.info["balance"] = "1000000000"
    q = case.quote
    s = Scope(
        OWNER,
        uuid4(),
        q.payment,
        WALLET,
        sha256(account_id(case.address)).digest(),
        digest([19, q.product.target]),
        sha256(account_id(destinations()[1])).digest(),
        5400,
        300,
    )
    case.row["address"] = destinations()[1]
    invoice = case.invoice()
    if req_id != "sample-id":
        raw = invoice.raw
        raw["confirm_params"] = {"id": req_id}
        from app.fragment_source import prepare_transaction

        invoice = prepare_transaction(
            raw,
            product=q.product,
            req_id=req_id,
            sender_address=case.address,
            payment_nanoton=5100,
            now=case.now,
        )
    expected = InvoiceExpectation(
        q.payment,
        q.product,
        19,
        "sample",
        invoice.req_id,
        case.address,
        destinations(),
        5100,
        300,
        5400,
    )
    fee = payment_fee(
        invoice,
        expected,
        case.payer,
        seqno=37,
        synced=case.now,
        balance=10**9,
        fee=153,
        checked=case.now,
        expires=case.now + 40,
    )
    plan = Plan(
        s, Identity(19, case.payer), invoice, expected, fee, 37, case.now, 10**9
    )
    return replace(plan, storage_fee=0), case.info


def renewed_plan(plan: Plan, storage: int = 1) -> Plan:
    estimate = payment_fee(
        plan.invoice,
        plan.expected,
        plan.identity.payer,
        seqno=plan.seqno,
        synced=plan.synced,
        balance=plan.balance,
        fee=plan.estimate.fee_nanoton + 1,
        checked=plan.estimate.checked_at,
        expires=plan.estimate.valid_until,
    )
    return replace(plan, estimate=estimate, storage_fee=storage)


def trace(plan: Plan) -> tuple[dict[str, object], dict[str, object]]:
    message = plan.invoice.messages[0]
    details = {
        "aborted": False,
        "destroyed": False,
        "type": "ord",
        "compute_ph": {"success": True, "skipped": False, "exit_code": 0},
        "action": {
            "success": True,
            "valid": True,
            "no_funds": False,
            "result_code": 0,
            "skipped_actions": 0,
        },
    }
    common = {
        "mc_block_seqno": 100,
        "finality": 2,
        "emulated": False,
        "description": details,
        "now": plan.synced,
        "end_status": "active",
    }
    sender = plan.expected.sender_address
    internal = {
        "source": sender,
        "destination": message.address,
        "hash": "ab" * 32,
        "message_content": {"hash": Cell.one_from_boc(message.payload).hash.hex()},
        "value": str(message.amount),
        "bounced": False,
        "fwd_fee": "30",
    }
    source = {
        **common,
        "account": sender,
        "hash": "cd" * 32,
        "in_msg": {
            "source": None,
            "destination": sender,
            "message_content": {"hash": _SIGNED.hex()},
        },
        "out_msgs": [internal],
        "total_fees": "120",
        "account_state_before": {"balance": str(plan.balance)},
        "account_state_after": {"balance": str(plan.balance - message.amount - 150)},
    }
    return source, {
        **common,
        "account": message.address,
        "hash": "ef" * 32,
        "in_msg": internal,
    }


class OwnerTest(unittest.IsolatedAsyncioTestCase):
    def test_restore_and_commitment(self) -> None:
        plan, _ = sample()
        other = Plan.restore(plan.scope, plan.sealed_data())
        self.assertTrue(plan == other)
        decision = plan.commitment(1, 302, 1)
        for changed in (
            replace(plan, seqno=38),
            replace(plan, balance=999999),
            replace(plan, estimate=replace(plan.estimate, fee_nanoton=156)),
        ):
            self.assertNotEqual(changed.commitment(1, 302, 1), decision)
        self.assertNotEqual(plan.commitment(2, 302, 1), decision)

    def test_guards(self) -> None:
        plan, _ = sample()
        for changed in (
            replace(plan, seqno=0),
            replace(plan, seqno=True),
            replace(plan, balance=5399),
            replace(plan, synced=plan.synced - 90),
            replace(plan, estimate=replace(plan.estimate, digest=b"x" * 32)),
            replace(plan, estimate=replace(plan.estimate, fee_nanoton=301)),
            replace(plan, identity=replace(plan.identity, telegram_id=20)),
            *(
                replace(plan, scope=replace(plan.scope, **change))
                for change in (
                    {"wallet": PURCHASE_WALLET},
                    {"sender_hash": b"a" * 32},
                    {"destination_hash": b"b" * 32},
                    {"cap": 5399},
                    {"payment_id": uuid4()},
                )
            ),
        ):
            with self.assertRaises((Stop, Unavailable)):
                changed.validate(plan.synced)
        with self.assertRaisesRegex(Unavailable, "expired"):
            plan.validate(plan.estimate.valid_until)

    def test_missing_implicit_and_conflicting_network(self) -> None:
        plan, _ = sample()
        data = json.loads(plan.sealed_data())
        raw = json.loads(data["source"])
        tx = raw["transaction"]
        for network in (None, "-3", -239):
            if network is None:
                del tx["network"]
            else:
                tx["network"] = network
            data["source"] = json.dumps(raw)
            with self.assertRaises((Stop, Unavailable, ValueError)):
                Plan.restore(plan.scope, json.dumps(data))

    async def test_recheck_balance_seqno_network(self) -> None:
        plan, info = sample()
        with patch("deploy.fragment_signer.purchase._post", return_value=info):
            await plan.refresh(3)
            with self.assertRaises((Stop, Unavailable)):
                await replace(plan, seqno=38).refresh(3)
            info["balance"] = "999999"
            with self.assertRaises(Stop):
                await plan.refresh(3)
        with self.assertRaises(Unavailable):
            _wallet(plan.expected.sender_address, {**info, "network": -3})

    async def test_capture_estimates_the_same_message_and_rechecks_price(self) -> None:
        plan, info = sample()
        session = Mock()
        session.payer = plan.identity.payer
        session.identity = plan.identity
        session.connection.timeout = 4
        session.price = AsyncMock(return_value=5100)
        intents = Mock(actor=OWNER)
        intents.prior = AsyncMock(return_value=plan.invoice.req_id)
        case = examples.EstimateTest()
        case.setUp()
        with (
            patch.object(UnsignedClient, "resolve_self", return_value="sample"),
            patch.object(
                UnsignedClient, "prepare_once", return_value=plan.invoice
            ) as create,
            patch(
                "deploy.fragment_review._post", side_effect=[info, case.result]
            ) as request,
            patch.object(asyncio, "sleep"),
        ):
            result = await capture(
                plan.scope,
                session,
                intents,
                plan.invoice.product,
                ttl=30,
                interval=1.1,
                rpc_timeout=3,
            )
            assert create.await_args is not None
            self.assertIs(
                create.await_args.kwargs["recheck_price"], session._price_locked
            )
            self.assertEqual(
                result.validate(result.estimate.checked_at).fee_nanoton, 153
            )
            self.assertEqual(
                (result.seqno, result.balance, result.estimate.fee_nanoton),
                (37, 10**9, 153),
            )
            self.assertEqual(
                [call.args[0] for call in request.await_args_list],
                ["getAddressInformation", "estimateFee"],
            )
            self.assertEqual(
                result.validate(result.estimate.checked_at).maximum_total_nanoton, 5400
            )

    async def test_transient_vault_packet_never_leaves_process(self) -> None:
        vault = check_key_vault.KeyVaultTest()
        vault.setUp()
        self.addCleanup(vault.doCleanups)
        vault.enroll()
        plan, _ = sample(vault)
        expires = datetime.fromtimestamp(plan.estimate.valid_until, UTC)
        order = Order(
            plan.scope.order_id,
            OWNER,
            False,
            "fragment_stars",
            302,
            plan.scope.payment_id,
            datetime.fromtimestamp(plan.synced, UTC),
            expires,
            Stage.UNKNOWN,
        )
        item = Purchase(plan, replace(order, total=0, service="fragment_owner_50"))
        wallet, _, _, _ = WalletV5R1.from_mnemonic(
            check_key_vault._PublicNetwork(), vault.words
        )
        reference = await wallet._build_signed_msg_cell(
            [strict_message(plan.invoice, plan.expected)],
            WalletV5Params(seqno=plan.seqno, valid_until=plan.invoice.valid_until),
        )
        packet = (
            ExternalMessage(dest=wallet.address, body=reference).serialize().to_boc()
        )
        self.assertTrue(owner_sign.checked_packet(item, packet) == reference.hash)
        with self.assertRaises((ValueError, Stop)):
            owner_sign.checked_packet(item, packet + b"trailing")
        from .device import validate
        from .terminal import signing_allowed

        shown = owner_sign.device_request(item)
        validate(shown)
        current = owner_sign.device_request(replace(item, plan=renewed_plan(plan)))
        signing_allowed(shown, current, 0, 1)
        for original, storage in ((0, 0), (0, False), (None, 1), (0, 155)):
            with self.assertRaises(PermissionError):
                signing_allowed(shown, current, original, storage)  # type: ignore[arg-type]
        with self.assertRaises(PermissionError):
            signing_allowed(shown | {"cap": 5401}, current, 0, 1)

    async def test_chain_requires_both_finalized_transactions(self) -> None:
        plan, _ = sample()
        source, target = trace(plan)
        with (
            patch.object(chain, "_read", side_effect=[source, target]) as read,
            patch.object(asyncio, "sleep"),
        ):
            paid = await chain.observe(plan, _SIGNED, rpc_timeout=2, interval=1)
            self.assertEqual(paid.fee, 150)
            self.assertEqual(
                [c.args[0] for c in read.await_args_list], ["body_hash", "msg_hash"]
            )
        received = chain.obj(target["in_msg"])
        for mutation in (
            {"emulated": True},
            {"finality": 1},
            {"mc_block_seqno": 0},
            {"hash": source["hash"]},
            {"in_msg": {**received, "bounced": True}},
            {"in_msg": {**received, "hash": "ed" * 32}},
            {"in_msg": {**received, "value": "5101"}},
            {"in_msg": {**received, "message_content": {"hash": "fa" * 32}}},
            {"description": {**chain.obj(target["description"]), "aborted": True}},
        ):
            with self.assertRaises(Stop):
                chain.verify(plan, _SIGNED, source, {**target, **mutation})
        changes: tuple[dict[str, object], ...] = (
            {"out_msgs": []},
            {"total_fees": "99"},
            {"now": plan.invoice.valid_until},
            {"account_state_after": {"balance": "0"}},
        )
        for change in changes:
            with self.assertRaises(Stop):
                chain.verify(plan, _SIGNED, {**source, **change}, target)
        with self.assertRaises(Stop):
            chain.verify(plan, b"x" * 32, source, target)


async def exercise(engine: AsyncEngine, worker: AsyncEngine) -> None:
    tests = unittest.TestCase()
    shop = Shop(engine, OWNER, None, "مالک", "همکار", trial_owner_id=OWNER)
    data = PrivateData(SecretStr(secrets.token_hex(32)))
    limited = Shop(worker, OWNER, None, "مالک", "همکار", trial_owner_id=OWNER)
    store = OwnerStore(limited, data, OWNER)
    intents = Intents(shop, data, OWNER)
    async with engine.begin() as db:
        if await db.scalar(
            text("""SELECT EXISTS(SELECT FROM shop.orders) OR EXISTS(SELECT FROM shop.fragment_intents)
            OR EXISTS(SELECT FROM shop.ton_stock) OR (SELECT COUNT(*) FROM shop.customers)<>1""")
        ):
            raise PermissionError
        with tests.assertRaises((PermissionError, Stop)):
            await OwnerStore(shop, data, OWNER + 1).lock(db)
        assert await store.lock(db, spending=True) == 300
        with tests.assertRaises(DBAPIError):
            async with db.begin_nested():
                await db.execute(
                    text("UPDATE shop.fragment_owner_scope SET fee_cap=fee_cap+1")
                )

    async def make() -> tuple[Purchase, dict[str, object]]:
        plan, info = sample(req_id=uuid4().hex)
        assert await intents.claim(plan.scope.payment_id, plan.invoice.product)
        await intents.remember(plan.scope.payment_id, plan.invoice.req_id)
        return await store.issue(plan), info

    item, info = await make()
    with tests.assertRaises(Stop):
        await store.authorize(item, item.plan, "wrong")
    with tests.assertRaises(Stop):
        await store.issue(item.plan)
    with patch(
        "deploy.fragment_signer.owner_store._now", return_value=item.order.expires_at
    ):
        assert await store.abandon(item.payment) == Stage.EXPIRED
    first = item
    # هر تلاش از شناسه منحصربه‌فرد فرگمنت برخوردار است.
    item, info = await make()
    assert first.payment != item.payment
    with tests.assertRaises(Stop):
        await store.authorize(item, item.plan, first.decision)
    await store.authorize(item, item.plan, item.decision)
    with tests.assertRaises(Stop):
        await store.authorize(item, item.plan, item.decision)
    offline = AsyncMock(side_effect=TimeoutError)
    with (
        patch("deploy.fragment_signer.purchase._post", return_value=info),
        tests.assertRaises(TimeoutError),
    ):
        await owner_sign.dispatch_once(
            store,
            item.payment,
            rpc_timeout=2,
            sign=AsyncMock(side_effect=TimeoutError),
            submit=offline,
        )
    offline.assert_not_awaited()
    assert await store.abandon(item.payment, cancel=True) == Stage.FAILED
    item, info = await make()
    with tests.assertRaises(Stop):
        await store.authorize(item, renewed_plan(item.plan, 0), item.decision)
    item = await store.authorize(item, renewed_plan(item.plan), item.decision)
    assert item.plan.storage_fee == 1 and item.plan.estimate.fee_nanoton == 154
    assert await Dispatcher(shop, Sales(data)).pending(None) is None
    dummy = b"offline-test-only"
    with (
        patch("deploy.fragment_signer.purchase._post", return_value=info),
        patch.object(owner_sign, "checked_packet", return_value=_SIGNED),
    ):
        signing = AsyncMock(return_value=dummy)
        results = await asyncio.gather(
            *(
                owner_sign.dispatch_once(
                    store, item.payment, rpc_timeout=2, sign=signing, submit=offline
                )
                for _ in range(2)
            ),
            return_exceptions=True,
        )
        for error in results:
            if isinstance(error, BaseException) and not isinstance(error, Stop):
                raise error
        assert all(isinstance(e, Stop) for e in results)
        signing.assert_awaited_once()
        offline.assert_awaited_once()
    await worker.dispose()
    store = OwnerStore(limited, data, OWNER)
    assert await store.abandon(item.payment, cancel=True) == Stage.UNKNOWN
    async with engine.begin() as db:
        await store.lock(db)
        item = await store.read(db, item.payment)
        assert (await inventory(db, WALLET)).held == 5400
        with tests.assertRaises(DBAPIError):
            async with db.begin_nested():
                await db.execute(
                    text("UPDATE shop.orders SET state='failed' WHERE id=:key"),
                    {"key": item.order.id},
                )
                await db.execute(text("SET CONSTRAINTS ALL IMMEDIATE"))
    with tests.assertRaises(Stop):
        await confirm_receipt(store, item, item.decision)
    with tests.assertRaises(Stop):
        await follow_fragment(store, item, AsyncMock())
    await notify_unknown(store, item)
    await notify_unknown(store, item)
    with patch.object(
        owner_recovery,
        "observe",
        return_value=chain.verify(item.plan, _SIGNED, *trace(item.plan)),
    ) as lookup:
        for _ in range(2):
            assert await reconcile(store, item, rpc_timeout=1, interval=1)
        lookup.assert_awaited_once()
    reporter = AsyncMock(
        side_effect=[TimeoutError, "pending", "pending", "accepted", "page_done"]
    )
    with patch.object(owner_recovery, "checked_packet", return_value=_SIGNED):
        with tests.assertRaises(TimeoutError):
            await follow_fragment(store, item, reporter)
        assert await follow_fragment(store, item, reporter) == "pending"
        assert await follow_fragment(store, item, reporter, retry=True) == "page_done"
        assert await follow_fragment(store, item, reporter, retry=True) == "page_done"
    assert [c.args[0] for c in reporter.await_args_list] == [
        "report",
        "lookup",
        "lookup",
        "report",
        "lookup",
    ]
    offline.assert_awaited_once()
    async with engine.begin() as db:
        proof = await evidence(db, item)
        assert proof["owner_submit"]["packet"] != dummy.hex()
        binding = receipt_binding(item, proof["owner_chain"])
        assert proof["owner_chain"]["total"] == 5250
    with tests.assertRaises(Stop):
        await confirm_receipt(store, item, item.decision)
    assert await confirm_receipt(store, item, binding) == Stage.DELIVERED
    with tests.assertRaises(Stop):
        await confirm_receipt(store, item, binding)
    with tests.assertRaises(Stop):
        await store.issue(first.plan)
    async with engine.begin() as db:
        stock = await inventory(db, WALLET)
        assert stock.held == 0 and stock.nano == 10**9 - 5250
        assert (
            await db.scalar(
                text(
                    "SELECT count(*) FROM shop.order_results WHERE fee_units=150 AND profit=0 AND cost=0 AND fee=0"
                )
            )
            == 1
        )
        assert await db.scalar(text("SELECT count(*) FROM shop.journal")) == 0
        assert await db.scalar(text("SELECT count(*) FROM shop.fragment_intents")) == 6
        assert await db.scalar(text("SELECT count(*) FROM shop.ton_notices")) == 1
    print(
        "owner_db_ok expiry fresh_order no_replay no_passkey one_send unknown restart report_only receipt expense_no_revenue"
    )


async def database() -> None:
    config = Settings()
    if (
        not __debug__
        or config.environment != "test"
        or os.getenv("SHOP_ENVIRONMENT") != "test"
    ):
        raise PermissionError
    engine = config.engine()
    worker = create_async_engine(
        engine.url, connect_args={"server_settings": {"role": "owner_purchase"}}
    )
    try:
        await exercise(engine, worker)
    finally:
        await worker.dispose()
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(database())
