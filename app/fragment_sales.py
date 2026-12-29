"""فاکتور محلی، کنترل سود و رزرو اتمی روی دفترکل مشترک. هیچ آدرس واقعی پذیرفته نمی‌شود."""

import base64
import json
from collections.abc import Callable
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timedelta
from fractions import Fraction
from hashlib import sha256
from uuid import UUID, uuid4

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from app import orders
from app.customers import CustomerAction
from app.fragment_intents import reference
from app.fragment_policy import PURCHASE_WALLET, Policy, Version, audit, current, used
from app.fragment_source import Invoice, Product, prepare_transaction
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


@dataclass(frozen=True)
class Sale:
    order: Order
    product: Product
    revision: int
    offer: Offer
    invoice: Invoice
    needs_approval: bool
    approval_blocked: bool = False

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
            + json.dumps(self.invoice.raw, sort_keys=True).encode()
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
            "required": self.invoice.required_nanoton,
            "total": self.order.total,
        }
        return sha256(
            b"fragment:decision:v1:"
            + json.dumps(scope, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()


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
    cost = max(stock.estimate(offer.nano), offer.replacement)
    # ذخیره نقدینگی از هزینه جداست. سقف و سود در هر برآورد تازه کنترل می‌شوند.
    fee = stock.estimate(offer.fee)
    total = sale.order.total if sale else charge(Fraction(cost + fee), limits)
    check_cost(total, cost, fee, limits)
    return total, alert


@dataclass(frozen=True)
class Sales:
    data: PrivateData
    price: Callable[[Product, Stock], Offer] = simulation

    async def preview(self, action: CustomerAction, product: Product) -> int:
        if not action.profile.trial:
            raise PermissionError
        rules = (await current(action.db)).active()
        stock = await inventory(action.db, PURCHASE_WALLET)
        if stock.nano <= stock.held:
            raise ConflictError
        total, _ = await _risk(
            action.db, rules, stock, product, self.price(product, stock)
        )
        return total

    async def issue(self, action: CustomerAction, key: UUID, product: Product) -> Sale:
        if not action.profile.trial:
            raise PermissionError
        db = action.db
        if await db.scalar(
            text("SELECT EXISTS(SELECT FROM shop.orders WHERE id=:id)"), {"id": key}
        ):
            prior = await self.read(action, key)
            if prior.product != product:
                raise ConflictError
            return prior
        version = await current(db, lock=True)
        rules = version.active()
        stock = await inventory(db, PURCHASE_WALLET)
        if stock.nano <= stock.held:
            raise ConflictError
        estimate = self.price(product, stock)
        total, _ = await _risk(db, rules, stock, product, estimate)
        now = await _now(db)
        # اعتبار تراکنش بر حسب ثانیه کامل است. رزرو در کسری از ثانیه
        # پس از آن باعث رد سفارش تاییدشده در صف می‌شد.
        expires = now.replace(microsecond=0) + timedelta(
            seconds=rules.limits(product).quote_seconds
        )
        payment = uuid4()
        invoice = _invoice(product, payment, estimate.nano, expires, estimate.reserve)
        order = await orders.create_order(
            action,
            key,
            "fragment_" + product.kind,
            total,
            now,
            expires,
            sandbox=True,
            payment_id=payment,
        )
        data = self.data.encrypt(
            json.dumps(
                {
                    "product": asdict(product),
                    "invoice": invoice.raw,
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
        INSERT INTO shop.fragment_sales(order_id,sandbox,wallet,revision,invoice,reference,recipient,amount,winners,nano,fee_reserve,fee_estimate,replacement)
        VALUES(:id,true,:wallet,:rev,:invoice,:ref,:recipient,:amount,:winners,:nano,:reserve,:fee,:replacement)
        """),
            dict(
                id=key,
                wallet=PURCHASE_WALLET,
                rev=version.revision,
                invoice=data,
                ref=reference(invoice.req_id),
                recipient=product.target,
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
                {"id": key, "wallet": PURCHASE_WALLET},
            )
        ).one_or_none()
        if not row or not order.sandbox:
            raise PermissionError
        data = json.loads(
            self.data.decrypt(
                row.invoice, purpose=f"fragment:{key}", user_id=order.user_id
            )
        )
        item = Product(**data["product"])
        expected = _invoice(
            item, order.payment_id, row.nano, order.expires_at, row.fee_reserve
        )
        offer = Offer(row.nano, row.fee_estimate, row.fee_reserve, row.replacement)
        policy = Policy.model_validate(row.value)
        deadline = order.created_at + timedelta(
            seconds=policy.limits(item).quote_seconds
        )
        if (
            item.target != row.recipient
            or data["invoice"] != expected.raw
            or data["price"] != asdict(offer)
            or data["revision"] != row.revision
            or data["total"] != order.total
            or (item.amount, item.winners) != (row.amount, row.winners)
            or order.service != "fragment_" + item.kind
            or row.reference != reference(expected.req_id)
            # ردیف‌های قبلی با دقت میکروثانیه همچنان قابل پیگیری هستند.
            or order.expires_at not in (deadline, deadline.replace(microsecond=0))
        ):
            raise ValueError("Invoice mismatch")
        sale = Sale(
            order,
            item,
            row.revision,
            offer,
            expected,
            order.state == Stage.RESERVED
            and expected.required_nanoton > policy.auto_nano,
        )
        if not sale.needs_approval or not row.approved:
            return sale
        # تصمیم ثبت‌شده تغییرناپذیر است. رزرو قدیمی تا انقضا امکان اقدام تازه ندارد.
        if row.approver != order.user_id or row.decision != sale.decision_hash:
            return replace(sale, approval_blocked=True)
        return replace(sale, needs_approval=False)

    async def recheck(
        self, db: AsyncConnection, version: Version, sale: Sale
    ) -> tuple[Offer, bool]:
        rules = version.active()
        if not await version.accepts(db, sale.revision, sale.product.kind):
            raise ConflictError
        stock = await inventory(db, PURCHASE_WALLET)
        fresh = self.price(sale.product, stock)
        _, warn = await _risk(db, rules, stock, sale.product, fresh, sale)
        return fresh, warn

    async def confirm(self, action: CustomerAction, key: UUID) -> Stage:
        if not action.profile.trial:
            raise PermissionError
        sale = await self.read(action, key)
        if sale.order.state != Stage.QUOTED:
            return sale.order.state
        db = action.db
        version = await current(db, lock=True)
        now = await _now(db)
        if now >= sale.order.expires_at:
            return await orders.expire(action, sale.order)
        if int(now.timestamp()) >= sale.invoice.valid_until:
            raise ConflictError
        _, warn = await self.recheck(db, version, sale)
        state = await orders.reserve(action, sale.order)
        if state == Stage.RESERVED:
            if sale.invoice.required_nanoton > version.active().auto_nano:
                await audit(db, sale.order.user_id, key, "wait", alert=True)
            if warn:
                await audit(db, sale.order.user_id, key, "limit", alert=True)
        return state
