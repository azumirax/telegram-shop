"""دامنه و نسل مجوز در تراکنش همان اقدام. منبع مجوز در رابط کاربر نیست."""

from dataclasses import dataclass
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from app.access import AccessPolicy
from app.shop import ConflictError, Shop


@dataclass(frozen=True)
class Scope:
    revision: int
    sandbox: bool
    enabled: bool

    def require(self, sandbox: bool, revision: int | None = None) -> None:
        if not self.enabled or sandbox != self.sandbox:
            raise PermissionError
        if revision is not None and revision != self.revision:
            raise ConflictError


@dataclass(frozen=True, repr=False)
class Control:
    mode: str
    revision: int
    manager_id: int | None
    audience: list[int]
    quarantine: bool

    def preparing_market(self, shop: Shop) -> bool:
        """فقط تنظیم دفتر تجاری در توقف صریح، بدون مجوز خرج یا پذیرش سفارش."""
        return (
            self.mode == "stopped"
            and not self.quarantine
            and not shop.production_allowed
            and shop.market_setup
        )

    def scope(self, shop: Shop, uid: int) -> Scope:
        access = AccessPolicy(shop.owner_id, shop.manager_id)
        trial = self.mode == "test" and access.may_test(uid, self.manager_id)
        allowed = shop.production_allowed and (
            self.mode == "public" or self.mode == "limited" and uid in self.audience
        )
        return Scope(self.revision, trial, not self.quarantine and (trial or allowed))


async def control(db: AsyncConnection, *, update: bool = False) -> Control:
    row = (
        await db.execute(
            text(
                """SELECT mode,revision,manager_id,audience,quarantine
       FROM shop.sales_control WHERE singleton FOR """
                + ("UPDATE" if update else "SHARE")
            )
        )
    ).one()
    return Control(*row)


async def require_running(shop: Shop) -> None:
    async with shop.engine.connect() as db:
        if (await control(db)).quarantine:
            raise PermissionError("Restore quarantine")


async def require_paid(db: AsyncConnection, key: UUID, sandbox: bool) -> None:
    """فقط سفارش دارای برداشت در تراکنش قبلی، پیش از هر اقدام مالی جدید."""
    state = await control(db)
    row = (
        await db.execute(
            text("""
        SELECT s.sales_revision,o.user_id,o.service,s.revision
        FROM shop.orders o JOIN shop.fragment_sales s ON s.order_id=o.id
        JOIN shop.journal j ON j.order_id=o.id AND j.sandbox=o.sandbox AND j.user_id=o.user_id
        JOIN shop.order_events e ON e.order_id=o.id AND e.state='reserved'
        WHERE o.id=:key AND s.recipient='customer' AND o.sandbox=:sandbox
          AND o.state IN ('reserved','unknown')
          AND j.amount=-o.total AND e.detail->>'prepaid'='toman'
          AND e.detail->>'transaction'<>pg_current_xact_id()::text
          AND NOT EXISTS(SELECT FROM shop.journal WHERE refund_order_id=o.id)
    """),
            {"key": key, "sandbox": sandbox},
        )
    ).one_or_none()
    if (
        not row
        or row.sales_revision != state.revision
        or state.quarantine
        or (
            state.mode != "test"
            if sandbox
            else not (
                state.mode == "public"
                or state.mode == "limited"
                and row.user_id in state.audience
            )
        )
    ):
        raise PermissionError
    from app.fragment_policy import current

    version = await current(db, lock=True, sandbox=sandbox)
    if row.service not in (
        "fragment_stars",
        "fragment_premium",
    ) or not await version.accepts(
        db,
        row.revision,
        "stars" if row.service == "fragment_stars" else "premium",
        customer=True,
    ):
        raise PermissionError
