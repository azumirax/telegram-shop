"""رد مدرک مستقل ناقص یا کهنه، تغییر حجم نرخ و بازپخش مجوز. بدون امضا یا شبکه."""

import os
import tempfile
import time
import unittest
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch
from uuid import uuid4

from cryptography.exceptions import InvalidSignature

from app.omniston import USDT_JETTON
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
            "scope": {"products": ["stars", "premium"]},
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
                await source.capabilities()
            with patch.object(attestation, "Ed25519PublicKey"):
                self.assertEqual(await source.capabilities(), ("delivery",))
                msg["expires"] = issued
                with self.assertRaises(Stop):
                    await source.capabilities()
                msg["expires"] = issued + 10
                query["nonce"] = "b" * 64
                with self.assertRaises(Stop):
                    await source.capabilities()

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

        @asynccontextmanager
        async def quote(*, output_nano):
            view = SimpleNamespace(
                quote_id=str(output_nano),
                input_micro=6_000_000,
                gas_nano=5_000_000,
                require_coverage=checked,
            )
            yield SimpleNamespace(
                current=lambda: view, check=lambda item: self.assertIs(view, item)
            )

        source.quotes = SimpleNamespace(quote=quote, slippage_pips=1000)
        with patch.object(source, "_read", AsyncMock(return_value=result)):
            cost, _ = await source.replacement(2 * 10**9)
            self.assertEqual(cost, 610132)
            checked.assert_called_once_with(2 * 10**9, 0)
            result["purchase"]["gross_micro"] += 1000
            with self.assertRaises(ValueError):
                await source.replacement(2 * 10**9)
            result["purchase"]["gross_micro"] -= 1000
            result["rate"]["as_of"] = (now - timedelta(minutes=2)).isoformat()
            with self.assertRaises(Stop):
                await source.replacement(2 * 10**9)

    def test_replay_marker(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            payment = uuid4()
            customer_device._consume(Path(folder), payment)
            with self.assertRaises(FileExistsError):
                customer_device._consume(Path(folder), payment)
            self.assertEqual(len(list(Path(folder).iterdir())), 1)
