"""سوابق شخصی مشتری در محیط آزمایشی، بدون مقصد، یادداشت یا اطلاعات حساب دیگران."""

from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from sqlalchemy import text

from app.customers import CustomerAction
from app.ton_deposits import Outcome


@dataclass(frozen=True)
class Entry:
    id: UUID
    at: datetime
    nano: int
    amount: int
    state: str


_ORDERS = """
    SELECT o.id,o.created_at,s.nano,o.total AS amount,o.state
    FROM shop.orders o JOIN shop.ton_sales s ON s.order_id=o.id AND s.sandbox
    WHERE o.sandbox AND o.user_id=:uid AND s.wallet=:wallet AND o.service='ton'
          AND o.state IN ('reserved','unknown','delivered','failed')
    ORDER BY o.created_at DESC,o.id DESC LIMIT :size OFFSET :offset
"""
_INVOICES = """
    SELECT i.id,i.created_at,i.nano,i.amount,
           CASE WHEN EXISTS (SELECT FROM shop.ton_incoming t
                             WHERE t.invoice_id=i.id AND t.outcome='credited') THEN 'settled'
                WHEN EXISTS (SELECT FROM shop.ton_incoming t WHERE t.invoice_id=i.id) THEN 'review'
                WHEN i.expires_at<=statement_timestamp() THEN 'expired' ELSE 'open' END AS state
    FROM shop.ton_invoices i WHERE i.sandbox AND i.user_id=:uid AND i.wallet=:wallet
    ORDER BY i.created_at DESC,i.id DESC LIMIT :size OFFSET :offset
"""


async def history(
    action: CustomerAction, wallet: UUID, *, invoices: bool, page: int, size: int = 5
) -> tuple[list[Entry], bool]:
    if not action.profile.trial:
        raise PermissionError
    if not 1 <= page <= 1_000_000 or not 1 <= size <= 10:
        raise ValueError("Invalid page")
    result = await action.db.execute(
        text(_INVOICES if invoices else _ORDERS),
        {
            "uid": action.profile.user_id,
            "wallet": wallet,
            "size": size + 1,
            "offset": (page - 1) * size,
        },
    )
    items = [
        Entry(row.id, row.created_at, row.nano, row.amount, row.state) for row in result
    ]
    return items[:size], len(items) > size


async def latest_review(
    action: CustomerAction, invoice: UUID
) -> tuple[Outcome, int] | None:
    if not action.profile.trial:
        raise PermissionError
    row = (
        await action.db.execute(
            text("""
        SELECT t.outcome,t.nano FROM shop.ton_invoices i
        JOIN shop.ton_incoming t ON t.invoice_id=i.id AND t.wallet=i.wallet
        WHERE i.id=:id AND i.user_id=:uid AND i.sandbox AND t.outcome<>'credited'
        ORDER BY t.position DESC LIMIT 1
    """),
            {"uid": action.profile.user_id, "id": invoice},
        )
    ).one_or_none()
    return (Outcome(row.outcome), row.nano) if row else None
