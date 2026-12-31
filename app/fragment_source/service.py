"""اتصال یک فرایند مستقل به نشست و بررسی فاکتور. بدون مسیر پرداخت."""

import asyncio
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from uuid import UUID

from app.fragment_source import Invoice, Product
from app.fragment_source.client import IntentStore, ReviewError, UnsignedClient
from app.fragment_source.connection import Unavailable
from app.fragment_source.inspection import (
    FeeEstimate,
    InvoiceExpectation,
    InvoiceReview,
    estimate_scope,
    inspect_invoice,
    invoice_digest,
)
from app.fragment_source.monitor import Monitor
from app.fragment_source.prices import quantity_price
from app.fragment_source.session import Identity, ServerSession
from app.fragment_source.vault import Vault


@dataclass(frozen=True, slots=True, repr=False)
class Quote:
    payment: UUID
    product: Product
    telegram_id: int | None
    recipient: str
    allowed_destinations: tuple[str, ...]
    price: int
    fee_limit: int
    total_limit: int


type Estimate = Callable[[Invoice, bytes], Awaitable[FeeEstimate]]


class Service:
    """شناسه پرداخت و قیمت مستقل از موتور سفارش و سیاست موجود می‌آیند."""

    def __init__(
        self,
        session: ServerSession,
        intents: IntentStore,
        *,
        clock: Callable[[], float] = time.time,
        recheck_price: bool = False,
        unsigned_mainnet_estimator: type[object] | None = None,
    ) -> None:
        self._session = session
        self._intents = intents
        self._clock = clock
        self._recheck_price = recheck_price
        self._unsigned_mainnet_estimator = unsigned_mainnet_estimator
        self._client = UnsignedClient(
            session, intents, session.payer, connection=session.connection, clock=clock
        )

    @property
    def session(self) -> ServerSession:
        return self._session

    @property
    def identity(self) -> Identity:
        return self._session.identity

    @property
    def intents(self) -> IntentStore:
        return self._intents

    async def resolve_self(self, product: Product) -> str:
        return await self._client.resolve_self(product, self.identity.telegram_id)

    async def _stars_price_locked(self, amount: int) -> int:
        data = await self._client._call(
            "/stars/buy", "updateStarsPrices", stars="0", quantity=amount
        )
        try:
            return quantity_price(data, amount)
        except Unavailable:
            raise Unavailable("price_changed") from None

    async def probe_price(self, kind: str, amount: int) -> int:
        """قیمت یک گزینهٔ مجاز، بدون جست‌وجوی گیرنده یا ایجاد قصد خرید."""
        if (
            getattr(self._intents, "customer_orders", False) is not True
            or type(amount) is not int
        ):
            raise Unavailable("changed")
        async with self._session.connection.operation():
            if kind == "stars" and 50 <= amount <= 10_000_000:
                return await self._stars_price_locked(amount)
            if kind == "premium" and amount in (3, 6, 12):
                return await self._session._option_locked(kind, amount, customer=True)
            raise Unavailable("price_changed")

    async def customer_price_locked(self, product: Product) -> int:
        if product.kind == "stars":
            return await self._stars_price_locked(product.amount)
        if product.kind != "premium":
            raise Unavailable("changed")
        return await self._session._price_locked(product, customer=True)

    async def resolve_customer(self, product: Product) -> tuple[str, int | None]:
        if getattr(self._intents, "customer_orders", False) is not True:
            raise Unavailable("changed")
        return await self._client.resolve_customer(product)

    async def customer_quote(self, product: Product) -> tuple[str, int | None, int]:
        token, target = await self.resolve_customer(product)
        async with self._session.connection.operation():
            return token, target, await self.customer_price_locked(product)

    async def prepare_once(
        self, item: Quote, *, customer: bool = False
    ) -> tuple[Invoice, InvoiceExpectation]:
        """دریافت یک بار با همان مرجع پایدار، پیش از کنترل مستقل شبکه و هزینه."""
        if (
            type(customer) is not bool
            or (
                customer
                and getattr(self._intents, "customer_orders", False) is not True
            )
            or item.product.kind not in {"stars", "premium"}
            or not customer
            and item.product.kind == "stars"
            and item.product.amount != 50
            or not (
                customer
                and item.telegram_id is None
                or type(item.telegram_id) is int
                and item.telegram_id > 0
            )
            or not item.allowed_destinations
            or not item.recipient
            or any(
                type(n) is not int or not 0 < n < 2**63
                for n in (item.price, item.fee_limit, item.total_limit)
            )
            or item.price + item.fee_limit > item.total_limit
        ):
            raise Unavailable("changed")
        invoice = await self._client.prepare_once(
            item.payment,
            item.product,
            recipient=item.recipient,
            telegram_id=item.telegram_id,
            expected_price=item.price,
            # مبلغِ init و پیام باید مطابق اصلِ ثابت سفارش باشد.
            recheck_price=self._session._price_locked
            if not customer and self._recheck_price
            else None,
        )
        saved = await self._intents.prior(item.payment, item.product)
        if not saved or invoice.req_id != saved:
            raise Unavailable("unknown")
        expected = InvoiceExpectation(
            item.payment,
            item.product,
            item.telegram_id,
            item.recipient,
            saved,
            self._session.payer.address,
            item.allowed_destinations,
            item.price,
            item.fee_limit,
            item.total_limit,
            customer_token=customer and item.telegram_id is None,
        )
        return invoice, expected

    async def review_once(self, item: Quote, estimate: Estimate) -> InvoiceReview:
        invoice, expected = await self.prepare_once(item)
        # فقط پیاده‌سازی مشخص‌شده در پایش خصوصی می‌تواند شاهد مستقل شبکه بسازد.
        tx = invoice.raw["transaction"]
        unsigned_mainnet = (
            type(estimate) is self._unsigned_mainnet_estimator
            and isinstance(tx, dict)
            and "network" not in tx
        )
        digest = (
            estimate_scope(invoice, expected)
            if unsigned_mainnet
            else invoice_digest(invoice, expected)
        )
        if self._clock() >= invoice.valid_until:
            raise Unavailable("expired")
        self._session.connection.check()
        try:
            async with asyncio.timeout(self._session.connection.timeout):
                fees = await estimate(invoice, digest)
        except TimeoutError:
            raise ReviewError("estimate", "timeout", "unknown") from None
        except ReviewError as exc:
            if exc.reason == "unknown" and exc.code in {
                "estimate_message_count",
                "estimate_message_state_init",
                "estimate_message_payload",
                "estimate_message_size",
                "estimate_message_amount",
                "estimate_message_destination",
                "estimate_message_boc",
                "estimate_message_exotic",
                "estimate_message_alignment",
                "estimate_message_branch",
                "estimate_message_depth",
                "estimate_message_split",
                "estimate_message_container",
                "estimate_message_opcode",
                "estimate_message_title",
                "estimate_message_separator",
                "estimate_message_reference",
                "estimate_message_encoding",
                "estimate_wallet",
                "estimate_rpc",
                "estimate_fee",
            }:
                raise
            raise Unavailable("unknown") from None
        except Unavailable as exc:
            if exc.reason == "expired":
                raise ReviewError("estimate", "clock", "unknown") from None
            raise Unavailable("unknown") from None
        except Exception:  # noqa: BLE001 - هیچ داده خامی از شبیه‌ساز خارج نشود
            raise Unavailable("unknown") from None
        self._session.connection.check()
        return inspect_invoice(
            invoice,
            expected,
            fees,
            now=int(self._clock()),
            unsigned_mainnet=unsigned_mainnet,
        )

    async def lookup(self, payment: UUID, product: Product) -> str:
        return await self._client.lookup(payment, product)


@asynccontextmanager
async def supervise(monitor: Monitor, intents: IntentStore) -> AsyncIterator[Service]:
    """کنترل تک‌نویسنده، بازیابی پیش از پذیرش درخواست و توقف ناظر در خروج."""
    session = monitor.session
    vault = session.storage
    if not isinstance(vault, Vault):
        raise Unavailable("session")
    async with vault.writer():
        stop = asyncio.Event()
        try:
            await monitor.tick()
        except BaseException:
            await session.close()
            raise
        async with asyncio.TaskGroup() as group:
            group.create_task(monitor.run(stop, initial_delay=True))
            try:
                yield Service(session, intents)
            finally:
                stop.set()
