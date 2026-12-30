"""قرارداد محلی شاهد مستقل. کلید عمومی، انقضا و تطبیق محتوا پیش از استفاده لازم‌اند."""

import asyncio
import base64
import json
import os
import secrets
import time
from dataclasses import asdict
from datetime import UTC, datetime
from fractions import Fraction
from hashlib import sha256
from math import ceil

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from app.fragment_fulfilment import Delivery
from app.fragment_provider import APP_UID, request
from app.fragment_source.inspection import InvoiceExpectation
from app.omniston import Omniston, gross_output
from app.ton_pricing import Rate
from app.ton_replacement import ManualPurchase
from deploy.fragment_signer.purchase import check

from .market_rpc import AUTH_UID

SOURCE = "/run/starino-evidence/source.sock"


def canonical(value: object) -> bytes:
    return json.dumps(
        value, sort_keys=True, allow_nan=False, separators=(",", ":")
    ).encode("ascii")


class Attestation:
    """هیچ داده‌ای از پاسخ خام صفحه یا شناسهٔ تراکنش به رسید تبدیل نمی‌شود."""

    def __init__(self) -> None:
        self.quotes = Omniston()
        self.lock = asyncio.Lock()

    async def _read(self, action: str, scope: dict[str, object]) -> dict[str, object]:
        uid = int(os.environ["MARKET_EVIDENCE_UID"])
        key = bytes.fromhex(os.environ["MARKET_EVIDENCE_PUBLIC_KEY"])
        check(
            uid > 0 and uid not in {os.geteuid(), APP_UID, AUTH_UID} and any(key),
            "scope",
        )
        public = Ed25519PublicKey.from_public_bytes(key)
        query = {"action": action, "nonce": secrets.token_hex(32), "scope": scope}
        signed = await request(SOURCE, uid, query, seconds=3)
        signature = base64.b64decode(signed.pop("signature"), validate=True)
        public.verify(signature, b"starino:market:evidence:v1:" + canonical(signed))
        now = time.time()
        issued, expires = signed["issued"], signed["expires"]
        result = signed["result"]
        check(
            signed.keys() == {"query", "issued", "expires", "result"}
            and canonical(signed["query"]) == canonical(query)
            and type(issued) is int
            and type(expires) is int
            and issued <= now < expires <= issued + 30
            and isinstance(result, dict),
            "scope",
        )
        return result

    async def capabilities(self) -> tuple[str, ...]:
        status = await self._read("capabilities", {"products": ["stars", "premium"]})
        return tuple(
            key
            for key in ("recipient", "delivery", "rate")
            if status.get(key) is not True
        )

    async def replacement(self, nano: int) -> tuple[int, int]:
        """پوشش دقیق حجم و گس با دو RFQ خواندنی. مبلغ تومانی از پیشنهاد معتبر همان حجم."""
        async with self.lock:
            return await self._volume(nano)

    async def _volume(self, nano: int) -> tuple[int, int]:
        async with self.quotes.quote(output_nano=nano) as live:
            initial = live.current()
            gross = gross_output(nano, 0, initial.gas_nano, self.quotes.slippage_pips)
        async with self.quotes.quote(output_nano=gross) as live:
            swap = live.current()
            check(initial.quote_id != swap.quote_id, "price")
            swap.require_coverage(nano, 0)
            result = await self._read(
                "replacement",
                {"micro_usdt": swap.input_micro, "gas_nano": swap.gas_nano},
            )
            check(
                result.keys()
                == {"purchase", "rate", "gas_available_nano", "valid_until"},
                "price",
            )
            terms = ManualPurchase(**result["purchase"])
            terms.require_volume(swap.input_micro)
            rate = Rate.model_validate(result["rate"])
            now = datetime.now(UTC)
            until = result["valid_until"]
            check(
                type(result["gas_available_nano"]) is int
                and result["gas_available_nano"] >= swap.gas_nano
                and rate.source == "swap_wallet"
                and rate.received_at <= now < rate.valid_until
                and (now - rate.as_of).total_seconds() < 60
                and type(until) is int
                and now.timestamp() < until <= now.timestamp() + 300,
                "price",
            )
            live.check(swap)
            cost = (
                max(
                    terms.principal_toman,
                    ceil(Fraction(rate.value) * terms.gross_micro / 10**6),
                )
                + terms.cash_fees
            )
            return cost, min(
                until,
                int(rate.valid_until.timestamp()),
                int(rate.as_of.timestamp()) + 60,
            )

    async def delivery(self, expected: InvoiceExpectation) -> Delivery | None:
        scope = {
            "payment": str(expected.payment),
            "request": expected.req_id,
            "product": asdict(expected.product),
            "telegram_id": expected.telegram_id,
            "recipient_hash": sha256(expected.recipient.encode()).hexdigest(),
            "payment_nanoton": expected.payment_nanoton,
        }
        result = await self._read("delivery", scope)
        if result == {"pending": True}:
            return None
        check(
            result.keys() == {"delivered", "receipt"} and result["delivered"] is True,
            "receipt",
        )
        digest = bytes.fromhex(result["receipt"])
        check(
            len(digest) == 32 and any(digest) and digest.hex() == result["receipt"],
            "receipt",
        )
        return Delivery(
            expected.payment,
            expected.req_id,
            expected.product,
            expected.telegram_id,
            digest,
            True,
        )
