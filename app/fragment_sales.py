"""پیشنهاد مشتری و شبیه‌ساز، کنترل سود و ظرفیت روی دفترکل مشترک."""

import base64
import json
import re
from collections.abc import Callable
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timedelta
from fractions import Fraction
from hashlib import sha256
from math import ceil
from uuid import UUID, uuid4

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from app import orders
from app.customers import CustomerAction
from app.fragment_intents import reference
from app.fragment_policy import (
    LIVE_WALLET,
    PURCHASE_WALLET,
    Policy,
    Version,
    audit,
    current,
    used,
)
from app.fragment_source import Invoice, Product, prepare_transaction, telegram_user_id
from app.orders import Order, Stage
from app.private_data import PrivateData
from app.shop import ConflictError
from app.ton_pricing import NANO, charge, check_cost
from app.ton_sales import Stock, inventory
from app.wallet import _now

RATE_SOURCE = "omniston+swapwallet"


@dataclass(frozen=True)
class Offer:
    nano: int
    fee: int
    reserve: int
    replacement: int
    rate_source: str = ""
    rate_at: int = 0
    rate_toman: str = ""

    def __post_init__(self) -> None:
        if (
            not all(
                type(v) is int and 0 <= v < 2**63
                for v in (self.nano, self.fee, self.reserve, self.replacement)
            )
            or not self.nano
            or not self.replacement
            or self.fee > self.reserve
            or self.nano + self.reserve >= 2**63
            or not isinstance(self.rate_source, str)
            or not isinstance(self.rate_toman, str)
            or type(self.rate_at) is not int
            or (
                bool(self.rate_at or self.rate_source or self.rate_toman)
                and not (
                    re.fullmatch(r"[a-z0-9+_-]{1,64}", self.rate_source)
                    and 0 < self.rate_at < 2**63
                    and re.fullmatch(r"[0-9]{1,18}(?:\.[0-9]{1,24})?", self.rate_toman)
                    and Fraction(self.rate_toman) > 0
                )
            )
        ):
            raise ValueError("Invalid estimate")

    def snapshot(self) -> dict[str, str | int]:
        # تا تصمیم‌های پیشین مالک همان اثر و فاکتور را داشته باشند.
        return {
            key: value
            for key, value in asdict(self).items()
            if self.rate_source or not key.startswith("rate_")
        }

    def replacement_cost(self, nano: int) -> Fraction:
        rate = (
            Fraction(self.rate_toman) / NANO
            if self.rate_toman
            else Fraction(self.replacement, self.nano)
        )
        return rate * nano


def simulation(product: Product, stock: Stock) -> Offer:
    """فقط نمونه برای تمرین در محیط بسته. نرخ بازار و برآورد زنجیره در این تابع وجود ندارد."""
    nano = (
        product.amount * 500_000
        if "stars" in product.kind
        else product.amount * 25_000_000 * (product.winners or 1)
    )
    fee = (len(json.dumps(asdict(product))) + len(str(nano))) * 1000
    return Offer(nano, fee, fee * 2, stock.estimate(nano))


def _invoice(
    item: Product, payment: UUID, nano: int, expires: datetime, reserve: int
) -> Invoice:
    if item.target not in (
        ("demo_channel",) if item.winners else ("demo_user", "demo_self")
    ):
        raise ValueError("Trial recipients only")
    payload = sha256(
        payment.bytes + json.dumps(asdict(item), sort_keys=True).encode()
    ).digest()
    sender = "0:" + sha256(PURCHASE_WALLET.bytes).hexdigest()
    return prepare_transaction(
        {
            "id": payment.hex,
            "transaction": {
                "from": sender,
                "network": "-239",
                "validUntil": int(expires.timestamp()),
                "messages": [
                    {
                        "address": "0:" + sha256(b"trial-receiver").hexdigest(),
                        "amount": str(nano),
                        "payload": base64.b64encode(payload).decode(),
                    }
                ],
            },
        },
        product=item,
        req_id=payment.hex,
        sender_address=sender,
        payment_nanoton=nano,
        gas_reserve_nanoton=reserve,
        now=0,
    )


@dataclass(frozen=True, repr=False)
class Recipient:
    token: str
    telegram_id: int | None
    self_purchase: bool = False

    def __post_init__(self) -> None:
        if (
            type(self.self_purchase) is not bool
            or self.telegram_id is not None
            and (
                type(self.telegram_id) is not int
                or telegram_user_id(self.telegram_id) != self.telegram_id
            )
            or not isinstance(self.token, str)
            or not 1 <= len(self.token) <= 512
            or not all(33 <= ord(c) <= 126 for c in self.token)
        ):
            raise ValueError("Invalid recipient")


@dataclass(frozen=True, repr=False)
class Proposal:
    product: Product
    recipient: Recipient
    price: Offer
    valid_until: int

    def current(self, timestamp: float, *, sandbox: bool) -> bool:
        """فقط هنگام صدور؛ انقضای نرخ به مهلت تأیید مشتری سرایت نمی‌کند."""
        if type(self.valid_until) is not int or timestamp >= self.valid_until:
            return False
        if not self.price.rate_source:
            return sandbox
        if not sandbox and self.price.rate_source != RATE_SOURCE:
            return False
        return self.price.rate_at <= timestamp and self.price.replacement == ceil(
            self.price.replacement_cost(self.price.nano)
        )


@dataclass(frozen=True)
class Sale:
    order: Order
    product: Product
    revision: int
    offer: Offer
    invoice: Invoice | None
    needs_approval: bool
    approval_blocked: bool = False
    recipient: Recipient | None = None
    sales_revision: int | None = None

    @property
    def wallet(self) -> UUID:
        return PURCHASE_WALLET if self.order.sandbox else LIVE_WALLET

    @property
    def trial_invoice(self) -> Invoice:
        if self.invoice is None or self.recipient is not None:
            raise PermissionError
        return self.invoice

    @property
    def nano(self) -> int:
        return self.offer.nano

    @property
    def fee_estimate(self) -> int:
        return self.offer.fee

    @property
    def digest(self) -> bytes:
        return sha256(
            self.order.id.bytes
            + self.order.payment_id.bytes
            + json.dumps(self.trial_invoice.raw, sort_keys=True).encode()
        ).digest()

    @property
    def decision_hash(self) -> str:
        """تعهد به سفارش، فاکتور و سقف کامل. فقط اثر آن در تایید مالک ثبت می‌شود."""
        scope = {
            "invoice": self.digest.hex(),
            "wallet": str(PURCHASE_WALLET),
            "owner": self.order.user_id,
            "revision": self.revision,
            "product": asdict(self.product),
            "offer": self.offer.snapshot(),
            "required": self.trial_invoice.required_nanoton,
            "total": self.order.total,
        }
        return sha256(
            b"fragment:decision:v1:"
            + json.dumps(scope, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()


class FeeLimitError(ValueError):
    """هزینهٔ شبکه از سقف تومانی خدمت بیشتر است."""


def _direct_price(
    rules: Policy, stock: Stock, kind: str, amount: int, offer: Offer
) -> tuple[int, dict[str, str | int]]:
    if kind not in ("stars", "premium") or stock.nano <= 0 or stock.cost <= 0:
        raise ValueError("Invalid direct quote")
    # تنها کارمزد مصرفی در هزینه وارد می‌شود. ذخیرهٔ نقدینگی فقط سقف برداشت است.
    units = offer.nano + offer.fee
    book = Fraction(stock.cost * units, stock.nano)
    replacement = offer.replacement_cost(units)
    cost = max(book, replacement)
    limit = rules.products["stars" if kind == "stars" else "premium"]
    if cost * offer.fee / units > limit.max_fee_toman:
        raise FeeLimitError("Fee limit")
    total = rules.direct.price(kind, amount, cost)
    return total, {
        "rate_source": offer.rate_source or "sandbox",
        "rate_at": offer.rate_at,
        "rate_toman": offer.rate_toman,
        "book": ceil(book),
        "replacement": ceil(replacement),
        "cost": ceil(cost),
        "cost_exact": str(cost),
    }


def direct_total(
    rules: Policy, stock: Stock, kind: str, amount: int, offer: Offer
) -> int:
    """بررسی آمادگی پیش از ورود به خرید، با همان فرمول صدور."""
    return _direct_price(rules, stock, kind, amount, offer)[0]


async def _risk(
    db: AsyncConnection,
    rules: Policy,
    stock: Stock,
    item: Product,
    offer: Offer,
    sale: Sale | None = None,
    *,
    wallet: UUID = PURCHASE_WALLET,
    customer: bool = False,
) -> tuple[int, bool, dict[str, str | int] | None]:
    limits = rules.limits(item)
    if not customer and (
        not limits.quote_seconds or "drift_bps" not in rules.model_fields_set
    ):
        raise ConflictError
    amount = offer.nano + offer.reserve
    extra = amount
    if sale:
        initial = sale.offer
        amount = initial.nano + initial.reserve
        extra = amount if sale.order.state == Stage.QUOTED else 0
        if not customer and (
            offer.nano != initial.nano
            or offer.reserve > initial.reserve
            or abs(offer.replacement - initial.replacement) * 10000
            > initial.replacement * rules.drift_bps
        ):
            raise ConflictError
    if (
        stock.nano - stock.held - extra < (rules.direct.reserve_nano if customer else 0)
        or (customer and amount > rules.auto_nano)
        or amount > rules.order_nano
    ):
        raise ConflictError
    alert = customer and stock.nano - stock.held - extra <= rules.direct.low_nano
    for name, value in (await used(db, wallet=wallet)).items():
        cap = getattr(rules, name)
        if value + extra > cap:
            raise ConflictError
        alert |= (value + extra) * 10000 >= cap * rules.warn_bps
    if customer:
        if sale:
            # پس از صدور، هیچ استعلام یا ارزیابی تجاری مجددی انجام نمی‌شود.
            return sale.order.total, alert, None
        total, pricing = _direct_price(rules, stock, item.kind, item.amount, offer)
        return total, alert, pricing
    # مسیر تمرینی قدیمی و بسته‌های قرعه‌کشی تابع همان سیاست پیشین‌اند.
    cost = max(stock.estimate(offer.nano), offer.replacement)
    fee = stock.estimate(offer.fee)
    total = sale.order.total if sale else charge(Fraction(cost + fee), limits)
    check_cost(total, cost, fee, limits)
    return total, alert, None


@dataclass(frozen=True)
class Sales:
    data: PrivateData
    price: Callable[[Product, Stock], Offer] = simulation
    customer_owner: int = 0
    sandbox: bool = True

    @property
    def wallet(self) -> UUID:
        return PURCHASE_WALLET if self.sandbox else LIVE_WALLET

    def authorize(self, action: CustomerAction) -> None:
        profile = action.profile
        if action.scope:
            action.scope.require(self.sandbox)
        if self.customer_owner:
            if not action.scope or profile.trial != self.sandbox:
                raise PermissionError
        elif not profile.trial or not self.sandbox:
            raise PermissionError

    async def preview(self, action: CustomerAction, product: Product) -> int:
        if self.customer_owner or not action.profile.trial:
            raise PermissionError
        rules = (await current(action.db)).active()
        stock = await inventory(action.db, PURCHASE_WALLET)
        if stock.nano <= stock.held:
            raise ConflictError
        total, _, _ = await _risk(
            action.db, rules, stock, product, self.price(product, stock)
        )
        return total

    async def issue(
        self,
        action: CustomerAction,
        key: UUID,
        product: Product,
        *,
        proposal: Proposal | None = None,
    ) -> Sale:
        self.authorize(action)
        if bool(self.customer_owner) != (proposal is not None) or (
            proposal and (proposal.product != product or product.winners is not None)
        ):
            raise PermissionError
        if (
            proposal
            and proposal.recipient.self_purchase
            and proposal.recipient.telegram_id not in (None, action.profile.user_id)
        ):
            raise PermissionError
        db = action.db
        if await db.scalar(
            text("SELECT EXISTS(SELECT FROM shop.orders WHERE id=:id)"), {"id": key}
        ):
            prior = await self.read(action, key)
            if prior.product != product:
                raise ConflictError
            return prior
        version = await current(db, lock=True, sandbox=self.sandbox)
        rules = version.active()
        stock = await inventory(db, self.wallet)
        if stock.nano <= stock.held:
            raise ConflictError
        estimate = proposal.price if proposal else self.price(product, stock)
        total, _, pricing = await _risk(
            db,
            rules,
            stock,
            product,
            estimate,
            wallet=self.wallet,
            customer=proposal is not None,
        )
        now = await _now(db)
        if proposal and (
            not proposal.current(now.timestamp(), sandbox=self.sandbox)
            or (
                estimate.rate_at
                and now.timestamp()
                >= estimate.rate_at + rules.direct.refresh_minutes * 60
            )
        ):
            raise ConflictError

        if proposal:
            expires = now + timedelta(seconds=60)
        else:
            # فقط فاکتور قدیمی تمرین، اعتبار بر حسب ثانیهٔ کامل دارد.
            expires = now.replace(microsecond=0) + timedelta(
                seconds=version.active().limits(product).quote_seconds
            )
        payment = uuid4()
        invoice = (
            None
            if proposal
            else _invoice(product, payment, estimate.nano, expires, estimate.reserve)
        )
        order = await orders.create_order(
            action,
            key,
            "fragment_" + product.kind,
            total,
            now,
            expires,
            sandbox=self.sandbox,
            payment_id=payment,
            pricing=pricing,
        )
        scope_revision = action.scope.revision if proposal and action.scope else None
        data = self.data.encrypt(
            json.dumps(
                {
                    "product": asdict(product),
                    "invoice": invoice.raw if invoice else None,
                    **(
                        {
                            "recipient": asdict(proposal.recipient),
                            "sales_revision": scope_revision,
                            "sandbox": self.sandbox,
                            "expires": expires.isoformat(),
                            "created": now.isoformat(),
                            "pricing": pricing,
                            "payment": payment.hex,
                            "unit": "toman",
                        }
                        if proposal
                        else {}
                    ),
                    "price": estimate.snapshot(),
                    "revision": version.revision,
                    "total": total,
                }
            ),
            purpose=f"fragment:{key}",
            user_id=order.user_id,
        )
        await db.execute(
            text("""
        INSERT INTO shop.fragment_sales(order_id,sandbox,wallet,revision,invoice,reference,recipient,amount,winners,nano,fee_reserve,fee_estimate,replacement,sales_revision)
        VALUES(:id,:sandbox,:wallet,:rev,:invoice,:ref,:recipient,:amount,:winners,:nano,:reserve,:fee,:replacement,:scope_revision)
        """),
            dict(
                id=key,
                wallet=self.wallet,
                sandbox=self.sandbox,
                scope_revision=scope_revision,
                rev=version.revision,
                invoice=data,
                ref=reference(payment.hex),
                recipient="customer" if proposal else product.target,
                amount=product.amount,
                winners=product.winners,
                **estimate.snapshot(),
            ),
        )
        return await self.read(action, key)

    async def read(self, action: CustomerAction, key: UUID) -> Sale:
        order = await orders.get_order(action, key)
        row = (
            await action.db.execute(
                text("""
            SELECT s.*,p.value,a.id IS NOT NULL AS approved,a.actor AS approver,
                   a.detail->>'decision' AS decision
            FROM shop.fragment_sales s JOIN shop.fragment_policy p USING(revision)
            LEFT JOIN shop.fragment_audit a ON a.order_id=s.order_id AND a.reason='approved'
            WHERE s.order_id=:id AND s.wallet=:wallet
        """),
                {"id": key, "wallet": self.wallet},
            )
        ).one_or_none()
        if not row or order.sandbox != self.sandbox:
            raise PermissionError
        data = json.loads(
            self.data.decrypt(
                row.invoice, purpose=f"fragment:{key}", user_id=order.user_id
            )
        )
        item = Product(**data["product"])
        customer = row.recipient == "customer"
        if customer != bool(self.customer_owner):
            raise PermissionError
        recipient = None
        if customer:
            recipient = Recipient(**data["recipient"])
            if (
                item.winners is not None
                or data["unit"] != "toman"
                or data.get("sandbox", True) is not self.sandbox
                or data.get("sales_revision") != row.sales_revision
                or data["payment"] != order.payment_id.hex
                or (
                    data["created"] != order.created_at.isoformat()
                    or data["expires"] != order.expires_at.isoformat()
                    or order.expires_at != order.created_at + timedelta(seconds=60)
                    if "pricing" in data
                    else order.expires_at.timestamp() != data["expires"]
                )
            ):
                raise ValueError("Customer terms mismatch")
        expected = (
            None
            if customer
            else _invoice(
                item, order.payment_id, row.nano, order.expires_at, row.fee_reserve
            )
        )
        offer = Offer(**data["price"])
        policy = Policy.model_validate(row.value)
        deadline = order.created_at + timedelta(
            seconds=60
            if customer and "pricing" in data
            else policy.limits(item).quote_seconds
        )
        if (
            (not customer and item.target != row.recipient)
            or data["invoice"] != (expected.raw if expected else None)
            or (offer.nano, offer.fee, offer.reserve, offer.replacement)
            != (row.nano, row.fee_estimate, row.fee_reserve, row.replacement)
            or data["revision"] != row.revision
            or data["total"] != order.total
            or (item.amount, item.winners) != (row.amount, row.winners)
            or order.service != "fragment_" + item.kind
            or row.reference != reference(order.payment_id.hex)
            # ردیف‌های قبلی با دقت میکروثانیه همچنان قابل پیگیری هستند.
            or order.expires_at > deadline
            or (
                not customer
                and order.expires_at not in (deadline, deadline.replace(microsecond=0))
            )
        ):
            raise ValueError("Invoice mismatch")
        sale = Sale(
            order,
            item,
            row.revision,
            offer,
            expected,
            expected is not None
            and order.state == Stage.RESERVED
            and expected.required_nanoton > policy.auto_nano,
            recipient=recipient,
            sales_revision=row.sales_revision,
        )
        if not sale.needs_approval or not row.approved:
            return sale
        # تصمیم ثبت‌شده تغییرناپذیر است. رزرو قدیمی تا انقضا امکان اقدام تازه ندارد.
        if row.approver != order.user_id or row.decision != sale.decision_hash:
            return replace(sale, approval_blocked=True)
        return replace(sale, needs_approval=False)

    async def recheck(
        self,
        db: AsyncConnection,
        version: Version,
        sale: Sale,
    ) -> tuple[Offer, bool]:
        rules = version.active()
        if version.sandbox != self.sandbox or not await version.accepts(
            db, sale.revision, sale.product.kind, customer=sale.recipient is not None
        ):
            raise ConflictError
        stock = await inventory(db, self.wallet)
        fresh = sale.offer if sale.recipient else self.price(sale.product, stock)
        _, warn, _ = await _risk(
            db,
            rules,
            stock,
            sale.product,
            fresh,
            sale,
            wallet=self.wallet,
            customer=sale.recipient is not None,
        )
        return fresh, warn

    async def confirm(
        self,
        action: CustomerAction,
        key: UUID,
        *,
        username: str | None = None,
        verified: Sale | None = None,
    ) -> Stage:
        self.authorize(action)
        # نمایش قیمت اجازهٔ خرج نیست. هویت در تراکنش برداشت دوباره خوانده شده است.
        if not action.profile.eligible:
            raise PermissionError
        sale = await self.read(action, key)
        if sale.order.state != Stage.QUOTED:
            return sale.order.state
        db = action.db
        if sale.recipient and (
            not action.scope or action.scope.revision != sale.sales_revision
        ):
            raise ConflictError
        version = await current(db, lock=True, sandbox=self.sandbox)
        now = await _now(db)
        if orders.quote_time(action, sale.order, now) >= sale.order.expires_at:
            return await orders.expire(action, sale.order)
        if sale.recipient and (
            sale != verified
            or (
                sale.recipient.self_purchase
                and (not username or username.lower() != sale.product.target.lower())
            )
        ):
            raise ConflictError
        if sale.invoice and int(now.timestamp()) >= sale.invoice.valid_until:
            raise ConflictError
        _, warn = await self.recheck(db, version, sale)
        state = await orders.reserve(action, sale.order)
        if state == Stage.RESERVED:
            if (
                sale.invoice
                and sale.invoice.required_nanoton > version.active().auto_nano
            ):
                await audit(db, sale.order.user_id, key, "wait", alert=True)
            if warn:
                await audit(
                    db,
                    self.customer_owner or sale.order.user_id,
                    key,
                    "limit",
                    alert=True,
                )
        return state
