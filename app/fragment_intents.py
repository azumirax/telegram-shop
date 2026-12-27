"""ثبت قصد قبل از ایجاد فاکتور. شناسه پرداخت پیش از رزرو هم پایدار است."""

import json
from dataclasses import asdict, dataclass
from hashlib import sha256
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from app.fragment_source import Product, request_id
from app.private_data import PrivateData
from app.shop import ConflictError, Shop


def reference(value: str) -> bytes:
    return sha256(b"fragment:v1:" + request_id(value).encode("ascii")).digest()


@dataclass(frozen=True, repr=False)
class Intents:
    shop: Shop
    data: PrivateData
    actor: int

    @property
    def engine(self) -> AsyncEngine:
        if not self.actor or self.actor != self.shop.trial_owner_id:
            raise PermissionError
        return self.shop.engine

    async def claim(self, payment: UUID, product: Product) -> bool:
        if not payment.int:
            raise ValueError("Missing payment")
        async with self.engine.begin() as db:
            return bool(
                await db.scalar(
                    text("""
                INSERT INTO shop.fragment_intents(payment_id,phase,customer,data)
                VALUES (:p,'requested',:actor,:data)
                ON CONFLICT DO NOTHING RETURNING true
            """),
                    {
                        "p": payment,
                        "actor": self.actor,
                        "data": self.data.encrypt(
                            json.dumps(asdict(product)),
                            purpose=f"fragment-request:{payment}",
                            user_id=self.actor,
                        ),
                    },
                )
            )

    async def remember(self, payment: UUID, req_id: str) -> None:
        async with self.engine.begin() as db:
            saved = await db.scalar(
                text("""
                INSERT INTO shop.fragment_intents(payment_id,phase,customer,data,reference)
                SELECT payment_id,'identified',customer,:data,:ref FROM shop.fragment_intents
                WHERE payment_id=:p AND customer=:actor AND phase='requested'
                ON CONFLICT DO NOTHING RETURNING true
            """),
                {
                    "p": payment,
                    "actor": self.actor,
                    "ref": reference(req_id),
                    "data": self.data.encrypt(
                        req_id, purpose=f"fragment-id:{payment}", user_id=self.actor
                    ),
                },
            )
            if not saved:
                raise ConflictError

    async def prior(self, payment: UUID, product: Product) -> str | None:
        """نبود شناسه بعد از درخواست اجازه ساخت دوباره فاکتور نمی‌دهد."""
        async with self.engine.connect() as db:
            row = (
                await db.execute(
                    text("""
                SELECT a.data AS product,b.data AS request_id FROM shop.fragment_intents a
                LEFT JOIN shop.fragment_intents b ON b.customer=a.customer AND
                    b.payment_id=a.payment_id AND b.phase='identified'
                WHERE a.payment_id=:p AND a.customer=:actor AND a.phase='requested'
            """),
                    {"p": payment, "actor": self.actor},
                )
            ).one_or_none()
            if not row or json.loads(
                self.data.decrypt(
                    row.product,
                    purpose=f"fragment-request:{payment}",
                    user_id=self.actor,
                )
            ) != asdict(product):
                raise ConflictError
            if row.request_id is None:
                return None
            return request_id(
                self.data.decrypt(
                    row.request_id, purpose=f"fragment-id:{payment}", user_id=self.actor
                )
            )
