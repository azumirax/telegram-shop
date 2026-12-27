"""Sandbox only. The local transport never constructs or posts a blockchain message."""

import hashlib
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from app.config import Settings
from app.private_data import PrivateData
from app.shop import Shop
from app.ton_deposits import TestWallet
from app.ton_dispatch import Evidence, Prepared
from app.ton_pricing import NANO, Rate, RateBook
from app.ton_runtime import DEPOSIT_WALLET, SALE_WALLET, TonRuntime
from app.ton_sales import Sale, TrialSales

# Fixed fixtures shared with the acceptance test. No external market feeds or signer.
_FEE = 500_000


def _fixture(ton: bool) -> Rate:
    now = datetime.now(UTC)
    return Rate(
        source="wallet" if ton else "swap_wallet",
        pair="TON/USDT" if ton else "USDT/TOMAN",
        value=Decimal("2.4") if ton else Decimal(295000),
        as_of=now,
        received_at=now,
        valid_until=now + timedelta(minutes=5),
    )


async def _wallet() -> tuple[Rate, int]:
    return _fixture(True), 200 * NANO


async def _toman() -> Rate:
    return _fixture(False)


def build(settings: Settings, shop: Shop) -> TonRuntime | None:
    if not settings.ton_trial_receiver:
        return None
    if (
        settings.environment != "staging"
        or settings.production_allowed
        or not shop.trial_owner_id
        or settings.owner_id != shop.trial_owner_id
        or settings.trial_owner_id != settings.owner_id
    ):
        return None
    return TonRuntime(
        TrialSales(
            SALE_WALLET,
            PrivateData(settings.data_key),
            RateBook(_wallet, _toman, lambda: datetime.now(UTC), timeout_seconds=2),
        ),
        TestWallet(id=DEPOSIT_WALLET, address=settings.ton_trial_receiver),
        _FEE,
    )


def _hash(payment: UUID, purpose: str) -> bytes:
    return hashlib.sha256(
        b"local-ton-trial-v1" + payment.bytes + purpose.encode()
    ).digest()


@dataclass(frozen=True)
class Simulator:
    engine: AsyncEngine
    actor: int

    def _check(self, sale: Sale) -> UUID:
        if (
            sale.wallet != SALE_WALLET
            or not sale.order.sandbox
            or sale.order.user_id != self.actor
            or not self.actor
            or sale.order.service != "ton"
        ):
            raise PermissionError
        return sale.order.payment_id

    async def prepare(self, sale: Sale) -> Prepared:
        payment = self._check(sale)
        async with self.engine.connect() as db:
            sequence = await db.scalar(
                text(
                    "SELECT count(*) FROM shop.order_events e JOIN shop.ton_sales s ON e.order_id=s.order_id WHERE e.state='unknown' AND s.wallet=:wallet"
                ),
                {"wallet": sale.wallet},
            )
        return Prepared(
            sale.wallet,
            payment,
            sale.address,
            sale.memo,
            sale.price.nano,
            _FEE,
            int(sequence or 0),
            datetime.now(UTC) + timedelta(seconds=30),
            _hash(payment, "message"),
            True,
        )

    async def broadcast_once(self, prepared: Prepared) -> None:
        if (
            not prepared.testnet
            or prepared.wallet != SALE_WALLET
            or prepared.message != _hash(prepared.payment, "message")
        ):
            raise PermissionError
        async with self.engine.begin() as db:
            # Lock through insertion. Late workers cannot publish after a negative lookup.
            await db.execute(
                text("SELECT id FROM shop.orders WHERE payment_id=:p FOR UPDATE"),
                {"p": prepared.payment},
            )
            await db.execute(
                text("""
                INSERT INTO shop.ton_simulated(payment_id,message,fee)
                SELECT o.payment_id,e.reference,:fee FROM shop.orders o
                JOIN shop.order_events e ON e.order_id=o.id AND e.state='unknown'
                JOIN shop.ton_sales s ON s.order_id=o.id
                WHERE o.state='unknown' AND o.sandbox AND o.user_id=:actor AND s.wallet=:wallet
                AND o.payment_id=:p AND e.reference=:msg
                AND (e.detail->>'fee_nano')::bigint=:fee
                AND (e.detail->>'valid_until')::timestamptz>clock_timestamp()
                ON CONFLICT DO NOTHING
            """),
                {
                    "p": prepared.payment,
                    "msg": prepared.message,
                    "fee": prepared.fee_nano,
                    "actor": self.actor,
                    "wallet": SALE_WALLET,
                },
            )

    async def lookup(self, sale: Sale, message: bytes) -> Evidence | None:
        payment = self._check(sale)
        if message != _hash(payment, "message"):
            return None
        async with self.engine.begin() as db:
            await db.execute(
                text("SELECT id FROM shop.orders WHERE payment_id=:p FOR UPDATE"),
                {"p": payment},
            )
            row = (
                await db.execute(
                    text("""
                SELECT t.fee, (e.detail->>'valid_until')::timestamptz AS expires,clock_timestamp() AS checked
                FROM shop.order_events e LEFT JOIN shop.ton_simulated t
                ON t.message=e.reference AND t.payment_id=:p
                WHERE e.order_id=:id AND e.state='unknown' AND e.reference=:msg
            """),
                    {"id": sale.order.id, "msg": message, "p": payment},
                )
            ).one_or_none()
        if row is None or (row.fee is None and row.checked < row.expires):
            return None
        delivered = row.fee is not None
        inside = _hash(payment, "internal") if delivered else None
        return Evidence(
            sale.wallet,
            payment,
            message,
            True,
            True,
            "delivered" if delivered else "not_sent",
            _hash(payment, "receipt"),
            row.fee or 0,
            sale.address,
            sale.memo,
            sale.price.nano if delivered else 0,
            inside,
            inside,
            True,
            row.checked,
        )
