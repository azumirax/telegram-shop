"""کنترل‌های خرید محدود، فقط داخل شبکه بسته و با حساب و داده موقت."""

import asyncio
import json
import os
import secrets
import unittest
from dataclasses import asdict, replace
from datetime import UTC, datetime
from hashlib import sha256
from unittest.mock import AsyncMock, Mock, patch
from uuid import uuid4

from nacl.signing import SigningKey
from pydantic import SecretStr
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine
from ton_core import Cell, ExternalMessage, PublicKey, WalletV5Data, WalletV5Params
from tonutils.contracts.wallet import WalletV5R1

from app.auth import Session
from app.config import Settings
from app.fragment_dispatch import Dispatcher
from app.fragment_intents import Intents
from app.fragment_policy import PURCHASE_WALLET, current, save
from app.fragment_sales import Offer, Sale, Sales
from app.fragment_source import account_id
from app.fragment_source.client import ReviewError, UnsignedClient
from app.fragment_source.connection import Unavailable
from app.fragment_source.inspection import FeeEstimate, InvoiceExpectation
from app.fragment_source.session import Identity
from app.orders import Order, Stage
from app.owner_proof import OwnerProof, Proof
from app.private_data import PrivateData
from app.rules import Method, change_policy, load_policy
from app.shop import ConflictError, Shop
from app.ton_sales import inventory
from app.wallet import manual_credit, statement
from deploy.fragment_review import _encode, _wallet, destinations
from deploy.fragment_review import check as examples

from . import Stop, chain, check_key_vault, key_vault, owner_recovery, owner_sign
from .check_orders import OWNER, _configure
from .owner_recovery import Receipt, confirm_receipt, receipt_challenge, recover
from .owner_store import OwnerStore, Purchase
from .purchase import WALLET, Plan, Scope, capture, digest, strict_body, strict_message

_SIGNED = b"s" * 32


def sample(
    vault: check_key_vault.KeyVaultTest | None = None,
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
        sha256(account_id(destinations()[0])).digest(),
        5400,
        300,
    )
    invoice = case.invoice()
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
    fee = FeeEstimate(case.digest(invoice), 153, case.now, case.now + 40)
    plan = Plan(
        s, Identity(19, case.payer), invoice, expected, fee, 37, case.now, 10**9
    )
    return plan, case.info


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
            with self.assertRaises((Stop, ReviewError)):
                changed.validate(plan.synced)
        with self.assertRaisesRegex(Unavailable, "expired"):
            plan.validate(plan.estimate.valid_until)

    def test_missing_implicit_and_conflicting_network(self) -> None:
        plan, _ = sample()
        data = json.loads(plan.sealed_data())
        tx = data["raw"]["transaction"]
        for network in (None, "-3", -239):
            if network is None:
                del tx["network"]
            else:
                tx["network"] = network
            with self.assertRaises((Stop, Unavailable, ValueError)):
                Plan.restore(plan.scope, json.dumps(data))

    async def test_recheck_balance_seqno_network(self) -> None:
        plan, info = sample()
        with patch("deploy.fragment_signer.purchase._post", return_value=info):
            await plan.refresh(3)
            with self.assertRaises(Stop):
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
            self.assertEqual(result.estimate.digest, plan.estimate.digest)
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
        item = Purchase(
            plan,
            Sale(
                order,
                plan.invoice.product,
                1,
                Offer(5100, 153, 300, 1),
                plan.invoice,
                True,
            ),
        )
        with (
            patch.object(key_vault, "_STATE", vault.state),
            patch.dict(os.environ, CREDENTIALS_DIRECTORY=str(vault.creds)),
        ):
            signed, packet = owner_sign._seal(item)
            self.assertTrue(len(signed) == 32 and len(packet) > 64)
            self.assertNotEqual(
                signed, strict_body(plan.invoice, plan.expected, 37).hash
            )
            root = Cell.one_from_boc(packet)
            self.assertTrue(root.to_boc() == packet)
            wallet, _, _, _ = WalletV5R1.from_mnemonic(
                check_key_vault._PublicNetwork(), vault.words
            )
            reference = await wallet._build_signed_msg_cell(
                [strict_message(plan.invoice, plan.expected)],
                WalletV5Params(seqno=plan.seqno, valid_until=plan.invoice.valid_until),
            )
            self.assertTrue(
                signed == reference.hash
                and root.hash
                == ExternalMessage(dest=wallet.address, body=reference).serialize().hash
            )
            vault.action("revoke")
            with self.assertRaises(Stop):
                owner_sign._seal(item)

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


async def seed(engine: AsyncEngine, plan: Plan) -> tuple[OwnerStore, Intents]:
    shop = Shop(engine, OWNER, None, "مالک", "همکار", trial_owner_id=OWNER)
    data = PrivateData(SecretStr(secrets.token_hex(32)))
    store = OwnerStore(shop, data, OWNER)
    async with engine.begin() as db:
        if await db.scalar(
            text("""
            SELECT EXISTS(SELECT FROM shop.customers) OR EXISTS(SELECT FROM shop.fragment_policy)
            OR EXISTS(SELECT FROM shop.ton_stock) OR EXISTS(SELECT FROM shop.fragment_owner_scope)
            OR EXISTS(SELECT FROM shop.orders)
        """)
        ):
            raise PermissionError
        prior = await load_policy(db)
        await db.execute(
            text("""INSERT INTO shop.customers(user_id,phone_digest,phone_encrypted,phone_suffix,verified_at)
                VALUES(:uid,:digest,:encrypted,'7001',clock_timestamp())"""),
            {
                "uid": OWNER,
                "digest": secrets.token_bytes(32),
                "encrypted": data.encrypt(
                    "09000007001", purpose="phone", user_id=OWNER
                ),
            },
        )
    rules = prior.rules.model_copy(
        update={"methods": (Method.MANUAL,), "minimum": 1, "maximum": 650000}
    )
    await change_policy(shop, OWNER, prior.revision, rules, "آزمون مجزا")
    await manual_credit(shop, OWNER, OWNER, uuid4(), 600000, uuid4().hex, "آزمون")
    await _configure(shop, plan.invoice.product)
    tests = unittest.TestCase()
    async with engine.begin() as db:
        await save(db, OWNER, await current(db), "resume", "آزمون")
        with tests.assertRaises(PermissionError):
            await store.scope(db)
        stock = text("""INSERT INTO shop.ton_stock(source,wallet,sandbox,nano,cost,actor_id,reason)
            VALUES(:source,:wallet,false,1000000000,100000,:actor,'test only')""")
        record = {"source": secrets.token_bytes(32), "wallet": WALLET, "actor": OWNER}
        with tests.assertRaises(DBAPIError):
            async with db.begin_nested():
                await db.execute(stock, record)
        await db.execute(
            text("""INSERT INTO shop.fragment_owner_scope(actor,order_id,payment_id,wallet,
                    sender_hash,identity_hash,destination_hash,cap,fee_cap)
                VALUES(:actor,:order_id,:payment_id,:wallet,:sender_hash,:identity_hash,:destination_hash,:cap,:fee_cap)
            """),
            asdict(plan.scope),
        )
        with tests.assertRaises(DBAPIError):
            async with db.begin_nested():
                await db.execute(text("UPDATE shop.fragment_owner_scope SET cap=cap+1"))
        with tests.assertRaises(DBAPIError):
            async with db.begin_nested():
                await db.execute(stock, {**record, "wallet": PURCHASE_WALLET})
        await db.execute(stock, record)
        terms = {
            "method": "ton",
            "purchase_toman": "100000",
            "trade_toman": "0",
            "withdrawal_toman": "0",
            "conversion_toman": "0",
            "reference_toman": "0",
            "usdt_micro": "0",
        }
        await db.execute(
            text(
                "INSERT INTO shop.ton_supply(source,terms) VALUES(:source,CAST(:terms AS jsonb))"
            ),
            {"source": record["source"], "terms": json.dumps(terms)},
        )
        assert (await inventory(db, PURCHASE_WALLET)).nano == 0
    intents = Intents(shop, data, OWNER)
    with tests.assertRaises(ConflictError):
        await store.issue(plan, intents)
    assert await intents.claim(plan.scope.payment_id, plan.invoice.product)
    await intents.remember(plan.scope.payment_id, plan.invoice.req_id)
    return store, intents


async def exercise(engine: AsyncEngine) -> None:
    tests = unittest.TestCase()
    plan, info = sample()
    store, intents = await seed(engine, plan)
    item = await store.issue(plan, intents)
    user = Session(OWNER, "opaque")
    auth = AsyncMock(spec=OwnerProof)
    auth.begin.return_value = {"publicKey": {"challenge": "test"}, "fallback": True}
    proof = Proof(challenge="A" * 43, assertion={"type": "public-key"})
    empty = Proof(challenge="B" * 43)
    payment = plan.scope.payment_id
    with tests.assertRaises(Stop):
        await store.challenge(Session(OWNER + 1, "opaque"), auth)
    assert (await store.challenge(user, auth))["fallback"] is False
    with tests.assertRaises(Stop):
        await store.authorize(user, auth, empty, rpc_timeout=2)
    auth.verify.assert_not_awaited()
    offline = AsyncMock(side_effect=TimeoutError)
    with (
        patch("deploy.fragment_signer.purchase._post", return_value=info),
        patch.object(
            owner_sign, "_seal", return_value=(_SIGNED, b"not-a-packet")
        ) as signing,
    ):
        with tests.assertRaises(Stop):
            await store.claim(payment, rpc_timeout=2)
        assert await store.authorize(user, auth, proof, rpc_timeout=2) == payment
        auth.verify.assert_awaited_once_with(user, item.intent(), proof)
        async with engine.begin() as db:
            with tests.assertRaises(DBAPIError):
                async with db.begin_nested():
                    await db.execute(
                        text("UPDATE shop.orders SET state='delivered' WHERE id=:key"),
                        {"key": plan.scope.order_id},
                    )
        with tests.assertRaisesRegex(Stop, "reconcile_only"):
            await store.prepare(
                user,
                Mock(identity=plan.identity),
                plan.invoice.product,
                ttl=30,
                interval=1,
                rpc_timeout=2,
            )
        assert await Dispatcher(store.shop, Sales(store.data)).pending(None) is None
        attempts = await asyncio.gather(
            *(
                owner_sign.dispatch_once(store, payment, rpc_timeout=2, submit=offline)
                for _ in range(2)
            ),
            return_exceptions=True,
        )
        for attempt in attempts:
            if isinstance(attempt, BaseException) and not isinstance(attempt, Stop):
                raise attempt
        assert all(isinstance(a, Stop) for a in attempts)
        signing.assert_called_once()
        offline.assert_awaited_once_with(b"not-a-packet")
    store = OwnerStore(store.shop, store.data, OWNER)
    receipt = Receipt(payment, 19, 50, "credit-test-01", plan.synced, True)
    with patch.object(owner_recovery, "observe", side_effect=Stop("chain_ambiguous")):
        assert await recover(store, payment, rpc_timeout=2, interval=1) == Stage.UNKNOWN
    with tests.assertRaisesRegex(Stop, "awaiting_chain"):
        await receipt_challenge(store, user, auth, receipt)
    async with engine.begin() as db:
        assert (await inventory(db, WALLET)).held == 5400
        assert (
            await statement(await store.account(db))
        ).purchase_hold == item.sale.order.total
        with tests.assertRaises(DBAPIError):
            async with db.begin_nested():
                await db.execute(
                    text("UPDATE shop.orders SET state='failed' WHERE id=:key"),
                    {"key": plan.scope.order_id},
                )
    with patch.object(
        owner_recovery,
        "observe",
        return_value=chain.verify(plan, _SIGNED, *trace(plan)),
    ) as lookup:
        for _ in range(2):
            assert (
                await recover(store, payment, rpc_timeout=2, interval=1)
                == Stage.UNKNOWN
            )
        lookup.assert_awaited_once()
    for change in (
        {"payment": uuid4()},
        {"stars": 49},
        {"recipient": 18},
        {"confirmed": False},
        {"credited_at": plan.synced - 1},
        {"transaction": plan.invoice.req_id},
    ):
        with tests.assertRaises(Stop):
            await receipt_challenge(store, user, auth, replace(receipt, **change))
    with tests.assertRaises(Stop):
        await confirm_receipt(store, user, auth, receipt, empty)
    assert (await receipt_challenge(store, user, auth, receipt))["fallback"] is False
    confirmation = auth.begin.await_args.args[1]
    assert (
        confirmation["action"] == "confirm_telegram_stars_receipt"
        and confirmation["decision"] == item.decision
    )
    other = Proof(challenge="C" * 43, assertion={"type": "public-key"})
    assert await confirm_receipt(store, user, auth, receipt, other) == Stage.DELIVERED
    auth.verify.assert_awaited_with(user, confirmation, other)
    with tests.assertRaises(Stop):
        await confirm_receipt(store, user, auth, receipt, other)
    assert await recover(store, payment, rpc_timeout=2, interval=1) == Stage.DELIVERED
    async with engine.begin() as db:
        stock = await inventory(db, WALLET)
        account = await statement(await store.account(db))
        assert stock.held == 0 and stock.nano == 10**9 - 5250
        assert (
            account.matches
            and account.purchase_hold == 0
            and account.balance == 600000 - item.sale.order.total
        )
        assert (
            await db.scalar(
                text("SELECT count(*) FROM shop.order_results WHERE fee_units=150")
            )
            == 1
        )
    print(
        "owner_db_ok scope ledger limits passkey_binding race unknown dual_proof once"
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
    try:
        await exercise(engine)
    finally:
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(database())
