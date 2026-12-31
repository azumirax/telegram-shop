"""آزمون مستقل شبکه خاموش با اطلاعات عمومی ساختگی، بدون ساخت یا دریافت کلید خصوصی."""

import base64
import json
import time
import unittest
from dataclasses import replace
from unittest.mock import patch
from uuid import uuid4

import httpx
from ton_core import (
    Cell,
    InternalMessage,
    NetworkGlobalID,
    PublicKey,
    StateInit,
    WalletV5Data,
    WalletV5SubwalletID,
    begin_cell,
)

from app.fragment_source import Invoice, Kind, Product, prepare_transaction
from app.fragment_source.client import ReviewError
from app.fragment_source.connection import Unavailable
from app.fragment_source.inspection import (
    InvoiceExpectation,
    estimate_scope,
    inspect_invoice,
    invoice_digest,
)
from app.fragment_source.service import Quote
from app.fragment_source.session import Identity

from . import (
    _CODE,
    ToncenterEstimate,
    _check_body,
    _decode,
    _encode,
    _fee,
    _message,
    _wallet,
    destinations,
    normalize_payer,
    resolve_payer,
)


class EstimateTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.now = int(time.time())
        self.key = PublicKey(bytes(range(32)))
        self.sub = WalletV5SubwalletID(network=NetworkGlobalID.MAINNET)
        initial = StateInit(
            code=_CODE, data=WalletV5Data(self.key, self.sub).serialize()
        ).serialize()
        self.address = "0:" + initial.hash.hex()
        self.info: dict[str, object] = {
            "@type": "raw.fullAccountState",
            "state": "active",
            "code": _encode(_CODE),
            "data": _encode(WalletV5Data(self.key, self.sub, seqno=37).serialize()),
            "sync_utime": self.now,
        }
        self.payer = _wallet(self.address, self.info).payer
        self.quote = Quote(
            uuid4(),
            Product("stars", "starino_test", 50),
            19,
            "sample",
            destinations(),
            5100,
            300,
            5400,
        )
        self.fees = {
            "@type": "fees",
            "storage_fee": "0",
            "in_fwd_fee": 21,
            "gas_fee": 100,
            "fwd_fee": 32,
        }
        self.result = {
            "@type": "query.fees",
            "source_fees": self.fees,
            "destination_fees": [],
        }
        self.row: dict[str, object] = {
            "address": destinations()[0],
            "amount": 5100,
            "payload": _encode(
                begin_cell()
                .store_bytes(bytes(4) + b"50 Telegram Stars\nRef#sample123")
                .end_cell()
            ),
        }

    def invoice(self, *messages: dict[str, object]) -> Invoice:
        return prepare_transaction(
            {
                "transaction": {
                    "network": "-239",
                    "validUntil": self.now + 45,
                    "from": self.address,
                    "messages": list(messages) or [self.row],
                },
                "confirm_params": {"id": "sample-id"},
            },
            product=self.quote.product,
            req_id="sample-id",
            sender_address=self.address,
            payment_nanoton=self.quote.price,
            now=self.now,
        )

    def estimate(self) -> ToncenterEstimate:
        return ToncenterEstimate(
            Identity(19, self.payer), self.quote, ttl=30, interval=1.1, timeout=4
        )

    def digest(self, invoice: Invoice) -> bytes:
        q = self.quote
        return invoice_digest(
            invoice,
            InvoiceExpectation(
                q.payment,
                q.product,
                q.telegram_id,
                q.recipient,
                "sample-id",
                self.address,
                q.allowed_destinations,
                q.price,
                q.fee_limit,
                q.total_limit,
            ),
        )

    def test_canonical(self) -> None:
        self.assertEqual(
            _CODE.hash.hex(),
            "20834b7b72b112147e1b2fb457b84e74d1a30f04f737d4f62a668e9552d2b72f",
        )
        state = _decode(self.payer.state_init).to_boc(hash_crc32=True)
        crc = replace(
            self.payer, state_init=base64.urlsafe_b64encode(state).decode().rstrip("=")
        )
        self.assertEqual(normalize_payer(crc), self.payer)
        for change in (
            {"state_init": _encode(Cell.empty())},
            {"public_key": "00" * 32},
            {"address": "0:" + "12" * 32},
        ):
            with self.assertRaises(Unavailable):
                normalize_payer(replace(crc, **change))

    def test_wallet_rejections(self) -> None:
        test = WalletV5SubwalletID(network=NetworkGlobalID.TESTNET)
        for change in (
            {"state": "uninitialized"},
            {"code": _encode(Cell.empty())},
            {"suspended": True},
            {"data": _encode(WalletV5Data(self.key, test).serialize())},
            {
                "data": _encode(
                    WalletV5Data(
                        self.key, self.sub, is_signature_allowed=False
                    ).serialize()
                )
            },
            {
                "data": _encode(
                    WalletV5Data(
                        self.key, self.sub, extensions=Cell.empty()
                    ).serialize()
                )
            },
        ):
            with self.assertRaises(Unavailable):
                _wallet(self.address, {**self.info, **change})

    def test_products(self) -> None:
        for months, term in ((3, "3 months"), (6, "6 months"), (12, "1 year")):
            self.quote = replace(
                self.quote, product=Product("premium", "starino_test", months)
            )
            payload = bytes(4) + f"Telegram Premium for {term}\nRef#sample123".encode()
            row = {
                **self.row,
                "payload": _encode(begin_cell().store_bytes(payload).end_cell()),
            }
            self.assertEqual(_message(self.invoice(row)).send_mode, 3)
            with self.assertRaises(Unavailable):
                _message(self.invoice())

    def test_public_comment_formats_preserve_body(self) -> None:
        cases: list[tuple[Kind, int, bytes]] = [
            ("stars", 50, b"50 Telegram Stars"),
            ("premium", 3, b"Telegram Premium for 3 months"),
            ("premium", 6, b"Telegram Premium for 6 months"),
            ("premium", 12, b"Telegram Premium for 1 year"),
        ]
        for kind, amount, title in cases:
            self.quote = replace(
                self.quote, product=Product(kind, "demo_account", amount)
            )
            for separator in (b" ", b"\n", bytes.fromhex("200a0a")):
                with self.subTest(kind=kind, amount=amount, separator=separator):
                    data = bytes(4) + title + separator + b"Ref#Abc123xyZ"
                    body = begin_cell().store_bytes(data).end_cell()
                    invoice = self.invoice({**self.row, "payload": _encode(body)})
                    with patch(
                        "deploy.fragment_review.InternalMessage", wraps=InternalMessage
                    ) as encode:
                        message = _message(invoice)
                    self.assertEqual(message.send_mode, 3)
                    original = encode.call_args.kwargs["body"]
                    self.assertEqual(original.hash, body.hash)
                    self.assertEqual(original.bits.tobytes(), data)
                    self.assertEqual(invoice.messages[0].payload, body.to_boc())

    def test_premium_split_preserves_original_cells(self) -> None:
        for months, term in ((3, b"3 months"), (6, b"6 months"), (12, b"1 year")):
            self.quote = replace(
                self.quote, product=Product("premium", "demo_account", months)
            )
            data = bytes(4) + b"Telegram Premium for " + term + b" \n\nRef#Abc123xyZ"
            tail = begin_cell().store_bytes(data[39:]).end_cell()
            root = begin_cell().store_bytes(data[:39]).store_ref(tail).end_cell()
            flat = begin_cell().store_bytes(data).end_cell()
            for index in (False, True):
                for crc in (False, True):
                    raw = root.to_boc(has_idx=index, hash_crc32=crc)
                    value = base64.urlsafe_b64encode(raw).decode().rstrip("=")
                    with self.subTest(months=months, index=index, crc=crc):
                        item = self.invoice({**self.row, "payload": value})
                        encoded = _message(item)
                        self.assertEqual(item.messages[0].payload, raw)
                        expected = InternalMessage(
                            dest=destinations()[0], value=self.quote.price, body=root
                        )
                        self.assertEqual(
                            encoded.message.serialize().hash, expected.serialize().hash
                        )
                        self.assertEqual(encoded.send_mode, 3)
                        other = self.invoice({**self.row, "payload": _encode(flat)})
                        self.assertNotEqual(self.digest(item), self.digest(other))

    async def test_split_rejections_before_rpc(self) -> None:
        self.quote = replace(self.quote, product=Product("premium", "demo_account", 3))
        data = bytes(4) + b"Telegram Premium for 3 months \n\nRef#Abc123xyZ"
        part, end = data[:39], data[39:]

        def split(left: bytes, right: bytes) -> Cell:
            child = begin_cell().store_bytes(right).end_cell()
            return begin_cell().store_bytes(left).store_ref(child).end_cell()

        tail = begin_cell().store_bytes(end).end_cell()
        exotic = Cell(
            begin_cell().store_uint(2, 8).store_bytes(bytes(32)).end_cell().bits, [], 2
        )
        odd = begin_cell().store_bytes(end).store_bit(0).end_cell()
        deep = begin_cell().store_bytes(end).store_ref(Cell.empty()).end_cell()
        cases = [
            (exotic, "exotic"),
            (begin_cell().store_bytes(part).store_ref(exotic).end_cell(), "exotic"),
            (
                begin_cell().store_bytes(part).store_bit(0).store_ref(tail).end_cell(),
                "alignment",
            ),
            (begin_cell().store_bytes(part).store_ref(odd).end_cell(), "alignment"),
            (
                begin_cell()
                .store_bytes(part)
                .store_ref(tail)
                .store_ref(Cell.empty())
                .end_cell(),
                "branch",
            ),
            (begin_cell().store_bytes(part).store_ref(deep).end_cell(), "depth"),
            (split(data, b""), "split"),
            (split(data[:38], data[38:]), "split"),
            (split(data[:40], data[40:]), "split"),
            (split(part, end + b"x"), "split"),
            (split(part, end[:-1]), "split"),
            (split(part, end[:-1] + b"\x00"), "reference"),
            (split(part, b"!" + end[1:]), "reference"),
            (split(part.replace(b"3 months", b"6 months"), end), "title"),
            (split(part.replace(b" \n\n", b"   "), end), "separator"),
            (split(b"\x01" + part[1:], end), "opcode"),
        ]
        for cell, reason in cases:
            item = self.invoice({**self.row, "payload": _encode(cell)})
            with (
                self.subTest(reason=reason),
                patch("deploy.fragment_review._post") as rpc,
                self.assertRaises(ReviewError) as error,
            ):
                await self.estimate()(item, self.digest(item))
            self.assertEqual(error.exception.code, "estimate_message_" + reason)
            self.assertEqual(str(error.exception), "unknown")
            rpc.assert_not_called()
        root = split(part, end)
        with self.assertRaises(ReviewError) as mismatch:
            _check_body(self.quote.product, root, root.to_boc() + b"\x00")
        self.assertEqual(mismatch.exception.code, "estimate_message_container")
        with self.assertRaises(ReviewError) as stars:
            _check_body(Product("stars", "demo_account", 50), root, root.to_boc())
        self.assertEqual(stars.exception.code, "estimate_message_split")

    async def test_split_unsigned_body_and_fee(self) -> None:
        self.quote = replace(self.quote, product=Product("premium", "demo_account", 3))
        data = bytes(4) + b"Telegram Premium for 3 months \n\nRef#Abc123xyZ"
        tail = begin_cell().store_bytes(data[39:]).end_cell()
        root = begin_cell().store_bytes(data[:39]).store_ref(tail).end_cell()
        item, expected = self.implicit_invoice(root)
        q = self.quote
        with patch(
            "deploy.fragment_review._post", side_effect=[self.info, self.result]
        ) as rpc:
            result = await self.estimate()(item, estimate_scope(item, expected))
        self.assertEqual(rpc.await_count, 2)
        assert rpc.await_args is not None
        self.assertEqual(rpc.await_args.args[0], "estimateFee")
        body = _decode(rpc.await_args.args[3]).begin_parse()
        body.load_uint(128)
        self.assertEqual(body.load_uint(2), 2)
        self.assertEqual(body.load_bytes(64), bytes(64))
        action = body.load_ref().begin_parse()
        self.assertEqual(action.load_ref().hash, Cell.empty().hash)
        self.assertEqual(action.load_uint(32), 0x0EC3C86D)
        self.assertEqual(action.load_uint(8), 3)
        original = InternalMessage(dest=destinations()[0], value=q.price, body=root)
        self.assertEqual(action.load_ref().hash, original.serialize().hash)
        review = inspect_invoice(
            item, expected, result, now=int(time.time()), unsigned_mainnet=True
        )
        self.assertTrue(review.network_from_wallet)
        self.assertEqual(review.estimated_total_nanoton, q.price + 153)
        self.assertEqual(item.messages[0].payload, root.to_boc())
        with self.assertRaises(Unavailable):
            inspect_invoice(item, expected, result, now=int(time.time()))

    async def test_wrong_comment_never_leaves_estimator(self) -> None:
        title = bytes(4) + b"50 Telegram Stars"
        suffix = b"Ref#demo12345"
        for data, reason in [
            (b"\0\0\0\1" + title[4:] + b" " + suffix, "opcode"),
            (bytes(4) + b"51 Telegram Stars \n\n" + suffix, "title"),
            (title + b" \n\nRef#demo1234", "reference"),
            (title + b" \n\nRef#demo123456", "reference"),
            (title + b" \n\nRef#demo_2345", "reference"),
            (title + b" \n\n" + suffix + b"\n", "reference"),
            (title + b" \n\n" + suffix + suffix, "reference"),
            (title + b" \n\n" + suffix + b"\0", "reference"),
            *(
                (title + sep + suffix, "separator")
                for sep in (
                    b"",
                    b"  ",
                    b"\t",
                    b"\r\n",
                    b"\n\n",
                    b" \n",
                    b"  \n\n",
                    b" \n\n\n",
                    b"\xc2\xa0",
                )
            ),
        ]:
            body = begin_cell().store_bytes(data).end_cell()
            item = self.invoice({**self.row, "payload": _encode(body)})
            with (
                self.subTest(reason=reason),
                patch("deploy.fragment_review._post") as rpc,
                self.assertRaises(ReviewError) as error,
            ):
                await self.estimate()(item, self.digest(item))
            self.assertEqual(error.exception.code, "estimate_message_" + reason)
            self.assertEqual(str(error.exception), "unknown")
            rpc.assert_not_called()

    def test_messages(self) -> None:
        nested = (
            begin_cell()
            .store_cell(_decode(self.row["payload"]))
            .store_ref(Cell.empty())
            .end_cell()
        )
        for change in (
            {"address": "0:" + "33" * 32},
            {"amount": 5101},
            {"stateInit": "AA=="},
            {"payload": None},
            {"payload": _encode(nested)},
            {"payload": _encode(Cell.empty())},
        ):
            with self.assertRaises(Unavailable):
                _message(self.invoice({**self.row, **change}))
        with self.assertRaises(Unavailable):
            _message(self.invoice(self.row, self.row))

    def test_fees(self) -> None:
        for change in (
            {"fwd_fee": 0},
            {"gas_fee": False},
            {"storage_fee": -1},
            {"in_fwd_fee": "1.2"},
            {"extra": 1},
        ):
            with self.assertRaises(Unavailable):
                _fee({**self.result, "source_fees": {**self.fees, **change}})
        with self.assertRaises(Unavailable):
            _fee({**self.result, "destination_fees": [self.fees]})

    async def test_stale_or_changed(self) -> None:
        invoice = self.invoice()
        estimate = self.estimate()
        with patch(
            "deploy.fragment_review._post",
            return_value={**self.info, "sync_utime": self.now - 31},
        ) as rpc:
            with self.assertRaises(Unavailable):
                await estimate(invoice, bytes(32))
            rpc.assert_not_called()
            with self.assertRaises(Unavailable):
                await estimate(invoice, self.digest(invoice))
            rpc.assert_awaited_once_with("getAddressInformation", self.address, 4)

    def implicit_invoice(self, body: Cell) -> tuple[Invoice, InvoiceExpectation]:
        raw = self.invoice({**self.row, "payload": _encode(body)}).raw
        tx = raw["transaction"]
        assert isinstance(tx, dict)
        del tx["network"]
        q = self.quote
        expected = InvoiceExpectation(
            q.payment,
            q.product,
            q.telegram_id,
            q.recipient,
            "sample-id",
            self.address,
            q.allowed_destinations,
            q.price,
            q.fee_limit,
            q.total_limit,
        )
        invoice = prepare_transaction(
            raw,
            product=q.product,
            req_id="sample-id",
            sender_address=self.address,
            payment_nanoton=q.price,
            now=self.now,
        )
        self.assertEqual(invoice.raw, raw)
        return invoice, expected

    async def test_unsigned_network_verified_with_live_contract_checks(self) -> None:
        self.quote = replace(self.quote, product=Product("premium", "demo_account", 12))
        data = bytes(4) + b"Telegram Premium for 1 year \n\nRef#demo12345"
        body = begin_cell().store_bytes(data).end_cell()
        invoice, expected = self.implicit_invoice(body)
        raw = invoice.raw
        scope = estimate_scope(invoice, expected)
        with self.assertRaises(Unavailable):
            invoice_digest(invoice, expected)
        testnet = WalletV5SubwalletID(network=NetworkGlobalID.TESTNET)
        changes: list[dict[str, object]] = [
            {"network": "-3"},
            {"state": "uninitialized"},
            {"code": _encode(Cell.empty())},
            {"data": _encode(WalletV5Data(self.key, testnet).serialize())},
            {"sync_utime": self.now - 90},
        ]
        for change in changes:
            with (
                patch(
                    "deploy.fragment_review._post", return_value={**self.info, **change}
                ) as rpc,
                self.assertRaises(Unavailable),
            ):
                await self.estimate()(invoice, scope)
            rpc.assert_awaited_once_with("getAddressInformation", self.address, 4)
        with patch(
            "deploy.fragment_review._post", side_effect=[self.info, self.result]
        ) as rpc:
            fee = await self.estimate()(invoice, scope)
        self.assertEqual(
            [c.args[0] for c in rpc.await_args_list],
            ["getAddressInformation", "estimateFee"],
        )
        self.assertIsNotNone(fee.mainnet)
        result = inspect_invoice(
            invoice, expected, fee, now=int(time.time()), unsigned_mainnet=True
        )
        self.assertTrue(result.network_from_wallet)
        self.assertEqual(result.fee_nanoton, 153)
        self.assertEqual(invoice.raw, raw)
        with self.assertRaises(Unavailable):
            inspect_invoice(invoice, expected, fee, now=int(time.time()))

    async def test_estimate_diagnostics(self) -> None:
        unsupported = self.invoice({**self.row, "payload": _encode(Cell.empty())})
        item = self.invoice()
        estimate = self.estimate()
        cases: list[tuple[Invoice, list[object], str]] = [
            (unsupported, [], "estimate_message_opcode"),
            (item, [{}], "estimate_wallet"),
            (item, [self.info, Unavailable("offline")], "estimate_rpc"),
            (item, [self.info, {}], "estimate_fee"),
        ]
        for invoice, replies, code in cases:
            with (
                self.subTest(code=code),
                patch("deploy.fragment_review._post", side_effect=replies) as rpc,
                self.assertRaises(ReviewError) as error,
            ):
                await estimate(invoice, self.digest(invoice))
            self.assertEqual(error.exception.code, code)
            self.assertEqual(error.exception.reason, "unknown")
            self.assertEqual(rpc.await_count, len(replies))

    async def test_http_contract(self) -> None:
        calls: list[httpx.Request] = []

        def handle(request: httpx.Request) -> httpx.Response:
            calls.append(request)
            result = self.info if len(calls) <= 2 else self.result
            stream = httpx.ByteStream(
                json.dumps({"ok": True, "result": result}).encode()
            )
            return httpx.Response(200, stream=stream)

        invoice = self.invoice()
        digest = self.digest(invoice)
        client_type = httpx.AsyncClient

        def client(**kwargs: object) -> httpx.AsyncClient:
            self.assertIs(kwargs["trust_env"], False)
            self.assertIs(kwargs["follow_redirects"], False)
            return client_type(transport=httpx.MockTransport(handle))

        with patch("deploy.fragment_review.httpx.AsyncClient", client):
            self.assertEqual(await resolve_payer(self.address, timeout=3), self.payer)
            estimate = await self.estimate()(invoice, digest)
        self.assertEqual(estimate.fee_nanoton, 153)
        self.assertEqual(estimate.digest, digest)
        self.assertEqual(estimate.valid_until, self.now + 30)
        self.assertEqual(
            [str(c.url) for c in calls],
            ["https://toncenter.com/api/v2/getAddressInformation"] * 2
            + ["https://toncenter.com/api/v2/estimateFee"],
        )
        for call in calls:
            self.assertEqual(call.method, "POST")
            self.assertEqual(json.loads(call.content)["address"], self.address)
        request = json.loads(calls[-1].content)
        self.assertEqual(set(request), {"address", "body", "ignore_chksig"})
        self.assertIs(request["ignore_chksig"], True)
        body = _decode(request["body"]).begin_parse()
        self.assertEqual(body.load_uint(32), 0x7369676E)
        self.assertEqual(body.load_uint(32), self.sub.pack())
        self.assertEqual(body.load_uint(32), invoice.valid_until)
        self.assertEqual(body.load_uint(32), 37)
        self.assertEqual(body.load_uint(2), 2)
        self.assertEqual(body.load_bytes(64), bytes(64))
        action = body.load_ref().begin_parse()
        self.assertEqual(action.load_ref().hash, Cell.empty().hash)
        self.assertEqual(action.load_uint(32), 0x0EC3C86D)
        self.assertEqual(action.load_uint(8), 3)
        self.assertEqual(
            action.load_ref().hash, _message(invoice).message.serialize().hash
        )


if __name__ == "__main__":
    unittest.main()
