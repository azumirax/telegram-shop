"""نرخ مرجعِ موجودی عمده، فقط برای پیشنهاد تازه. این خدمت معامله نمی‌کند."""

import asyncio
import json
import time
from dataclasses import asdict, dataclass, replace
from decimal import localcontext
from fractions import Fraction
from math import ceil

from sqlalchemy import text

from app.fragment_connection_notice import CONNECTION_KIND
from app.fragment_policy import LIVE_WALLET, Policy, current
from app.fragment_sales import RATE_SOURCE as SOURCE
from app.fragment_sales import Offer
from app.omniston import Omniston
from app.rules import owner_only
from app.sales_mode import control
from app.shop import Shop
from app.swapwallet import Observation, SwapObserver
from app.ton_pricing import NANO
from app.ton_queue import enqueue
from app.ton_sales import Stock, inventory


@dataclass(frozen=True)
class Rate:
    rate_toman: str
    rate_at: int
    valid_until: int
    input_micro: int
    output_nano: int
    quote_at: int
    usdt_toman: str
    http_date: int

    def offer(self, nano: int, fee_cap: int) -> tuple[Offer, int]:
        # نرخ فقط برای اصل است. موتور قیمت، هزینهٔ شبکه را یک بار منظور می‌کند.
        replacement = ceil(Fraction(self.rate_toman) * nano / NANO)
        return (
            Offer(
                nano,
                fee_cap,
                fee_cap,
                replacement,
                SOURCE,
                self.rate_at,
                self.rate_toman,
            ),
            self.valid_until,
        )


class Rates:
    """یک نمونه در کل عمر کارگزار، حتی پس از تعویض نشست فرگمنت."""

    def __init__(self, shop: Shop):
        self.shop = shop
        self.cash = SwapObserver()
        self.quotes = Omniston()
        self._lock = asyncio.Lock()
        self._rate: Rate | None = None
        self._started = 0.0
        self._retry = 0.0
        self.issue: str | None = None

    async def _alert(self, cause: str) -> None:
        async with self.shop.engine.begin() as db:
            actor = self.shop.owner_id
            await owner_only(self.shop, db, actor)
            # قید یکتا در پایگاه، هشدارهای هم‌زمان و پس از راه‌اندازی مجدد را یکی می‌کند.
            await enqueue(
                db,
                actor,
                CONNECTION_KIND,
                cause,
                f"market:{cause}:{int(time.time()) // 3600}",
            )

    async def stock_alert(
        self, stock: Stock, rules: Policy, balance: int | None = None
    ) -> None:
        free = stock.available(rules.direct.reserve_nano)
        if free <= rules.direct.low_nano or (
            balance is not None and balance < stock.available(0)
        ):
            await self._alert("market_low")

    async def _observe(self, observed: Observation, minutes: int) -> Rate:
        # هدف یک TON است. ورودی واقعی برای خرید این واحد را می‌خوانیم.
        # افزایش جزئی خروجی به علت گام میکروتتر اعتباری برای خریدار نیست.
        async with self.quotes.quote(output_nano=NANO) as live:
            # به‌روزرسانی‌های در راه را پیش از انتخاب نمونه پردازش کن.
            # بین خواندن آخرین پیشنهاد، محاسبه و کنترل آن وقفه نینداز.
            await asyncio.sleep(0)
            quote = live.current()
            if (
                type(quote.input_micro) is not int
                or not 0 < quote.input_micro < 2**63
                or not NANO <= quote.output_nano <= NANO + NANO // 200
                or not observed.price.is_finite()
                or observed.price <= 0
            ):
                raise ValueError("Invalid market observation")
            with localcontext() as ctx:
                ctx.prec = 60
                value = observed.price * quote.input_micro / 10**6
            if not 0 < value < 10**18:
                raise ValueError("Invalid market observation")
            live.check(quote)
        observed_at = int(min(observed.received_at, quote.received_at).timestamp())
        rate = Rate(
            format(value, "f"),
            observed_at,
            observed_at + minutes * 60,
            quote.input_micro,
            quote.output_nano,
            int(quote.as_of.timestamp()),
            format(observed.price, "f"),
            int(observed.response_date.timestamp()),
        )
        if (
            self.cash.current(minutes) is not observed
            or not rate.rate_at <= time.time() < rate.valid_until
        ):
            raise ValueError("Stale market observation")
        return rate

    async def _record(self, rate: Rate) -> None:
        async with self.shop.engine.begin() as db:
            await db.execute(
                text("""INSERT INTO shop.fragment_audit(actor,reason,detail)
                   VALUES(:actor,'market_rate',CAST(:detail AS jsonb))"""),
                {
                    "actor": self.shop.owner_id,
                    "detail": json.dumps(
                        {"rate_source": SOURCE, "unit": "TOMAN/TON", **asdict(rate)}
                    ),
                },
            )

    async def get(self, minutes: int, *, inspect: bool = False) -> Rate:
        """بازبینی خصوصی، فقط خواندنی. نرخ آن وارد حافظهٔ فروش نمی‌شود."""
        if (
            (not self.shop.production_allowed and inspect is not True)
            or type(minutes) is not int
            or not 1 <= minutes <= 1440
        ):
            raise PermissionError
        async with self._lock:
            now = time.monotonic()
            if now < self._retry:
                self.issue = "retry"
                raise ValueError("Market unavailable")
            try:
                self.issue = "swapwallet"
                cash = await self.cash.refresh_if_due(minutes)
                rate = self._rate
                if (
                    rate is not None
                    and rate.rate_at == int(cash.received_at.timestamp())
                    and 0 <= now - self._started < minutes * 60
                    and rate.rate_at
                    <= time.time()
                    < min(rate.valid_until, rate.rate_at + minutes * 60)
                ):
                    self.issue = None
                    return replace(
                        rate,
                        valid_until=min(rate.valid_until, rate.rate_at + minutes * 60),
                    )
                self._rate = None
                self._started = now
                self.issue = "omniston"
                rate = await self._observe(cash, minutes)
                if not rate.rate_at <= time.time() < rate.valid_until:
                    raise ValueError("Stale market observation")
                self.issue = None
                if inspect:
                    return rate
                await self._record(rate)
                if not rate.rate_at <= time.time() < rate.valid_until:
                    raise ValueError("Stale market observation")
                self._rate = rate
                return rate
            except Exception:  # noqa: BLE001 - خطای منبع یا پایگاه به درخواست‌کننده نمی‌رسد.
                self._rate = None
                self._retry = time.monotonic() + 60
                if not inspect:
                    await self._alert("market_rate")
                raise ValueError("Market unavailable") from None

    async def tick(self) -> None:
        async with self.shop.engine.begin() as db:
            state = await control(db)
            if (
                not self.shop.production_allowed
                or state.quarantine
                or state.mode not in {"limited", "public"}
            ):
                return
            version = await current(db, sandbox=False)
            if version.paused or not version.value:
                return
            rules = version.value
            if not any(rules.products[kind].enabled for kind in ("stars", "premium")):
                return
            stock = await inventory(db, LIVE_WALLET)
        await self.stock_alert(stock, rules)
        await self.get(rules.direct.refresh_minutes)

    async def run(self) -> None:
        while True:
            try:
                await self.tick()
            except Exception:  # noqa: BLE001 - اختلال نرخ نباید پیگیری سفارش‌های قبلی را قطع کند.
                self._rate = None
            # برای تغییر فاصله در پنل هر ۳۰ ثانیه تنظیمات را می‌خوانیم.
            delay = 30.0
            if self._rate and self._rate.valid_until >= time.time():
                delay = min(delay, max(1, self._rate.valid_until + 1 - time.time()))
            await asyncio.sleep(delay)
