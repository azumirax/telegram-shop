"""فروش آزمایشی از موجودی خریداری شده. هیچ امضاکننده یا مقصد عملیاتی ندارد."""

import json
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from app import orders
from app.customers import CustomerAction
from app.orders import Order, Stage
from app.private_data import PrivateData
from app.rules import owner_only
from app.shop import ConflictError, Shop, _clean
from app.ton_address import validate_destination
from app.ton_pricing import Quote, RateBook, Rates, check_cost, quote
from app.ton_settings import TonSettings, load_settings
from app.wallet import _now


@dataclass(frozen=True)
class Stock:
    nano: int
    cost: int
    held: int

    def available(self, reserve: int) -> int:
        return max(0, self.nano - self.held - reserve)

    def estimate(self, nano: int) -> int:
        if type(nano) is not int or nano < 0 or self.nano <= 0 or self.cost < 0:
            raise ValueError("Invalid inventory")
        return (nano * self.cost + self.nano - 1) // self.nano

    def expense(self, nano: int, fee: int) -> tuple[int, int]:
        # Allocate a single rounded withdrawal. Leave the remainder on unsold stock.
        if self.nano < nano + fee or min(nano, fee) < 0:
            raise ConflictError
        cost = self.estimate(nano)
        return cost, self.estimate(nano + fee) - cost


async def inventory(db: AsyncConnection, wallet: UUID) -> Stock:
    # Re-read commitments after obtaining the lock, never in the same snapshot.
    await db.execute(
        text("SELECT pg_advisory_xact_lock(hashtext('shop.ton_stock'),hashtext(:id))"),
        {"id": str(wallet)},
    )
    row = (
        await db.execute(
            text("""
        SELECT
          (SELECT COALESCE(sum(nano),0) FROM shop.ton_stock WHERE wallet=:wallet)
          - COALESCE(sum(CASE WHEN o.state='delivered' THEN s.nano ELSE 0 END),0)
          - COALESCE(sum(r.fee_units),0) AS remaining,
          (SELECT COALESCE(sum(cost),0) FROM shop.ton_stock WHERE wallet=:wallet)
          - COALESCE(sum(r.cost+r.fee),0) AS book_value,
          COALESCE(sum(s.nano+s.fee_reserve) FILTER (WHERE o.state IN ('reserved','unknown')),0) AS held
        FROM (
            SELECT order_id,wallet,nano,fee_reserve FROM shop.ton_sales
            UNION ALL SELECT order_id,wallet,nano,fee_reserve FROM shop.fragment_sales
        ) s JOIN shop.orders o ON o.id=s.order_id
        LEFT JOIN shop.order_results r ON r.order_id=o.id WHERE s.wallet=:wallet
    """),
            {"wallet": wallet},
        )
    ).one()
    return Stock(int(row.remaining), int(row.book_value), int(row.held))


async def record_stock(
    shop: Shop,
    actor: int,
    wallet: UUID,
    *,
    source: bytes,
    nano: int,
    cost: int,
    reason: str,
    confirmed: bool,
    terms: dict[str, str] | None = None,
) -> None:
    async with shop.engine.begin() as db:
        await add_stock(
            db,
            shop,
            actor,
            wallet,
            source=source,
            nano=nano,
            cost=cost,
            reason=reason,
            confirmed=confirmed,
            terms=terms,
        )


async def add_stock(
    db: AsyncConnection,
    shop: Shop,
    actor: int,
    wallet: UUID,
    *,
    source: bytes,
    nano: int,
    cost: int,
    reason: str,
    confirmed: bool,
    terms: dict[str, str] | None = None,
) -> None:
    from app.fragment_policy import LIVE_WALLET, PURCHASE_WALLET
    from app.sales_mode import control

    if (
        confirmed is not True
        or (
            actor != shop.trial_owner_id
            and wallet not in (PURCHASE_WALLET, LIVE_WALLET)
        )
        or (
            wallet == LIVE_WALLET
            and not shop.production_allowed
            and (not terms or not (await control(db)).preparing_market(shop))
        )
        or type(source) is not bytes
        or len(source) != 32
        or any(type(v) is not int or not 0 < v < 2**63 for v in (nano, cost))
    ):
        raise ValueError("Invalid inventory entry")
    await owner_only(shop, db, actor)
    stock = await inventory(db, wallet)
    # Keep the acquisition basis stable until all outstanding sales settle.
    if stock.held or stock.nano + nano >= 2**63 or stock.cost + cost >= 2**63:
        raise ConflictError
    created = await db.scalar(
        text("""
        INSERT INTO shop.ton_stock(source,wallet,sandbox,nano,cost,actor_id,reason)
        VALUES (:source,:wallet,:sandbox,:nano,:cost,:actor,:reason)
        ON CONFLICT (source) DO NOTHING RETURNING source
    """),
        {
            "source": source,
            "sandbox": wallet != LIVE_WALLET,
            "wallet": wallet,
            "nano": nano,
            "cost": cost,
            "actor": actor,
            "reason": _clean(reason, 1, 160),
        },
    )
    if created is None:
        raise ConflictError
    if terms is not None:
        await db.execute(
            text("""
            INSERT INTO shop.ton_supply(source,terms) VALUES (:source,CAST(:terms AS jsonb))
        """),
            {"source": source, "terms": json.dumps(terms)},
        )


@dataclass(frozen=True, repr=False)
class Sale:
    order: Order
    wallet: UUID
    revision: int
    price: Quote
    address: str
    memo: str


def check_risk(
    stock: Stock,
    price: Quote,
    rates: Rates,
    settings: TonSettings,
    now: datetime,
    fee_nano: int,
    *,
    reserved: bool = False,
) -> None:
    policy = settings.pricing
    if not settings.sale_enabled or policy is None:
        raise PermissionError
    rates.require_live(now, policy)
    if (
        price.nano > rates.max_nano
        or type(fee_nano) is not int
        or fee_nano < 0
        or fee_nano > price.fee_nano
        or price.nano + price.fee_nano > 2**63 - 1
    ):
        raise ValueError("Offer or fee reservation exceeded")
    required = stock.held + settings.reserve_nano
    if not reserved:
        required += price.nano + price.fee_nano
    if stock.nano < required:
        raise ConflictError
    check_cost(
        price.total,
        max(stock.estimate(price.nano), rates.cost(price.nano)),
        max(stock.estimate(fee_nano), rates.cost(fee_nano)),
        policy,
    )


@dataclass(frozen=True)
class TrialSales:
    wallet: UUID
    data: PrivateData
    rates: RateBook

    async def issue(
        self,
        action: CustomerAction,
        key: UUID,
        *,
        address: str,
        memo: str,
        fee_nano: int,
        nano: int | None = None,
        budget: int | None = None,
    ) -> Sale:
        if not action.profile.trial:
            raise PermissionError
        validate_destination(address, memo, testnet=True)
        db = action.db
        if await db.scalar(
            text("SELECT EXISTS(SELECT 1 FROM shop.orders WHERE id=:id)"), {"id": key}
        ):
            existing = await self.read(action, key)
            if (
                existing.address,
                existing.memo,
                existing.price.budget,
                None if existing.price.budget is not None else existing.price.nano,
            ) != (address, memo, budget, nano):
                raise ConflictError
            return existing
        version = await load_settings(db)
        policy = version.value.pricing
        if policy is None or not version.value.sale_enabled:
            raise PermissionError
        stock = await inventory(db, self.wallet)
        now = await _now(db)
        rates = self.rates.current(policy)
        price = quote(rates, policy, now, fee_nano=fee_nano, nano=nano, budget=budget)
        check_risk(stock, price, rates, version.value, now, fee_nano)
        destination = self.data.encrypt(
            json.dumps([address, memo]),
            purpose=f"ton:{key}",
            user_id=action.profile.user_id,
        )
        order = await orders.create_order(
            action, key, "ton", price.total, now, price.expires_at, sandbox=True
        )
        await db.execute(
            text("""
            INSERT INTO shop.ton_sales(order_id,sandbox,wallet,revision,nano,fee_reserve,destination,quote)
            VALUES (:id,true,:wallet,:revision,:nano,:fee,:destination,CAST(:quote AS jsonb))
        """),
            {
                "id": key,
                "wallet": self.wallet,
                "revision": version.revision,
                "nano": price.nano,
                "fee": price.fee_nano,
                "destination": destination,
                "quote": price.model_dump_json(),
            },
        )
        return Sale(order, self.wallet, version.revision, price, address, memo)

    async def read(self, action: CustomerAction, key: UUID) -> Sale:
        order = await orders.get_order(action, key)
        if order.service != "ton" or not order.sandbox:
            raise PermissionError
        row = (
            await action.db.execute(
                text("""
            SELECT revision,quote,destination,nano,fee_reserve FROM shop.ton_sales
            WHERE order_id=:id AND wallet=:wallet
        """),
                {"id": key, "wallet": self.wallet},
            )
        ).one_or_none()
        if row is None:
            raise ConflictError
        price = Quote.model_validate(row.quote)
        if (order.total, order.expires_at, row.nano, row.fee_reserve) != (
            price.total,
            price.expires_at,
            price.nano,
            price.fee_nano,
        ):
            raise ConflictError
        address, memo = json.loads(
            self.data.decrypt(
                row.destination, purpose=f"ton:{key}", user_id=order.user_id
            )
        )
        validate_destination(address, memo, testnet=True)
        return Sale(order, self.wallet, row.revision, price, address, memo)

    async def confirm(self, action: CustomerAction, key: UUID) -> Stage:
        if not action.profile.trial:
            raise PermissionError
        sale = await self.read(action, key)
        order = sale.order
        if order.state != Stage.QUOTED:
            return order.state
        db = action.db
        version = await load_settings(db)
        stock = await inventory(db, self.wallet)
        now = await _now(db)
        if now >= order.expires_at:
            return await orders.expire(action, order)
        if version.revision != sale.revision:
            raise ConflictError
        sale.price.require_live(now)
        rates = self.rates.current(sale.price.policy)
        check_risk(stock, sale.price, rates, version.value, now, sale.price.fee_nano)
        return await orders.reserve(action, order)
