"""هشدارهای اتصال فرگمنت برای صف خصوصی مالک، بدون دسترسی به نشست یا سفارش."""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from uuid import uuid4

from app.fragment_source.connection import Connection, Readiness, Unavailable
from app.rules import owner_only
from app.shop import Shop
from app.ton_queue import enqueue

CONNECTION_KIND = "fragment_connection"
CONNECTION_MESSAGES = {
    Readiness.AUTH_REQUIRED.value: "fn_auth",
    Readiness.EXPIRED.value: "fn_expired",
    Readiness.LIMITED.value: "fn_limited",
    Readiness.DISRUPTED.value: "fn_disrupted",
    Readiness.UNKNOWN.value: "fn_uncertain",
    "market_rate": "fn_market_rate",
    "market_low": "fn_market_low",
}


class ConnectionNotices:
    """برای on_stop یک اتصال. هر نوبت پایش را در monitor همان نمونه اجرا کنید."""

    def __init__(self, shop: Shop, *, customer: bool = False) -> None:
        self._shop = shop
        self._customer = customer
        self._pending: dict[Readiness, str] = {}
        self._lock = asyncio.Lock()

    def __call__(self, state: Readiness) -> None:
        if not isinstance(state, Readiness):
            raise Unavailable("alert_unavailable")
        if state != Readiness.READY and state not in self._pending:
            self._pending[state] = f"{CONNECTION_KIND}:{uuid4().hex}"

    @asynccontextmanager
    async def monitor(self, connection: Connection) -> AsyncIterator[None]:
        try:
            yield
        finally:
            # حتی در نوبت بدون درخواست، خواندن وضعیت انقضا را تشخیص می‌دهد.
            _ = connection.state
            await self.flush()

    async def flush(self) -> None:
        async with self._lock:
            while self._pending:
                state, event = next(iter(self._pending.items()))
                actor = (
                    self._shop.owner_id
                    if self._customer
                    or getattr(self._shop, "production_allowed", False)
                    else self._shop.trial_owner_id
                )
                try:
                    async with self._shop.engine.begin() as db:
                        await owner_only(self._shop, db, actor)
                        await enqueue(db, actor, CONNECTION_KIND, state.value, event)
                except Exception:  # noqa: BLE001 - خطای پایگاه داده در هشدار جایی ندارد
                    raise Unavailable("alert_unavailable") from None
                # حتی اگر نتیجه ثبت نامعلوم باشد، تلاش بعد همان کلید یکتا را دارد.
                del self._pending[state]
