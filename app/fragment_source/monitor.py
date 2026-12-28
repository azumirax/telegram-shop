"""پایش دوره‌ای مستقل از دریافت سفارش. هیچ مسیر تایید مالی ندارد."""

import asyncio
import math
from typing import Protocol

from app.fragment_source.connection import Readiness, Unavailable
from app.fragment_source.session import ServerSession


class Notices(Protocol):
    async def flush(self) -> None: ...


class Monitor:
    """یک ناظر به ازای اتصال. بازگشت از محدودیت و نیاز به احراز با تصمیم بیرونی است."""

    def __init__(
        self, session: ServerSession, notices: Notices, *, interval: float
    ) -> None:
        if (
            type(interval) not in (int, float)
            or not math.isfinite(interval)
            or interval <= 0
        ):
            raise ValueError("فاصله پایش معتبر نیست.")
        self.session = session
        self._notices = notices
        self._interval = interval
        self._start = True
        self._lock = asyncio.Lock()
        self._retried = False

    async def tick(self) -> Readiness:
        """پس از قطع ارتباط فقط یک نوبت بازیابی خواندنی، بدون بازپخش عملیات."""
        async with self._lock:
            connection = self.session.connection
            try:
                status = connection.state
                start = self._start
                self._start = False
                if status == Readiness.READY:
                    self._retried = False
                    await self.session.heartbeat()
                elif (start and status == Readiness.UNKNOWN) or (
                    status == Readiness.DISRUPTED and not self._retried
                ):
                    self._retried = status == Readiness.DISRUPTED
                    await self.session.connect("restore")
                    self._retried = False
            except Unavailable as exc:
                if exc.reason not in (
                    "offline",
                    "server",
                    "session",
                    "blocked",
                    "limited",
                    "expired",
                    "response",
                ):
                    raise
            finally:
                try:
                    await self.session.discard_expired()
                finally:
                    await self._notices.flush()
            return connection.state

    async def run(self, stop: asyncio.Event, *, initial_delay: bool = False) -> None:
        try:
            while not stop.is_set():
                if not initial_delay:
                    await self.tick()
                initial_delay = False
                try:
                    await asyncio.wait_for(stop.wait(), self._interval)
                except TimeoutError:
                    continue
        finally:
            await self.session.close()
