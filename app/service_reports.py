"""پیگیری شخصی و گزارش کمینه مالک، بدون مقصد، کلید یا پاسخ خام تامین‌کننده."""

from uuid import UUID

from fastapi import APIRouter, Request
from sqlalchemy import text

from app.customers import CustomerAction
from app.orders import Stage
from app.panel import Current, _shop
from app.service_sales import committed
from app.service_settings import Service, load_settings, trial_owner

router = APIRouter(prefix="/api/services")


async def tracking(action: CustomerAction, key: UUID) -> dict[str, object]:
    row = (
        (
            await action.db.execute(
                text("""
        SELECT o.id,o.service,o.state,o.total,s.units,e.at,e.reason,
            CASE WHEN o.state='delivered' THEN r.receipt END AS receipt,
            -j.amount AS paid,j.balance_after
        FROM shop.orders o JOIN shop.service_sales s ON o.id=s.order_id
        JOIN shop.order_events e ON e.order_id=o.id AND e.state=o.state
        LEFT JOIN shop.order_results r ON r.order_id=o.id
        LEFT JOIN shop.journal j ON j.order_id=o.id
        WHERE o.user_id=:user AND o.id=:key AND o.sandbox
    """),
                {"user": action.profile.user_id, "key": key},
            )
        )
        .mappings()
        .one_or_none()
    )
    if row is None:
        raise PermissionError
    return dict(row)


@router.get("/{service}/orders")
async def report(
    request: Request,
    user: Current,
    service: Service,
    state: Stage | None = None,
    before: UUID | None = None,
    q: UUID | None = None,
) -> dict[str, object]:
    shop = _shop(request)
    async with shop.engine.begin() as db:
        await trial_owner(shop, db, user.actor_id)
        policy = await load_settings(db, service)
        used = await committed(db, service)
        rows = (
            (
                await db.execute(
                    text("""
            SELECT o.id,o.state,e.at,e.reason,o.total,s.units,s.revision,
                   p.value->>'provider' AS provider,r.cost,r.fee,r.profit,
                   CASE WHEN o.state='delivered' THEN encode(r.receipt,'hex') END AS receipt,
                   (SELECT jsonb_agg(jsonb_build_object('state',ev.state,'reason',ev.reason,'at',ev.at)
                        ORDER BY ev.id) FROM shop.order_events ev WHERE ev.order_id=o.id) AS events
            FROM shop.service_sales s JOIN shop.orders o ON o.id=s.order_id
            JOIN shop.service_settings p ON p.service=s.service AND p.revision=s.revision
            JOIN shop.order_events e ON e.order_id=o.id AND e.state=o.state
            LEFT JOIN shop.order_results r ON r.order_id=o.id
            WHERE s.service=:service AND o.sandbox
            AND (CAST(:state AS text) IS NULL OR o.state=:state)
            AND (CAST(:q AS uuid) IS NULL OR o.id=:q)
            AND (CAST(:before AS uuid) IS NULL OR (o.created_at,o.id) <
                (SELECT created_at,id FROM shop.orders WHERE id=:before AND service=:service AND sandbox))
            ORDER BY o.created_at DESC,o.id DESC LIMIT 31
        """),
                    {"service": service, "state": state, "before": before, "q": q},
                )
            )
            .mappings()
            .all()
        )
        return {
            "available": str(max(0, policy.value.stock - used)),
            "committed": str(used),
            "more": len(rows) > 30,
            "items": [
                {k: str(v) if type(v) is int else v for k, v in row.items()}
                for row in rows[:30]
            ],
        }


async def history(
    action: CustomerAction, page: int
) -> tuple[list[tuple[UUID, str, int, str]], bool]:
    """فقط سفارش‌های پذیرفته شده، حتی پس از توقف فروش."""
    if not action.profile.trial or not 1 <= page <= 1_000_000:
        raise PermissionError
    found = await action.db.execute(
        text("""
            SELECT o.id, o.service, o.total, o.state
            FROM shop.orders o JOIN shop.service_sales s ON s.order_id=o.id
            WHERE o.sandbox AND o.user_id=:user
              AND o.state IN ('reserved','unknown','delivered','failed')
            ORDER BY o.created_at DESC, o.id DESC LIMIT 6 OFFSET :offset
        """),
        {"user": action.profile.user_id, "offset": (page - 1) * 5},
    )
    entries = [(r.id, r.service, r.total, r.state) for r in found]
    return entries[:5], len(entries) > 5
