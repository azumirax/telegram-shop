"""رد مدرک مستقل ناقص یا کهنه، تغییر حجم نرخ و بازپخش مجوز. بدون امضا یا شبکه."""

import os
import tempfile
import time
import unittest
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from fractions import Fraction
from hashlib import sha256
from math import ceil
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch
from uuid import uuid4

from cryptography.exceptions import InvalidSignature

from app.fragment_source import Product
from app.fragment_source.inspection import InvoiceExpectation
from app.omniston import USDT_JETTON, gross_output
from deploy.fragment_signer import Stop, customer_device

from . import attestation


class Contract(unittest.IsolatedAsyncioTestCase):
    async def test_customer_console_has_no_owner_route(self) -> None:
        from app.fragment_source.connection import Unavailable

        from .runtime import Runtime

        instance = Mock(spec=Runtime)
        instance.intents = Mock(customer_orders=True)
        for command in ("owner_session", "review", "lookup", "review2"):
            with self.assertRaises(Unavailable):
                await Runtime.execute(instance, AsyncMock(), command)

    async def test_untrusted_signature_and_replay(self) -> None:
        nonce = "a" * 64
        issued = int(time.time())
        query = {
            "action": "capabilities",
            "nonce": nonce,
            "scope": {"products": ["stars"]},
        }
        msg = {
            "issued": issued,
            "expires": issued + 20,
            "query": query,
            "signature": "AAAA",
            "result": {"recipient": True, "delivery": False, "rate": True},
        }
        source = attestation.Attestation()
        with (
            patch.dict(
                os.environ,
                MARKET_EVIDENCE_UID="21470",
                MARKET_EVIDENCE_PUBLIC_KEY="01" * 32,
            ),
            patch.object(
                attestation,
                "request",
                AsyncMock(side_effect=lambda *a, **kw: msg.copy()),
            ),
            patch.object(attestation.secrets, "token_hex", return_value=nonce),
        ):
            with self.assertRaises(InvalidSignature):
                await source.capabilities("stars")
            with patch.object(attestation, "Ed25519PublicKey"):
                self.assertEqual(await source.capabilities("stars"), ("delivery",))
                with self.assertRaises(Stop):
                    await source.capabilities("premium")
                msg["expires"] = issued
                with self.assertRaises(Stop):
                    await source.capabilities("stars")
                with self.assertRaises(Stop):
                    await source.capabilities("premium")
                msg["expires"] = issued + 10
                query["nonce"] = "b" * 64
                with self.assertRaises(Stop):
                    await source.capabilities("stars")

    async def test_receipt_requires_token_when_search_has_no_number(self) -> None:
        source = attestation.Attestation()
        expected = InvoiceExpectation(
            uuid4(),
            Product("premium", "sample_friend", 12),
            None,
            "example-token",
            "example-request",
            "0:" + "ab" * 32,
            ("0:" + "cd" * 32,),
            3 * 10**9,
            1000000,
            3001000000,
            customer_token=True,
        )
        matched = sha256(expected.recipient.encode()).hexdigest()
        result = {"delivered": True, "receipt": "ef" * 32}
        read = AsyncMock(return_value=result)
        with patch.object(source, "_read", read):
            with self.assertRaises(Stop):
                await source.delivery(expected)
            result["recipient_hash"] = "00" * 32
            with self.assertRaises(Stop):
                await source.delivery(expected)
            result["recipient_hash"] = matched
            proof = await source.delivery(expected)
            self.assertEqual(proof.recipient_hash.hex(), matched)
            scope = read.await_args.args[1]
            self.assertEqual(scope["payment"], str(expected.payment))
            self.assertEqual(scope["request"], expected.req_id)
            self.assertEqual(scope["product"]["target"], expected.product.target)
            self.assertEqual(scope["product"]["amount"], 12)
            self.assertIsNone(scope["telegram_id"])
            self.assertEqual(scope["recipient_hash"], matched)
            self.assertEqual(scope["payment_nanoton"], 3 * 10**9)
            result["page_done"] = True
            with self.assertRaises(Stop):
                await source.delivery(expected)

    async def test_exact_volume_and_verified_cost(self) -> None:
        now = datetime.now(UTC)
        result = {
            "purchase": {
                "direct_ton_verified": True,
                "jetton": USDT_JETTON,
                "gross_micro": 6_100_000,
                "principal_toman": 600000,
                "step_micro": 1000,
                "trade_fee_micro": 0,
                "trade_fee_toman": 120,
                "withdrawal_micro": 100000,
                "withdrawal_toman": 0,
                "min_withdrawal_micro": 10,
                "extra_toman": 12,
            },
            "rate": {
                "source": "swap_wallet",
                "pair": "USDT/TOMAN",
                "value": "100000",
                "as_of": now.isoformat(),
                "received_at": now.isoformat(),
                "valid_until": (now + timedelta(seconds=50)).isoformat(),
            },
            "valid_until": int(time.time()) + 45,
            "gas_available_nano": 6_000_000,
        }
        source = attestation.Attestation()
        checked = Mock()
        volumes = []
        observed = now
        nano, fee = 2 * 10**9, 30_000_000

        @asynccontextmanager
        async def quote(*, output_nano):
            volumes.append(output_nano)
            view = SimpleNamespace(
                quote_id=str(output_nano),
                as_of=observed,
                input_micro=6_000_000,
                gas_nano=5_000_000,
                require_coverage=checked,
            )
            yield SimpleNamespace(
                current=lambda: view, check=lambda item: self.assertIs(view, item)
            )

        source.quotes = SimpleNamespace(
            quote=quote, slippage_pips=1000, max_age_ms=5000
        )
        with patch.object(source, "_read", AsyncMock(return_value=result)) as read:
            cost, commercial, observed_until = await source.replacement(nano, fee)
            self.assertLess(observed_until, commercial)
            self.assertEqual(observed_until, int(observed.timestamp()) + 5)
            self.assertEqual(cost, ceil(Fraction(610132 * nano, nano + fee)))
            self.assertGreaterEqual(cost + ceil(Fraction(cost * fee, nano)), 610132)
            self.assertEqual(
                volumes, [nano + fee, gross_output(nano, fee, 5_000_000, 1000)]
            )
            checked.assert_called_once_with(nano, fee)
            read.assert_awaited_once_with(
                "replacement", {"micro_usdt": 6_000_000, "gas_nano": 5_000_000}
            )
            result["purchase"]["gross_micro"] += 1000
            with self.assertRaises(ValueError):
                await source.replacement(nano, fee)
            result["purchase"]["gross_micro"] -= 1000
            result["rate"]["as_of"] = (now - timedelta(minutes=2)).isoformat()
            with self.assertRaises(Stop):
                await source.replacement(nano, fee)

            # تعهد دقیق و زمان‌دارِ خرید مستقیم به نرخ نمایشی وابسته نیست.
            del result["rate"]
            cost, commercial, observed_until = await source.replacement(nano, fee)
            self.assertLess(observed_until, commercial)
            self.assertEqual(observed_until, int(observed.timestamp()) + 5)
            self.assertEqual(cost, ceil(Fraction(600132 * nano, nano + fee)))
            result["gas_available_nano"] = 4_999_999
            with self.assertRaises(Stop):
                await source.replacement(nano, fee)
            result["gas_available_nano"] = 6_000_000
            observed = now - timedelta(seconds=5)
            with self.assertRaises(Stop):
                await source.replacement(nano, fee)
            observed = now
            result["valid_until"] = int(time.time())
            with self.assertRaises(Stop):
                await source.replacement(nano, fee)

    def test_replay_marker(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            payment = uuid4()
            customer_device._consume(Path(folder), payment)
            with self.assertRaises(FileExistsError):
                customer_device._consume(Path(folder), payment)
            self.assertEqual(len(list(Path(folder).iterdir())), 1)
