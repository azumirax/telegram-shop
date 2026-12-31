"""ریز بهای واقعی روی همان میانگین موزون موجودی TON، در تراکنش تسویه."""

from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

_FIELDS = (
    "purchase_toman",
    "trade_toman",
    "withdrawal_toman",
    "conversion_toman",
    "other_toman",
)

# تمام هزینه‌های قبلی شامل سهم تامین کارمزد شبکه از همان موجودی کسر می‌شوند.
# order_results مبلغ مرجع است. نبود تفکیک در یک سند قدیمی مجوز فرض بهای خرید نیست.
_SUMS = ", ".join(
    f"""sum(CASE WHEN supply THEN (parts->>'{name}')::numeric
         ELSE -(parts->>'{name}')::numeric - (parts->>'network_{name}')::numeric END) AS {name}"""
    for name in _FIELDS
)
_REMAINING = text(f"""
    WITH sales AS (
        SELECT order_id FROM shop.ton_sales WHERE wallet=:wallet
        UNION ALL SELECT order_id FROM shop.fragment_sales WHERE wallet=:wallet
    ), changes AS (
        SELECT true AS supply, s.cost, d.terms || jsonb_build_object(
            'other_toman', coalesce(d.terms->>'other_toman','0')
        ) AS parts
        FROM shop.ton_stock s LEFT JOIN shop.ton_supply d USING(source)
        WHERE s.wallet=:wallet
        UNION ALL
        SELECT false, -r.cost-r.fee, e.detail->'breakdown' FROM sales s
        JOIN shop.order_results r USING(order_id)
        LEFT JOIN shop.order_events e ON e.order_id=s.order_id AND e.state IN ('delivered','failed')
        WHERE r.cost<>0 OR r.fee<>0
    )
    SELECT sum(cost) AS remaining, bool_and(parts IS NOT NULL) AS complete, {_SUMS},
        sum(CASE WHEN supply THEN
            CASE WHEN parts->>'method'='ton' THEN 0 ELSE (parts->>'purchase_toman')::numeric END
            ELSE -coalesce((parts->>'usdt_purchase_toman')::numeric,0)
                 -coalesce((parts->>'network_usdt_purchase_toman')::numeric,0) END) AS usdt,
        round(sum(CASE WHEN supply THEN
            (parts->>'reference_toman')::numeric * (parts->>'usdt_micro')::numeric
            ELSE 0 END) / 1000000)
        - sum(CASE WHEN supply THEN 0 ELSE coalesce((parts->>'reference_toman')::numeric,0)
                     + coalesce((parts->>'network_reference_toman')::numeric,0) END) AS baseline
    FROM changes
""")


def _split(parts: dict[str, int], amount: int) -> dict[str, int]:
    """روش بزرگ‌ترین باقیمانده، با ترتیب ثابت برای مبالغ مساوی."""
    total = sum(parts.values())
    if not 0 <= amount <= total:
        raise ValueError("Amount exceeds remaining inventory")
    if total == 0:
        return dict.fromkeys(parts, 0)
    portions = {k: divmod(amount * value, total) for k, value in parts.items()}
    result = {k: item[0] for k, item in portions.items()}
    ranked = sorted(parts, key=lambda k: -portions[k][1])
    for key in ranked[: amount - sum(result.values())]:
        result[key] += 1
    return result


def _allocate(
    parts: dict[str, int], usdt: int, baseline: int, cost: int, fee: int
) -> dict[str, int]:
    result = {"network_toman": fee}
    remaining = parts.copy()
    for prefix, amount in (("", cost), ("network_", fee)):
        shares = _split(remaining, amount)
        # مرجع فقط با سهم خرید تتر مقایسه می‌شود. اختلاف جزو اصل خرید است.
        bought = _split(
            {"usdt": usdt, "direct": remaining["purchase_toman"] - usdt},
            shares["purchase_toman"],
        )["usdt"]
        if bought:
            reference = (baseline * bought + usdt // 2) // usdt
            result[prefix + "usdt_purchase_toman"] = bought
            result[prefix + "reference_toman"] = reference
            result[prefix + "difference_toman"] = bought - reference
            usdt -= bought
            baseline -= reference
        for key, value in shares.items():
            result[prefix + key] = value
            remaining[key] -= value
    return result


async def allocate(
    db: AsyncConnection, wallet: UUID, cost: int, fee: int
) -> dict[str, int]:
    """فقط زیر قفل inventory و پیش از finish. جمع کل در order_results حفظ می‌شود."""
    if any(type(x) is not int or x < 0 for x in (cost, fee)):
        raise ValueError("Invalid expense")
    if not cost and not fee:
        return {}
    row = (await db.execute(_REMAINING, {"wallet": wallet})).mappings().one()
    if not row["complete"] or any(
        row[key] is None for key in (*_FIELDS, "usdt", "baseline")
    ):
        return {}
    parts = {k: int(row[k]) for k in _FIELDS}
    usdt, baseline = int(row["usdt"]), int(row["baseline"])
    if (
        min(parts.values()) < 0
        or sum(parts.values()) != row["remaining"]
        or not 0 <= usdt <= parts["purchase_toman"]
        or baseline < 0
    ):
        return {}
    return _allocate(parts, usdt, baseline, cost, fee)
