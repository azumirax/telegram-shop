"""پیشنهاد مشتری و شبیه‌ساز، کنترل سود و ظرفیت روی دفترکل مشترک."""

import base64
import json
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
    Limits,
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
from app.ton_pricing import charge, check_cost
from app.ton_sales import Stock, inventory
from app.wallet import _now


@dataclass(frozen=True)
class Offer:
    nano: int
    fee: int
    reserve: int
    replacement: int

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
        ):
            raise ValueError("Invalid estimate")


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
    observed_until: int | None = None

    def current(self, timestamp: float, *, sandbox: bool) -> bool:
        return (
            type(self.valid_until) is int
            and timestamp < self.valid_until
            and (
                (sandbox and self.observed_until is None)
                or (
                    type(self.observed_until) is int
                    and timestamp
                    < self.observed_until
                    <= min(self.valid_until, timestamp + 5)
                )
            )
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
            "offer": asdict(self.offer),
            "required": self.trial_invoice.required_nanoton,
            "total": self.order.total,
        }
        return sha256(
            b"fragment:decision:v1:"
            + json.dumps(scope, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()


def offer_total(
    limits: Limits,
    stock: Stock,
    offer: Offer,
    *,
    wallet: UUID,
    locked: int | None = None,
) -> int:
    cost = max(stock.estimate(offer.nano), offer.replacement)
    # ذخیره نقدینگی از هزینه جداست. سقف و سود در هر برآورد تازه کنترل می‌شوند.
    fee = stock.estimate(offer.fee)
    if wallet == LIVE_WALLET:
        # سهم هزینهٔ جایگزینی کارمزد از پیشنهاد همان حجم با گرد کردن به بالا.
        fee = max(fee, ceil(Fraction(offer.replacement * offer.fee, offer.nano)))
    total = locked if locked is not None else charge(Fraction(cost + fee), limits)
    check_cost(total, cost, fee, limits)
    return total


async def _risk(
    db: AsyncConnection,
    rules: Policy,
    stock: Stock,
    item: Product,
    offer: Offer,
    sale: Sale | None = None,
    *,
    wallet: UUID = PURCHASE_WALLET,
) -> tuple[int, bool]:
    limits = rules.limits(item)
    amount = offer.nano + offer.reserve
    extra = amount
    if sale:
        initial = sale.offer
        amount = initial.nano + initial.reserve
        extra = amount if sale.order.state == Stage.QUOTED else 0
        if (
            offer.nano != initial.nano
            or offer.reserve > initial.reserve
            or abs(offer.replacement - initial.replacement) * 10000
            > initial.replacement * rules.drift_bps
        ):
            raise ConflictError
    if (
        stock.available(0) < extra
        or stock.held > stock.nano
        or amount > rules.order_nano
    ):
        raise ConflictError
    alert = False
    for name, value in (await used(db, wallet=wallet)).items():
        cap = getattr(rules, name)
        if value + extra > cap:
            raise ConflictError
        alert |= (value + extra) * 10000 >= cap * rules.warn_bps
    total = offer_total(
        limits, stock, offer, wallet=wallet, locked=sale.order.total if sale else None
    )
    return total, alert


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
        total, _ = await _risk(
            action.db, rules, stock, product, self.price(product, stock)
        )
        return total

    async def assess(
        self, db: AsyncConnection, product: Product, proposal: Proposal | None
    ) -> tuple[Version, Offer, int]:
        """برآورد مشترک صدور قیمت و کنترل تأمین قبل از شارژ مرتبط، بدون ثبت سفارش."""
        if self.customer_owner and (not proposal or proposal.product != product):
            raise PermissionError
        version = await current(db, lock=True, sandbox=self.sandbox)
        rules = version.active()
        stock = await inventory(db, self.wallet)
        if stock.nano <= stock.held:
            raise ConflictError
        estimate = proposal.price if proposal else self.price(product, stock)
        total, _ = await _risk(db, rules, stock, product, estimate, wallet=self.wallet)
        if proposal and (
            estimate.nano + estimate.reserve > rules.auto_nano
            or not proposal.current((await _now(db)).timestamp(), sandbox=self.sandbox)
        ):
            raise ConflictError
        return version, estimate, total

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
        version, estimate, total = await self.assess(db, product, proposal)
        rules = version.active()
        now = await _now(db)
        # اعتبار تراکنش بر حسب ثانیه کامل است. رزرو در کسری از ثانیه
        # پس از آن باعث رد سفارش تاییدشده در صف می‌شد.
        expires = now.replace(microsecond=0) + timedelta(
            seconds=rules.limits(product).quote_seconds
        )
        payment = uuid4()
        if proposal:
            expires = min(
                expires, datetime.fromtimestamp(proposal.valid_until, now.tzinfo)
            )
            if expires <= now:
                raise ConflictError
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
                            "expires": int(expires.timestamp()),
                            "payment": payment.hex,
                            "unit": "toman",
                        }
                        if proposal
                        else {}
                    ),
                    "price": asdict(estimate),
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
                **asdict(estimate),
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
                or order.expires_at.timestamp() != data["expires"]
            ):
                raise ValueError("Customer terms mismatch")
        expected = (
            None
            if customer
            else _invoice(
                item, order.payment_id, row.nano, order.expires_at, row.fee_reserve
            )
        )
        offer = Offer(row.nano, row.fee_estimate, row.fee_reserve, row.replacement)
        policy = Policy.model_validate(row.value)
        deadline = order.created_at + timedelta(
            seconds=policy.limits(item).quote_seconds
        )
        if (
            (not customer and item.target != row.recipient)
            or data["invoice"] != (expected.raw if expected else None)
            or data["price"] != asdict(offer)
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
        *,
        updated: Offer | None = None,
    ) -> tuple[Offer, bool]:
        rules = version.active()
        if version.sandbox != self.sandbox or not await version.accepts(
            db, sale.revision, sale.product.kind
        ):
            raise ConflictError
        stock = await inventory(db, self.wallet)
        if sale.recipient:
            if sale.nano + sale.offer.reserve > rules.auto_nano:
                raise ConflictError
            fresh = updated or sale.offer
        else:
            fresh = self.price(sale.product, stock)
        _, warn = await _risk(
            db, rules, stock, sale.product, fresh, sale, wallet=self.wallet
        )
        return fresh, warn

    async def confirm(
        self, action: CustomerAction, key: UUID, *, proposal: Proposal | None = None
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
        if now >= sale.order.expires_at:
            return await orders.expire(action, sale.order)
        if sale.recipient and (
            not proposal
            or proposal.product != sale.product
            or proposal.recipient != sale.recipient
            or (self.sandbox and proposal.price != sale.offer)
            or not proposal.current(now.timestamp(), sandbox=self.sandbox)
        ):
            raise ConflictError
        if sale.invoice and int(now.timestamp()) >= sale.invoice.valid_until:
            raise ConflictError
        _, warn = await self.recheck(
            db, version, sale, updated=proposal.price if proposal else None
        )
        if proposal and not proposal.current(
            (await _now(db)).timestamp(), sandbox=self.sandbox
        ):
            raise ConflictError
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
