"""دادهٔ عمومی ساختگی و پاسخ‌های محلی، بدون کلید خصوصی، امضا یا ارتباط بیرونی."""

import asyncio
import json
import os
import socket
import tempfile
import unittest
from dataclasses import replace
from unittest.mock import Mock, patch
from uuid import uuid4

from nacl.signing import VerifyKey
from ton_core import ExternalMessage, NetworkGlobalID, SignatureDomain, begin_cell

from app.fragment_fulfilment import Plan
from app.fragment_source import Invoice, Product
from app.fragment_source.connection import Unavailable
from app.fragment_source.inspection import InvoiceExpectation
from deploy.fragment_review import _encode
from deploy.fragment_review import check as examples

from . import Stop, customer_device
from .check_purchase import _SIGNED, sample, trace
from .customer import CustomerSupplier, Provider, preflight, verify_chain, verify_packet
from .purchase import strict_body


class CustomerTest(unittest.IsolatedAsyncioTestCase):
    async def test_activated_socket_keeps_original_listener(self) -> None:
        with (
            tempfile.TemporaryDirectory() as folder,
            socket.socket(socket.AF_UNIX) as sock,
        ):
            path = folder + "/device.sock"
            sock.bind(path)
            with self.assertRaises(Stop):
                await customer_device._serve(sock)
            sock.listen(4)
            with (
                patch.object(socket.socket, "listen", side_effect=AssertionError),
                patch.object(
                    customer_device, "execute", return_value={"signing": False}
                ) as execute,
                patch.object(customer_device, "AUTH_UID", os.geteuid()),
            ):
                task = asyncio.create_task(customer_device._serve(sock))
                try:
                    for _ in range(2):
                        reader, writer = await asyncio.open_unix_connection(path)
                        writer.write(b'{"action":"wallet"}\n')
                        await writer.drain()
                        self.assertEqual(
                            json.loads(await asyncio.wait_for(reader.readline(), 3)),
                            {"signing": False},
                        )
                        writer.close()
                        await writer.wait_closed()
                    self.assertEqual(execute.call_count, 2)
                finally:
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)

    def setUp(self) -> None:
        self.case = examples.EstimateTest()
        self.case.setUp()
        self.wallet = dict(self.case.info)

    def order(self, product: Product, title: str) -> tuple[Invoice, InvoiceExpectation]:
        case = self.case
        price = (
            product.amount * 20_500_000
            if product.kind == "stars"
            else {3: 16_400_000_000, 6: 21_900_000_000, 12: 39_600_000_000}[
                product.amount
            ]
        )
        self.wallet["balance"] = str(price + 2_000_000_000)
        case.quote = replace(case.quote, product=product, price=price)
        payload = bytes(4) + title.encode("ascii") + b" \n\nRef#Abc123xyZ"
        invoice = case.invoice(
            {
                **case.row,
                "amount": str(price),
                "payload": _encode(begin_cell().store_bytes(payload).end_cell()),
            }
        )
        raw = invoice.raw
        tx = raw["transaction"]
        assert isinstance(tx, dict)
        del tx["network"]
        expected = InvoiceExpectation(
            uuid4(),
            product,
            321,
            "sample",
            invoice.req_id,
            case.address,
            case.quote.allowed_destinations,
            price,
            1_000_000,
            price + 1_000_000,
        )
        return replace(invoice, _source=json.dumps(raw).encode()), expected

    def test_original_messages_and_ordinary_recipients(self) -> None:
        for product, title in (
            (Product("stars", "another_user", 250), "250 Telegram Stars"),
            (Product("stars", "another_user", 10_000_000), "10000000 Telegram Stars"),
            (Product("premium", "another_user", 3), "Telegram Premium for 3 months"),
            (Product("premium", "another_user", 6), "Telegram Premium for 6 months"),
            (Product("premium", "another_user", 12), "Telegram Premium for 1 year"),
        ):
            invoice, expected = self.order(product, title)
            raw = invoice.raw
            fee, proof = preflight(
                invoice, expected, self.case.payer, self.wallet, 500_000, self.case.now
            )
            self.assertEqual(fee.fee_nanoton, 500_000)
            self.assertEqual(proof.seqno, 37)
            self.assertEqual(proof.network, "-239")
            self.assertEqual(invoice.raw, raw)

    def test_different_terms_and_stale_wallet(self) -> None:
        product = Product("stars", "another_user", 250)
        for change in (
            {"network": "-3"},
            {"chain": None},
            {"sync_utime": self.case.now - 60},
            {"balance": "5125000001"},
            {"state": "uninitialized"},
        ):
            with self.assertRaises(Unavailable):
                preflight(
                    *self.order(product, "250 Telegram Stars"),
                    self.case.payer,
                    self.wallet | change,
                    500_000,
                    self.case.now,
                )
        with self.assertRaises(Unavailable):
            preflight(
                *self.order(product, "251 Telegram Stars"),
                self.case.payer,
                self.wallet,
                500_000,
                self.case.now,
            )

    def test_packet_checked_against_original_message(self) -> None:
        invoice, expected = self.order(
            Product("stars", "another_user", 250), "250 Telegram Stars"
        )
        fee, proof = preflight(
            invoice, expected, self.case.payer, self.wallet, 500_000, self.case.now
        )
        body = strict_body(invoice, expected, proof.seqno)
        fake = begin_cell().store_cell(body).store_bytes(bytes(64)).end_cell()
        packet = ExternalMessage(dest=proof.sender, body=fake).serialize().to_boc()
        with self.assertRaisesRegex(Stop, "packet"):
            verify_packet(invoice, expected, fee, proof, packet)
        with patch.object(VerifyKey, "verify") as check:
            self.assertEqual(
                verify_packet(invoice, expected, fee, proof, packet), fake.hash
            )
            check.assert_called_once_with(
                SignatureDomain(NetworkGlobalID.MAINNET).data_to_sign(body.hash),
                bytes(64),
            )
            with self.assertRaisesRegex(Stop, "packet"):
                verify_packet(invoice, expected, fee, proof, packet + b"trailing")

    async def test_refresh_only_accepts_verified_storage_within_budget(self) -> None:
        invoice, expected = self.order(
            Product("stars", "another_user", 250), "250 Telegram Stars"
        )
        raw = Mock(spec=Provider)
        raw.estimate.return_value = self.wallet, 500_000, 0, self.case.now
        supplier = CustomerSupplier(self.case.payer, raw)
        fee, proof = await supplier.preflight(invoice, expected)
        raw.estimate.return_value = self.wallet, 500_001, 1, self.case.now
        fresh, _ = await supplier.preflight(invoice, expected, previous=fee)
        self.assertEqual((fresh.fee_nanoton, fresh.storage_fee), (500_001, 1))
        with self.assertRaises(ValueError):
            Plan(invoice, expected, replace(fee, storage_fee=1), proof).check(
                self.case.now
            )
        for amount, storage in (
            (500_001, 0),
            (500_001, None),
            (500_001, True),
            (500_001, -1),
            (500_001, 500_001),
            (1_000_001, 500_001),
        ):
            raw.estimate.return_value = self.wallet, amount, storage, self.case.now
            with self.assertRaises(Unavailable):
                await supplier.preflight(invoice, expected, previous=fee)

    async def test_two_finalized_transactions_and_original_payment(self) -> None:
        invoice, expected = self.order(
            Product("premium", "another_user", 6), "Telegram Premium for 6 months"
        )
        raw = Mock(spec=Provider)
        raw.estimate.return_value = self.wallet, 500_000, 0, self.case.now
        supplier = CustomerSupplier(self.case.payer, raw)
        fee, proof = await supplier.preflight(invoice, expected)
        plan = Plan(invoice, expected, fee, proof)
        with self.assertRaises(Unavailable):
            supplier.verify_packet(plan, b"invalid")
        with (
            patch(
                "deploy.fragment_signer.customer.time.time",
                return_value=fee.valid_until,
            ),
            self.assertRaises(Unavailable),
        ):
            await supplier.sign_once(plan)
        # استفاده از سازندهٔ پاسخ ساختگی دو تراکنش برای همان فاکتور و مانده.
        template, _ = sample()
        source, target = trace(
            replace(
                template,
                invoice=invoice,
                expected=expected,
                balance=proof.balance,
                synced=self.case.now,
            )
        )
        source["total_fees"] = "489970"
        source["account_state_after"] = {
            "balance": str(proof.balance - invoice.payment_nanoton - 490_000)
        }
        raw.transactions.return_value = source, target
        paid = await supplier.chain(plan, _SIGNED)
        assert paid is not None
        self.assertEqual(paid.fee, 490_000)
        self.assertEqual(paid.signed_body, _SIGNED)
        raw.transactions.assert_awaited_once_with(_SIGNED)
        raw.sign_once.assert_not_awaited()
        raw.submit_once.assert_not_awaited()
        with self.assertRaises(Stop):
            verify_chain(
                invoice,
                replace(expected, telegram_id=654),
                fee,
                proof,
                _SIGNED,
                source,
                target,
            )
        with self.assertRaises(Stop):
            verify_chain(
                invoice,
                expected,
                fee,
                proof,
                _SIGNED,
                source,
                {**target, "finality": 1},
            )
        with self.assertRaises(Stop):
            verify_chain(
                invoice,
                expected,
                fee,
                replace(proof, seqno=38),
                _SIGNED,
                source,
                target,
            )
