"""ثبت قصد قبل از ایجاد فاکتور. شناسه پرداخت پیش از رزرو هم پایدار است."""

import json
from dataclasses import asdict, dataclass
from hashlib import sha256
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from app.fragment_source import Product, request_id
from app.private_data import PrivateData
from app.sales_mode import require_paid
from app.shop import ConflictError, Shop


def reference(value: str) -> bytes:
    return sha256(b"fragment:v1:" + request_id(value).encode("ascii")).digest()


@dataclass(frozen=True, repr=False)
class Intents:
    shop: Shop
    data: PrivateData
    actor: int
    customer_orders: bool = False
    sandbox: bool = True

    def _authorize(self) -> None:
        if (
            not self.actor
            or self.actor
            != (
                self.shop.owner_id if self.customer_orders else self.shop.trial_owner_id
            )
            or (
                not self.sandbox
                and (not self.customer_orders or not self.shop.production_allowed)
            )
        ):
            raise PermissionError

    @property
    def engine(self) -> AsyncEngine:
        self._authorize()
        return self.shop.engine

    async def _customer(
        self, db: AsyncConnection, payment: UUID, product: Product | None = None
    ) -> int:
        if not self.customer_orders:
            return self.actor
        from app import orders
        from app.fragment_policy import current
        from app.fragment_sales import Sales
        from app.wallet import _now

        row = (
            await db.execute(
                text("""
            SELECT o.id,o.user_id FROM shop.orders o JOIN shop.fragment_sales s ON s.order_id=o.id
            WHERE o.payment_id=:payment AND o.sandbox=:sandbox AND s.recipient='customer'
        """),
                {"payment": payment, "sandbox": self.sandbox},
            )
        ).one_or_none()
        if row is None:
            raise PermissionError
        if product is not None:
            action = await orders.worker_account(db, row.id)
            sales = Sales(self.data, customer_owner=self.actor, sandbox=self.sandbox)
            await require_paid(db, row.id, self.sandbox)
            sale = await sales.read(action, row.id)
            version = await current(db, lock=True, sandbox=self.sandbox)
            if (
                sale.product != product
                or sale.order.state != orders.Stage.RESERVED
                or not await orders.prepaid(db, sale.order)
                or await _now(db) >= sale.order.expires_at
            ):
                raise ConflictError
            await sales.recheck(db, version, sale)
        return int(row.user_id)

    async def claim(self, payment: UUID, product: Product) -> bool:
        if not payment.int:
            raise ValueError("Missing payment")
        async with self.engine.begin() as db:
            uid = await self._customer(db, payment, product)
            return bool(
                await db.scalar(
                    text("""
                INSERT INTO shop.fragment_intents(payment_id,phase,customer,data)
                VALUES (:p,'requested',:actor,:data)
                ON CONFLICT DO NOTHING RETURNING true
            """),
                    {
                        "p": payment,
                        "actor": uid,
                        "data": self.data.encrypt(
                            json.dumps(asdict(product)),
                            purpose=f"fragment-request:{payment}",
                            user_id=uid,
                        ),
                    },
                )
            )

    async def remember(self, payment: UUID, req_id: str) -> None:
        async with self.engine.begin() as db:
            uid = await self._customer(db, payment)
            saved = await db.scalar(
                text("""
                INSERT INTO shop.fragment_intents(payment_id,phase,customer,data,reference)
                SELECT payment_id,'identified',customer,:data,:ref FROM shop.fragment_intents
                WHERE payment_id=:p AND customer=:actor AND phase='requested'
                ON CONFLICT DO NOTHING RETURNING true
            """),
                {
                    "p": payment,
                    "actor": uid,
                    "ref": reference(req_id),
                    "data": self.data.encrypt(
                        req_id, purpose=f"fragment-id:{payment}", user_id=uid
                    ),
                },
            )
            if not saved:
                raise ConflictError

    def _product(
        self, payment: UUID, data: bytes, *, uid: int | None = None
    ) -> Product:
        raw = json.loads(
            self.data.decrypt(
                data, purpose=f"fragment-request:{payment}", user_id=uid or self.actor
            )
        )
        if not isinstance(raw, dict) or raw.keys() != {
            "kind",
            "target",
            "amount",
            "winners",
        }:
            raise ConflictError
        return Product(**raw)

    async def requested(
        self, db: AsyncConnection, payments: tuple[UUID, ...]
    ) -> tuple[Product, ...]:
        """بازیابی فقط از قصدهای قبلی همین مالک، به ترتیب کلیدهای مورد انتظار."""
        self._authorize()
        rows = await db.execute(
            text("""
                SELECT payment_id,data FROM shop.fragment_intents
                WHERE customer=:actor AND phase='requested'
                  AND payment_id=ANY(CAST(:payments AS uuid[]))
            """),
            {"actor": self.actor, "payments": list(payments)},
        )
        saved = {row.payment_id: row.data for row in rows}
        if saved.keys() != set(payments):
            raise ConflictError
        return tuple(self._product(key, saved[key]) for key in payments)

    async def prior(self, payment: UUID, product: Product) -> str | None:
        """نبود شناسه بعد از درخواست اجازه ساخت دوباره فاکتور نمی‌دهد."""
        async with self.engine.connect() as db:
            uid = await self._customer(db, payment)
            row = (
                await db.execute(
                    text("""
                SELECT a.data AS product,b.data AS request_id FROM shop.fragment_intents a
                LEFT JOIN shop.fragment_intents b ON b.customer=a.customer AND
                    b.payment_id=a.payment_id AND b.phase='identified'
                WHERE a.payment_id=:p AND a.customer=:actor AND a.phase='requested'
            """),
                    {"p": payment, "actor": uid},
                )
            ).one_or_none()
            if not row or self._product(payment, row.product, uid=uid) != product:
                raise ConflictError
            if row.request_id is None:
                return None
            return request_id(
                self.data.decrypt(
                    row.request_id, purpose=f"fragment-id:{payment}", user_id=uid
                )
            )
