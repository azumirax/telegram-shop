"""چهار پیش‌فاکتور غیرمالی برای خود حساب متصل، روی پایگاه جدا با طرح ۰۰۱۸."""

from collections.abc import Callable
from dataclasses import dataclass
from uuid import UUID, uuid5

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from app.access import _validate_user_id
from app.fragment_intents import Intents
from app.fragment_policy import PURCHASE_WALLET, current
from app.fragment_sales import Offer, _risk
from app.fragment_source import Kind, Product, account_id
from app.fragment_source.connection import Unavailable
from app.fragment_source.inspection import InvoiceReview
from app.fragment_source.service import Estimate, Quote, Service
from app.fragment_source.session import Identity
from app.shop import ConflictError
from app.ton_sales import inventory
from app.wallet import _now

_OPTIONS: tuple[tuple[Kind, int], ...] = (
    ("stars", 50),
    ("premium", 3),
    ("premium", 6),
    ("premium", 12),
)
_PREMIUM_ONCE = uuid5(PURCHASE_WALLET, "review:premium:3:once")


def review_products(username: str) -> tuple[Product, ...]:
    return tuple(Product(kind, username, amount) for kind, amount in _OPTIONS)


def _review_id(kind: Kind, amount: int, *, second_round: bool) -> UUID:
    if type(second_round) is not bool or (kind, amount) not in _OPTIONS:
        raise Unavailable("changed")
    # در این دور فقط یک قصد برای هر محصول مجاز است. تغییر نام، حساب یا
    # قیمت نباید به‌صورت ضمنی شناسه تازه و امکان ایجاد دوباره بدهد.
    prefix = "review:v2" if second_round else "review:v1"
    return uuid5(PURCHASE_WALLET, f"{prefix}:{kind}:{amount}")


def _payment(product: Product, *, second_round: bool = False) -> UUID:
    return _review_id(product.kind, product.amount, second_round=second_round)


@dataclass(frozen=True, slots=True, repr=False)
class ReviewResult:
    product: Product
    status: str
    review: InvoiceReview | None = None
    trial_toman: int | None = None

    def summary(self) -> dict[str, object]:
        """خروجی کنسول بدون نشانی، هویت، مرجع، داده پیام یا اثرهای خصوصی."""
        result: dict[str, object] = {
            "kind": self.product.kind,
            "amount": self.product.amount,
            "status": self.status,
        }
        if item := self.review:
            result.update(
                network_source="v5r1_mainnet_estimate_only"
                if item.network_from_wallet
                else "invoice",
                payment_nanoton=item.payment_nanoton,
                message_amounts_nanoton=[m.amount_nanoton for m in item.messages],
                messages_nanoton=item.messages_nanoton,
                network_fee_nanoton=item.fee_nanoton,
                fee_limit_nanoton=item.fee_limit_nanoton,
                estimated_total_nanoton=item.estimated_total_nanoton,
                maximum_total_nanoton=item.maximum_total_nanoton,
                invoice_expires=item.invoice_expires,
                review_expires=item.review_expires,
                trial_toman=self.trial_toman,
            )
        return result


async def _preview(intents: Intents, review: InvoiceReview) -> int | None:
    """محاسبه خواندنی روی کل پیام‌ها و یک هزینه شبکه، بدون ایجاد فروش یا رزرو."""
    async with intents.engine.begin() as db:
        version = await current(db, lock=True)
        stock = None if version.paused else await inventory(db, PURCHASE_WALLET)
        if (await _now(db)).timestamp() >= review.review_expires:
            raise Unavailable("expired")
        if stock is None:
            return None
        if stock.nano <= stock.held or stock.cost <= 0:
            return None
        nano = review.messages_nanoton
        try:
            offer = Offer(
                nano, review.fee_nanoton, review.fee_limit_nanoton, stock.estimate(nano)
            )
            total, _, _ = await _risk(
                db, version.active(), stock, review.product, offer
            )
        except (ConflictError, ValueError):
            # نبود ظرفیت، حاشیه سود یا مجوز خدمت، قیمت تومانی را می‌بندد.
            return None
        return total


@dataclass(frozen=True, slots=True, repr=False)
class ReviewOrders:
    service: Service
    intents: Intents
    identity: Identity
    second_round: bool = False
    premium_once: bool = False

    def __post_init__(self) -> None:
        _validate_user_id(self.intents.actor)
        _validate_user_id(self.identity.telegram_id)
        if (
            self.service.identity != self.identity
            or self.service.intents is not self.intents
            or type(self.second_round) is not bool
            or type(self.premium_once) is not bool
            or (self.second_round and self.premium_once)
        ):
            raise PermissionError

    async def _review_key(self, product: Product) -> UUID:
        if self.premium_once:
            if product != await self._saved_premium():
                raise Unavailable("changed")
            return _PREMIUM_ONCE
        original = _payment(product)
        if not self.second_round:
            return original
        # حساب، نام کاربری و محصول باید با قصد رمز‌شده دور اول منطبق باشند.
        # در نبود مرجع معتبر اجازه عبور از درخواست نامعلوم وجود ندارد.
        try:
            previous = await self.intents.prior(original, product)
        except ConflictError:
            raise Unavailable("changed") from None
        if not previous:
            raise Unavailable("unknown")
        return _payment(product, second_round=True)

    async def _bind(self, db: AsyncConnection, *, first: bool) -> None:
        # زیر قفل مشترک سیاست. ثبت و بررسی هویت پیش از هر تماس با ارائه‌دهنده.
        actor = self.intents.actor
        data = self.intents.data
        binding = f"{self.identity.telegram_id}:{self.identity.payer.address}"
        row = (
            await db.execute(
                text("""
            SELECT actor,detail->>'identity' AS identity FROM shop.fragment_audit
            WHERE order_id IS NULL AND reason='review_identity'
        """)
            )
        ).one_or_none()
        if row is None:
            if not first:
                raise Unavailable("changed")
            sealed = data.encrypt(binding, purpose="fragment-review:v1", user_id=actor)
            await db.execute(
                text("""
                    INSERT INTO shop.fragment_audit(actor,reason,detail)
                    VALUES(:actor,'review_identity',
                           jsonb_build_object('identity', CAST(:sealed AS text)))
                """),
                {"actor": actor, "sealed": sealed.hex()},
            )
        elif (
            row.actor != actor
            or data.decrypt(
                bytes.fromhex(row.identity), purpose="fragment-review:v1", user_id=actor
            )
            != binding
        ):
            raise Unavailable("changed")

    async def _exists(self, payment: UUID, *, create: bool) -> bool:
        async with self.intents.engine.begin() as db:
            version = await current(db, lock=True)
            exists = bool(
                await db.scalar(
                    text("""
                SELECT EXISTS(SELECT FROM shop.fragment_intents WHERE payment_id=:p)
            """),
                    {"p": payment},
                )
            )
            if not exists and create:
                if version.paused and version.cause != "unconfigured":
                    raise Unavailable("changed")
                if not await db.scalar(
                    text("SELECT true FROM shop.customers WHERE user_id=:actor"),
                    {"actor": self.intents.actor},
                ):
                    raise PermissionError
            if exists or create or self.second_round or self.premium_once:
                await self._bind(
                    db, first=not (exists or self.second_round or self.premium_once)
                )
            return exists

    async def _saved_premium(self) -> Product:
        """فقط سه‌ماهه همان گیرنده، پس از بررسی دو دور کامل و بدون ساخت هویت."""
        keys = tuple(
            _review_id(kind, amount, second_round=second)
            for second in (False, True)
            for kind, amount in _OPTIONS
        )
        try:
            async with self.intents.engine.begin() as db:
                await current(db, lock=True)
                await self._bind(db, first=False)
                saved = await self.intents.requested(db, keys)
                if not saved or saved != review_products(saved[0].target) * 2:
                    raise Unavailable("changed")
            for key, item in zip(keys, saved, strict=True):
                if not await self.intents.prior(key, item):
                    raise Unavailable("unknown")
        except Unavailable:
            raise
        except (ConflictError, TypeError, ValueError):
            raise Unavailable("changed") from None
        return Product("premium", saved[0].target, 3)

    async def saved_products(self) -> tuple[Product, ...]:
        """بازیابی از سوابق مالک پیش از تماس بیرونی در پایش آزمایشی."""
        if self.premium_once:
            return (await self._saved_premium(),)
        keys = tuple(
            _review_id(kind, amount, second_round=self.second_round)
            for kind, amount in _OPTIONS
        )
        try:
            async with self.intents.engine.begin() as db:
                await current(db, lock=True)
                await self._bind(db, first=False)
                products = await self.intents.requested(db, keys)
                if not products or products != review_products(products[0].target):
                    raise Unavailable("changed")
            if self.second_round:
                for product in products:
                    await self._review_key(product)
        except Unavailable:
            raise
        except (ConflictError, TypeError, ValueError):
            raise Unavailable("changed") from None
        return products

    async def lookup(self, product: Product) -> str:
        payment = await self._review_key(product)
        if not await self._exists(payment, create=False):
            return "new"
        return await self.service.lookup(payment, product)

    async def review(
        self,
        product: Product,
        *,
        price: int,
        allowed_destinations: tuple[str, ...],
        fee_limit: int,
        total_limit: int,
        estimator: Callable[[Quote], Estimate],
    ) -> ReviewResult:
        """قیمت مستقل و گیرنده خود حساب پیش از ایجاد فاکتور بررسی می‌شوند."""
        payment = await self._review_key(product)
        if (
            not isinstance(allowed_destinations, tuple)
            or not allowed_destinations
            or account_id(self.identity.payer.address)
            in {account_id(address) for address in allowed_destinations}
        ):
            raise Unavailable("changed")
        if not await self._exists(payment, create=True):
            recipient = await self.service.resolve_self(product)
            quote = Quote(
                payment,
                product,
                self.identity.telegram_id,
                recipient,
                allowed_destinations,
                price,
                fee_limit,
                total_limit,
            )
            try:
                review = await self.service.review_once(quote, estimator(quote))
            except Unavailable as exc:
                if exc.reason != "claimed":
                    raise
            else:
                return ReviewResult(
                    product, "reviewed", review, await _preview(self.intents, review)
                )
        # رقابت، دوبار کلیک و اجرای تازه فقط همان مرجع ثبت‌شده را می‌خوانند.
        return ReviewResult(product, await self.service.lookup(payment, product))
