"""پیش‌فاکتور و رزرو پنج خدمت با اعتبار آزمایشی و موتور سفارش مشترک."""

from dataclasses import dataclass
from datetime import timedelta
from fractions import Fraction
from typing import Self
from uuid import UUID

from pydantic import Field, model_validator
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from app import orders
from app.customers import CustomerAction
from app.orders import Order, Stage
from app.private_data import PrivateData
from app.rules import RuleModel
from app.service_settings import Service, ServiceSettings, load_settings
from app.shop import ConflictError
from app.ton_pricing import Positive, charge, check_cost
from app.wallet import _now


class Selection(RuleModel):
    """فقط شناسه نهایی مقصد. تبدیل نام یا لینک به شناسه کار رابط تاییدشده است."""

    service: Service
    units: Positive
    peer: int = Field(gt=-(2**52), lt=2**52, repr=False)
    post: int | None = Field(default=None, gt=0, lt=2**31, repr=False)
    gift: Positive | None = Field(default=None, repr=False)

    @model_validator(mode="after")
    def check(self) -> Self:
        if self.service in ("stars", "premium", "gift"):
            if self.peer <= 0:
                raise ValueError("User required")
        elif self.peer >= -(10**12):
            raise ValueError("Channel or supergroup required")
        if (self.service == "reaction") != (self.post is not None):
            raise ValueError("Invalid post")
        if (self.service == "gift") != (self.gift is not None) or (
            self.service == "gift" and self.units != 1
        ):
            raise ValueError("Invalid gift")
        if self.service == "premium" and self.units not in (3, 6, 12):
            raise ValueError("Invalid term")
        return self


def price(item: Selection, policy: ServiceSettings) -> int:
    return price_for_units(item.service, item.units, policy)


def price_for_units(service: Service, units: int, policy: ServiceSettings) -> int:
    policy.check_service(service)
    if not policy.enabled:
        raise PermissionError
    if (
        type(units) is not int
        or not policy.min_units <= units <= policy.max_units
        or (service == "premium" and units not in (3, 6, 12))
    ):
        raise ValueError("Outside limits")
    cost = policy.unit_cost * units
    total = charge(Fraction(cost), policy)
    check_cost(total, cost, policy.fee, policy)
    return total


@dataclass(frozen=True)
class Sale:
    order: Order
    item: Selection
    revision: int
    policy: ServiceSettings


async def committed(db: AsyncConnection, service: Service) -> int:
    # قفل و خواندن در دو دستور جدا تا رزرو رقیب پس از انتظار دیده شود.
    await db.execute(
        text(
            "SELECT pg_advisory_xact_lock(hashtext('shop.service_sales'),hashtext(:service))"
        ),
        {"service": service},
    )
    return int(
        await db.scalar(
            text("""
        SELECT coalesce(sum(s.units),0) FROM shop.service_sales s
        JOIN shop.orders o ON o.id=s.order_id
        WHERE s.service=:service AND o.state IN ('reserved','unknown','delivered')
    """),
            {"service": service},
        )
    )


async def check_stock(db: AsyncConnection, item: Selection, stock: int) -> None:
    if await committed(db, item.service) + item.units > stock:
        raise ConflictError


@dataclass(frozen=True)
class TrialSales:
    data: PrivateData

    async def read(self, action: CustomerAction, key: UUID) -> Sale:
        order = await orders.get_order(action, key)
        row = (
            await action.db.execute(
                text("""
            SELECT s.service, s.revision, s.units, s.destination, p.value
            FROM shop.service_sales s JOIN shop.service_settings p USING(service,revision)
            WHERE s.order_id=:id
        """),
                {"id": key},
            )
        ).one_or_none()
        if row is None or not order.sandbox or row.service != order.service:
            raise PermissionError
        item = Selection.model_validate_json(
            self.data.decrypt(
                row.destination, purpose=f"services:{key}", user_id=order.user_id
            )
        )
        policy = ServiceSettings.model_validate(row.value)
        if (
            item.service != row.service
            or item.units != row.units
            or price(item, policy) != order.total
            or order.expires_at
            != order.created_at + timedelta(seconds=policy.quote_seconds)
        ):
            raise ConflictError
        return Sale(order, item, row.revision, policy)

    async def issue(self, action: CustomerAction, key: UUID, item: Selection) -> Sale:
        if not action.profile.trial:
            raise PermissionError
        item = Selection.model_validate(item.model_dump())
        db = action.db
        if await db.scalar(
            text("SELECT EXISTS(SELECT FROM shop.orders WHERE id=:id)"), {"id": key}
        ):
            prior = await self.read(action, key)
            if prior.item != item:
                raise ConflictError
            return prior
        version = await load_settings(db, item.service)
        policy = version.value
        total = price(item, policy)
        await check_stock(db, item, policy.stock)
        now = await _now(db)
        order = await orders.create_order(
            action,
            key,
            item.service,
            total,
            now,
            now + timedelta(seconds=policy.quote_seconds),
            sandbox=True,
        )
        await db.execute(
            text("""
            INSERT INTO shop.service_sales(order_id,sandbox,service,revision,units,destination)
            VALUES (:id,true,:service,:revision,:units,:destination)
        """),
            {
                "id": key,
                "service": item.service,
                "revision": version.revision,
                "units": item.units,
                "destination": self.data.encrypt(
                    item.model_dump_json(),
                    purpose=f"services:{key}",
                    user_id=order.user_id,
                ),
            },
        )
        return Sale(order, item, version.revision, policy)

    async def confirm(self, action: CustomerAction, key: UUID) -> Stage:
        if not action.profile.trial:
            raise PermissionError
        sale = await self.read(action, key)
        order = sale.order
        if order.state != Stage.QUOTED:
            return order.state
        if await _now(action.db) >= order.expires_at:
            return await orders.expire(action, order)
        version = await load_settings(action.db, sale.item.service)
        if version.revision != sale.revision:
            raise ConflictError
        await check_stock(action.db, sale.item, sale.policy.stock)
        return await orders.reserve(action, order)
