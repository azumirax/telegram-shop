"""بررسی قرارداد خرید با کیف عمومی بی‌ارزش و دو مرز قطع‌شده شبکه."""

import asyncio
import json
import time
import unittest
from dataclasses import replace
from hashlib import sha256
from unittest.mock import AsyncMock, Mock, patch
from uuid import uuid4

from ton_core import NetworkGlobalID, WalletV5Data, WalletV5SubwalletID, begin_cell

from app.fragment_source import Invoice, account_id
from app.fragment_source.client import UnsignedClient
from app.fragment_source.connection import Unavailable
from app.fragment_source.inspection import estimate_scope
from app.fragment_source.session import Identity
from deploy.fragment_review import _encode, destinations
from deploy.fragment_review import check as examples

from . import Stop
from .purchase import WALLET, Plan, Scope, capture, digest, strict_body


class NetworkTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        case = examples.EstimateTest()
        case.setUp()
        case.info["balance"] = "15000"
        self.case = case
        self.scope = Scope(
            1234,
            uuid4(),
            case.quote.payment,
            WALLET,
            sha256(account_id(case.address)).digest(),
            digest([19, case.quote.product.target]),
            sha256(account_id(destinations()[0])).digest(),
            case.quote.total_limit,
            case.quote.fee_limit,
        )
        self.identity = Identity(19, case.payer)

    def invoice(self, *, implicit: bool = True) -> Invoice:
        item = self.case.invoice()
        data = item.raw
        inner = data["transaction"]
        assert isinstance(inner, dict)
        if implicit:
            del inner["network"]
        return replace(item, _source=json.dumps(data).encode())

    async def acquire(self, item: Invoice) -> Plan:
        session = Mock()
        session.identity = self.identity
        session.payer = self.identity.payer
        session.price = AsyncMock(return_value=self.case.quote.price)
        intents = Mock(actor=self.scope.actor)
        intents.prior = AsyncMock(return_value=item.req_id)
        with (
            patch.object(
                UnsignedClient, "resolve_self", return_value=self.case.quote.recipient
            ),
            patch.object(UnsignedClient, "prepare_once", return_value=item),
            patch(
                "deploy.fragment_review._post",
                side_effect=[self.case.info, self.case.result],
            ) as calls,
            patch.object(asyncio, "sleep"),
        ):
            plan = await capture(
                self.scope,
                session,
                intents,
                item.product,
                ttl=30,
                interval=1.1,
                rpc_timeout=3,
            )
            self.assertEqual(
                [x.args[0] for x in calls.await_args_list],
                ["getAddressInformation", "estimateFee"],
            )
            return plan

    async def test_original_and_network_survive_recovery_for_both_forms(self) -> None:
        for implicit in (False, True):
            invoice = self.invoice(implicit=implicit)
            original = invoice.raw
            plan = await self.acquire(invoice)
            recovered = Plan.restore(plan.scope, plan.sealed_data())
            self.assertTrue(
                recovered == plan and invoice.raw == original == recovered.invoice.raw
            )
            self.assertEqual(recovered.network, "-239")
            self.assertEqual(
                recovered.network_source,
                "connected_v5r1_mainnet" if implicit else "transaction_mainnet",
            )
            self.assertEqual(
                recovered.validate(int(time.time())).network_from_wallet, implicit
            )
            self.assertEqual(recovered.commitment(1, 1, 1), plan.commitment(1, 1, 1))
            self.assertTrue(
                strict_body(plan.invoice, plan.expected, plan.seqno).hash
                == strict_body(
                    recovered.invoice, recovered.expected, recovered.seqno
                ).hash
            )
            with (
                patch(
                    "deploy.fragment_review._post",
                    side_effect=[self.case.info, self.case.result],
                ),
                patch.object(asyncio, "sleep"),
            ):
                old = await self.case.estimate()(
                    invoice, estimate_scope(invoice, plan.expected)
                )
            with self.assertRaises(Unavailable):
                replace(plan, estimate=old).validate(int(time.time()))

    async def test_evidence_tampering_is_not_renewal(self) -> None:
        plan = await self.acquire(self.invoice())
        for fields in (
            {"network": "-3"},
            {"network_source": "transaction_mainnet"},
            {"network": None},
            {"balance": 15001},
            {"seqno": 38},
            {"fee": 151},
            {"storage_fee": True},
            {"storage_fee": -1},
            {"storage_fee": 153},
            {"payment_digest": "ba" * 32},
        ):
            changed = json.loads(plan.sealed_data()) | fields
            with self.assertRaises((Stop, Unavailable)):
                Plan.restore(plan.scope, json.dumps(changed))
        payload = _encode(
            begin_cell()
            .store_bytes(bytes(4) + b"50 Telegram Stars\nRef#other1234")
            .end_cell()
        )
        changed = json.loads(plan.sealed_data())
        raw = json.loads(changed["source"])
        raw["transaction"]["messages"][0]["payload"] = payload
        changed["source"] = json.dumps(raw)
        with self.assertRaises(Unavailable):
            Plan.restore(plan.scope, json.dumps(changed))
        changed = json.loads(plan.sealed_data())
        raw = json.loads(changed["source"])
        raw["transaction"]["network"] = "-239"
        changed["source"] = json.dumps(raw)
        changed["network_source"] = "transaction_mainnet"
        with self.assertRaises(Unavailable):
            Plan.restore(plan.scope, json.dumps(changed))

    async def test_conflicting_wallet_denied_even_with_explicit_transaction(
        self,
    ) -> None:
        testnet = WalletV5SubwalletID(network=NetworkGlobalID.TESTNET)
        for key, value in (
            ("network", -3),
            ("global_id", None),
            ("chain", "-3"),
            ("network_id", ""),
            (
                "data",
                _encode(WalletV5Data(self.case.key, testnet, seqno=37).serialize()),
            ),
            ("state", "uninitialized"),
            ("sync_utime", self.case.now - 65),
        ):
            with patch.dict(self.case.info, {key: value}):
                for implicit in (False, True):
                    with self.assertRaises(Unavailable):
                        await self.acquire(self.invoice(implicit=implicit))

    async def test_zero_seqno_only_with_matching_active_contract(self) -> None:
        self.case.info["data"] = _encode(
            WalletV5Data(self.case.key, self.case.sub, seqno=0).serialize()
        )
        plan = await self.acquire(self.invoice())
        self.assertEqual(plan.seqno, 0)
        with patch(
            "deploy.fragment_signer.purchase._post", return_value=self.case.info
        ):
            await plan.refresh(3)
            self.case.info["state"] = "uninitialized"
            with self.assertRaises(Unavailable):
                await plan.refresh(3)

    async def test_reestimate_one_invoice_no_new_purchase(self) -> None:
        plan = await self.acquire(self.invoice())
        new_time = plan.estimate.valid_until + 1
        self.case.info["sync_utime"] = new_time
        with (
            patch.object(UnsignedClient, "prepare_once") as create,
            patch.object(time, "time", return_value=new_time),
            patch.object(asyncio, "sleep"),
        ):
            with self.assertRaisesRegex(Unavailable, "expired"):
                plan.validate(new_time)
            for gas, storage, seqno, balance, reason in (
                (100, 0, 37, 15000, None),
                (99, 0, 37, 15000, None),
                (100, 1, 37, 15000, None),
                (100, 147, 37, 15000, None),
                (101, 1, 37, 15000, "fee_changed"),
                (101, 0, 37, 15000, "fee_changed"),
                (99, 0, 38, 15000, "seqno_changed"),
                (98, 0, 37, 14999, "balance_changed"),
                (100, 1, 37, 15001, "balance_changed"),
            ):
                self.case.fees["gas_fee"] = gas
                self.case.fees["storage_fee"] = storage
                self.case.info["balance"] = balance
                self.case.info["data"] = _encode(
                    WalletV5Data(self.case.key, self.case.sub, seqno=seqno).serialize()
                )
                with patch(
                    "deploy.fragment_review._post",
                    side_effect=[self.case.info, self.case.result],
                ):
                    fresh = await plan.reestimate(ttl=30, interval=1.1, rpc_timeout=3)
                self.assertEqual(plan.permits_update(fresh), reason is None)
                self.assertEqual(plan.change_reason(fresh), reason)
                self.assertEqual(
                    Plan.restore(fresh.scope, fresh.sealed_data()).storage_fee, storage
                )
                self.assertTrue(
                    fresh.invoice is plan.invoice
                    and fresh.estimate.digest != plan.estimate.digest
                )
            create.assert_not_awaited()
        with (
            patch.object(time, "time", return_value=plan.invoice.valid_until),
            patch("deploy.fragment_review._post") as rpc,
        ):
            with self.assertRaisesRegex(Unavailable, "expired"):
                await plan.reestimate(ttl=30, interval=1.1, rpc_timeout=3)
            rpc.assert_not_awaited()
