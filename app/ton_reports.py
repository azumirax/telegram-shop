"""نمای رسید و تطبیق سفارش‌ها بدون نمایش آدرس، ممو یا کلید اتصال."""

from dataclasses import dataclass, field
from datetime import datetime
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from app.customers import CustomerAction
from app.orders import Stage
from app.rules import owner_only
from app.shop import Shop
from app.ton_sales import Stock, inventory
from app.ton_settings import TonSettings, load_settings


@dataclass(frozen=True)
class Tracking:
    order: UUID
    at: datetime
    state: Stage
    nano: int
    total: int
    receipt: bytes | None = field(repr=False)
    paid: int | None
    balance_after: int | None


async def tracking(action: CustomerAction, key: UUID) -> Tracking:
    item = (
        await action.db.execute(
            text("""
                SELECT o.id, e.at, o.state, s.nano, o.total,
                    CASE WHEN o.state='delivered' THEN r.receipt END AS receipt,
                    -j.amount AS paid, j.balance_after
                FROM shop.orders o JOIN shop.ton_sales s ON s.order_id=o.id
                JOIN shop.order_events e ON e.order_id=o.id AND e.state=o.state
                LEFT JOIN shop.order_results r ON r.order_id=o.id
                LEFT JOIN shop.journal j ON j.order_id=o.id
                WHERE o.user_id=:user AND o.id=:id AND o.sandbox AND o.service='ton'
            """),
            {"user": action.profile.user_id, "id": key},
        )
    ).one_or_none()
    if item is None:
        raise PermissionError
    return Tracking(
        item.id,
        item.at,
        Stage(item.state),
        item.nano,
        item.total,
        item.receipt,
        item.paid,
        item.balance_after,
    )


@dataclass(frozen=True)
class Summary:
    stock: Stock
    available: int
    low_stock: bool
    pending: int
    held_toman: int
    revenue: int
    cost: int
    fee: int
    profit: int
    debited: int
    issues: int

    @property
    def matches(self) -> bool:
        return (
            self.issues == 0
            and self.stock.nano >= self.stock.held
            and self.stock.cost >= 0
            and self.revenue == self.debited
            and self.profit == self.revenue - self.cost - self.fee
        )


async def summary(shop: Shop, actor: int, wallet: UUID) -> Summary:
    async with shop.engine.begin() as db:
        await owner_only(shop, db, actor)
        settings = (await load_settings(db)).value
        return await locked_summary(db, wallet, settings)


async def locked_summary(
    db: AsyncConnection, wallet: UUID, settings: TonSettings
) -> Summary:
    stock = await inventory(db, wallet)

    available = stock.available(settings.reserve_nano)
    totals = (
        await db.execute(
            text("""
        SELECT count(*) FILTER (WHERE o.state='unknown'),
          coalesce(sum(o.total) FILTER (WHERE o.state IN ('reserved','unknown')),0),
          coalesce(sum(o.total) FILTER (WHERE o.state='delivered'),0),
          coalesce(sum(r.cost),0),coalesce(sum(r.fee),0),coalesce(sum(r.profit),0),
          coalesce(sum(-j.amount),0),
          count(*) FILTER (WHERE (o.state='delivered')<>(j.id IS NOT NULL) OR
             (o.state IN ('delivered','failed'))<>(r.order_id IS NOT NULL) OR
             j.amount<>-o.total OR j.user_id<>o.user_id OR j.sandbox<>o.sandbox)
        FROM shop.ton_sales s JOIN shop.orders o ON s.order_id=o.id
        LEFT JOIN shop.order_results r ON r.order_id=o.id
        LEFT JOIN shop.journal j ON j.order_id=o.id WHERE s.wallet=:wallet
    """),
            {"wallet": wallet},
        )
    ).one()
    return Summary(
        stock,
        available,
        available <= settings.low_stock_nano,
        *(int(n) for n in totals),
    )
