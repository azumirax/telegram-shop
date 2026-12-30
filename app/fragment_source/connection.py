"""کنترل اتصال یک فرایند. تایید دسترسی و ابطال آن به عهده سرویس مجاز است."""

import asyncio
import math
import time
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from enum import StrEnum
from typing import Literal


class Readiness(StrEnum):
    READY = "ready"
    AUTH_REQUIRED = "auth_required"
    EXPIRED = "expired"
    LIMITED = "limited"
    DISRUPTED = "disrupted"
    UNKNOWN = "unknown"


type Reason = Literal[
    "blocked",
    "session",
    "response",
    "offline",
    "server",
    "recipient",
    "changed",
    "price_changed",  # اختلاف قیمت یا نبود قیمت یک گزینه پس از احراز نشست، بدون توقف اتصال مشترک
    "claimed",
    "limited",
    "expired",
    "unknown",
    "alert_unavailable",
]


class Unavailable(ValueError):
    """فقط کدهای داخلی ثابت، بدون متن پاسخ یا شناسه مشتری."""

    def __init__(self, reason: Reason):
        self.reason = reason
        super().__init__(reason)


_STOPS = {
    "session": Readiness.AUTH_REQUIRED,
    "expired": Readiness.EXPIRED,
    "limited": Readiness.LIMITED,
    "blocked": Readiness.LIMITED,
    "offline": Readiness.DISRUPTED,
    "server": Readiness.DISRUPTED,
    "response": Readiness.UNKNOWN,
    "changed": Readiness.UNKNOWN,
}


class Connection:
    """فقط وضعیت غیرمحرمانه و محدودیت‌ها. هیچ نشست یا کلیدی دریافت نمی‌کند."""

    def __init__(
        self,
        *,
        timeout: float,
        spacing: float,
        rate_floor: float,
        on_stop: Callable[[Readiness], None],
        clock: Callable[[], float] = time.time,
    ) -> None:
        if any(
            type(n) not in (int, float) or not math.isfinite(n) or n <= 0
            for n in (timeout, spacing, rate_floor)
        ):
            raise ValueError("Invalid request limits")
        self.timeout = timeout
        self._spacing = spacing
        self._rate_floor = rate_floor
        self._on_stop = on_stop
        self._clock = clock
        self._lock = asyncio.Lock()
        self._state = Readiness.UNKNOWN
        self._reason: Reason = "unknown"
        self._expires = 0
        self._deadline = self._next_call = self._resume_after = 0.0

    def authorize(self, *, expires_at: int) -> None:
        """فقط پس از احراز مستقل و رفع علت توقف. این مرز داخلی احراز انجام نمی‌دهد."""
        now = self._clock()
        if (
            self._lock.locked()
            or type(expires_at) is not int
            or not math.isfinite(now)
            or not now < expires_at < 2**63
            or time.monotonic() < self._resume_after
        ):
            raise Unavailable("limited")
        self._expires = expires_at
        self._deadline = time.monotonic() + (expires_at - now)
        self._state = Readiness.READY

    def revoke(self) -> None:
        self._stop("session")

    def close(self) -> None:
        self._state = Readiness.UNKNOWN
        self._reason = "session"
        self._deadline = self._expires = 0

    def shorten(self, expires_at: int) -> None:
        """چرخش کوکی می‌تواند مهلت دسترسی جاری را کوتاه کند."""
        self.check()
        if type(expires_at) is not int:
            raise Unavailable("session")
        self._expires = min(self._expires, expires_at)
        self._deadline = min(
            self._deadline, time.monotonic() + self._expires - self._clock()
        )
        self.check()

    @property
    def rate_floor(self) -> float:
        return self._rate_floor

    @asynccontextmanager
    async def establishing(self) -> AsyncIterator[None]:
        """ورود و بازیابی زیر همان قفل درخواست‌ها، بدون مجوز موقت خرید."""
        async with self._lock:
            if time.monotonic() < self._resume_after:
                raise Unavailable("limited")
            self._state = Readiness.UNKNOWN
            self._reason = "unknown"
            try:
                yield
                self.check_establishing()
            except Unavailable as exc:
                self._stop(exc.reason)
                raise
            except asyncio.CancelledError:
                self._stop("offline")
                raise
            except Exception:  # noqa: BLE001 - خطای ابزار احراز یا ذخیره محرمانه است
                self._stop("response")
                raise Unavailable("response") from None

    def check_establishing(self) -> None:
        if (
            not self._lock.locked()
            or self._state != Readiness.UNKNOWN
            or self._reason != "unknown"
        ):
            raise Unavailable("session")

    async def before_handshake(self) -> None:
        self.check_establishing()
        await self._pace(False)
        self.check_establishing()

    def _stop(self, reason: Reason) -> None:
        if reason == "limited":
            self._resume_after = time.monotonic() + self._rate_floor
        state = _STOPS.get(reason)
        if state is None or (self._state == state and self._reason == reason):
            return
        self._state = state
        self._reason = reason
        try:
            # فقط ثبت غیرمسدودکننده در صف هشدار، بدون متن خطا یا اطلاعات سفارش.
            self._on_stop(state)
        except Exception:  # noqa: BLE001 - خطای صف هشدار نباید افشا شود
            raise Unavailable("alert_unavailable") from None

    @property
    def state(self) -> Readiness:
        if self._state == Readiness.READY and (
            not self._clock() < self._expires or time.monotonic() >= self._deadline
        ):
            self._stop("expired")
        return self._state

    def check(self) -> None:
        if self.state != Readiness.READY:
            raise Unavailable(self._reason)

    @asynccontextmanager
    async def operation(self) -> AsyncIterator[None]:
        async with self._lock:
            self.check()
            try:
                yield
                self.check()
            except Unavailable as exc:
                if self._state == Readiness.READY:
                    self._stop(exc.reason)
                raise
            except asyncio.CancelledError:
                self._stop("offline")
                raise
            except Exception:  # noqa: BLE001 - خطای مخزن پس از ثبت قصد مسیر را می‌بندد
                self._stop("response")
                raise Unavailable("response") from None

    async def before_request(self, *, retry: bool) -> None:
        self.check()
        await self._pace(retry)
        self.check()

    async def _pace(self, retry: bool) -> None:
        delay = self._spacing if retry else self._next_call - time.monotonic()
        if delay > 0:
            await asyncio.sleep(delay)
        self._next_call = time.monotonic() + self._spacing
