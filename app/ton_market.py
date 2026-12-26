"""چرخه دو منبع. اجرای سرویس به انتخاب کیف و مدرک تازگی بازار وابسته است."""

import asyncio
import logging
from collections.abc import Callable, Coroutine
from datetime import datetime
from typing import Any

from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncEngine

from app.swapwallet import Observation, SwapObserver
from app.ton_pricing import Rate, RateBook, Rates
from app.ton_settings import TonSettings, load_settings

logger = logging.getLogger(__name__)


class MarketCycle:
    """یک نمونه در پردازشگر برای هر اتصال مجاز و هر محیط مستقل."""

    def __init__(
        self,
        observer: SwapObserver,
        offer: Callable[[], Coroutine[Any, Any, tuple[Rate, int]]],
        clock: Callable[[], datetime],
        *,
        timeout_seconds: int,
        validity: Callable[[Observation], tuple[datetime, datetime]] | None = None,
    ):
        self.observer = observer
        self._validity = validity
        self._lock = asyncio.Lock()
        self._minutes = 5
        self.book = RateBook(offer, self._toman, clock, timeout_seconds=timeout_seconds)

    async def _toman(self) -> Rate:
        observation = await self.observer.refresh_if_due(self._minutes)
        if self._validity is None:
            raise ValueError("Unverified last trade")
        last_trade, deadline = self._validity(observation)
        return observation.to_rate(last_trade_at=last_trade, valid_until=deadline)

    async def refresh(self, settings: TonSettings) -> Rates | None:
        async with self._lock:
            if not settings.sale_enabled and not settings.deposit_enabled:
                self.book.invalidate()
                return None
            if settings.pricing is None:
                raise ValueError("Missing pricing policy")
            self._minutes = settings.pricing.refresh_minutes
            return await self.book.refresh_if_due(settings.pricing)

    async def run(self, engine: AsyncEngine, *, poll_seconds: int) -> None:
        if type(poll_seconds) is not int or poll_seconds <= 0:
            raise ValueError("Invalid polling interval")
        outage = False
        while True:
            try:
                try:
                    async with engine.begin() as db:
                        settings = await load_settings(db)
                except (ValueError, SQLAlchemyError):
                    self.book.invalidate()
                    raise
                # Never keep a database transaction open while requesting a quote.
                await self.refresh(settings.value)
            except (ValueError, SQLAlchemyError):
                if not outage:
                    logger.warning("ton_rates_unavailable")
                outage = True
            else:
                outage = False
            await asyncio.sleep(poll_seconds)
