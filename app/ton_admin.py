"""گزارش مشترک ربات و وب برای مالک آزمایشی، بدون نشانی، یادداشت یا کلید کیف."""

import re
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from sqlalchemy import text

from app.orders import Stage
from app.rules import owner_only
from app.shop import Shop
from app.ton_deposits import Outcome
from app.ton_runtime import DEPOSIT_WALLET, SALE_WALLET


@dataclass(frozen=True)
class Page[T]:
    items: list[T]
    total: int


@dataclass(frozen=True)
class OrderRow:
    id: UUID
    state: str
    at: datetime
    nano: int
    total: int
    payment_id: UUID
    paid: int | None
    cost: int | None
    fee: int | None
    fee_nano: int | None
    profit: int | None
    receipt: str | None
    breakdown: dict[str, int] | None = None


@dataclass(frozen=True)
class DepositRow:
    tx: str | None
    invoice_id: UUID | None
    state: str
    at: datetime
    nano: int | None
    expected_nano: int | None
    amount: int | None
    expires_at: datetime | None


_ORDERS = """
    SELECT o.id, o.payment_id, o.total, s.nano, e.at,
      CASE WHEN o.state='quoted' AND o.expires_at<=statement_timestamp()
           THEN 'expired' ELSE o.state END AS state,
      e.detail->'breakdown' AS breakdown,
      -j.amount AS paid,r.cost,r.fee,r.fee_units AS fee_nano,r.profit,
      CASE WHEN o.state='delivered' THEN encode(r.receipt,'hex') END AS receipt
    FROM shop.orders o
    JOIN shop.ton_sales s ON s.order_id=o.id AND s.sandbox
    JOIN shop.order_events e ON e.order_id=o.id AND e.state=o.state
    LEFT JOIN shop.order_results r ON r.order_id=o.id
    LEFT JOIN shop.journal j ON j.order_id=o.id AND j.sandbox AND j.user_id=o.user_id
    WHERE o.sandbox AND o.user_id=:actor AND o.service='ton' AND s.wallet=:wallet
      AND (:q='' OR o.id::text=:q OR o.payment_id::text=:q)
"""

_DEPOSITS = """
    SELECT encode(t.tx,'hex') AS tx,i.id AS invoice_id,
      coalesce(t.outcome,CASE WHEN i.expires_at<=statement_timestamp()
                              THEN 'expired' ELSE 'open' END) AS state,
      coalesce(t.received_at,i.created_at) AS at,t.nano,i.nano AS expected_nano,
      i.amount,i.expires_at
    FROM shop.ton_invoices i FULL JOIN shop.ton_incoming t ON t.invoice_id=i.id
    WHERE (i.id IS NULL OR (i.sandbox AND i.user_id=:actor AND (i.wallet=:wallet OR i.wallet IN (SELECT id FROM shop.ton_wallets WHERE role='receive'))))
      AND (t.tx IS NULL OR (t.wallet=:wallet OR t.wallet IN (SELECT id FROM shop.ton_wallets WHERE role='receive')))
      AND (:q='' OR i.id::text=:q OR encode(t.tx,'hex')=:q)
"""


async def _list[T](
    shop: Shop,
    actor: int,
    kind: type[T],
    *,
    page: int,
    size: int,
    q: str,
    state: str,
) -> Page[T]:
    if not actor or actor != shop.trial_owner_id:
        raise PermissionError
    if not 1 <= page <= 1_000_000 or not 1 <= size <= 30:
        raise ValueError("Invalid page")
    if q and not re.fullmatch(r"[0-9a-fA-F-]{1,64}", q):
        raise ValueError("Invalid reference")
    if kind is OrderRow:
        source, wallet, tie = _ORDERS, SALE_WALLET, "id"
        if state and state not in Stage:
            raise ValueError("Invalid order state")
    else:
        source, wallet, tie = _DEPOSITS, DEPOSIT_WALLET, "tx,invoice_id"
        if state not in {"", "open", "expired", "review"} and state not in Outcome:
            raise ValueError("Invalid deposit state")
    async with shop.engine.begin() as db:
        await owner_only(shop, db, actor)
        result = await db.execute(
            text(f"""
                SELECT count(*) OVER() AS records, matches.*
                FROM ({source}) AS matches
                WHERE :state='' OR state=:state
                      OR (:state='review' AND state NOT IN ('open','expired','credited'))
                ORDER BY at DESC,{tie} LIMIT :size OFFSET :offset
            """),
            {
                "actor": actor,
                "wallet": wallet,
                "state": state,
                "q": q.lower(),
                "size": size,
                "offset": (page - 1) * size,
            },
        )
        items: list[T] = []
        total = 0
        for row in result.mappings():
            values = dict(row)
            total = values.pop("records")
            items.append(kind(**values))
        return Page(items, total)


async def orders(
    shop: Shop,
    actor: int,
    *,
    page: int = 1,
    size: int = 10,
    q: str = "",
    state: str = "",
) -> Page[OrderRow]:
    return await _list(shop, actor, OrderRow, page=page, size=size, q=q, state=state)


async def deposits(
    shop: Shop,
    actor: int,
    *,
    page: int = 1,
    size: int = 10,
    q: str = "",
    state: str = "",
) -> Page[DepositRow]:
    return await _list(shop, actor, DepositRow, page=page, size=size, q=q, state=state)
