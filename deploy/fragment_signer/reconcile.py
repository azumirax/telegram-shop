"""تطبیق دو شاهد ساختگی مستقل در پایگاه آزمون. ورودی عمومی یا دسترسی شبکه ندارد."""

from dataclasses import dataclass
from hashlib import sha256
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from app.fragment_dispatch import review_once, settle_trial
from app.fragment_policy import audit, current, fault
from app.fragment_sales import Sale
from app.fragment_source import Product
from app.orders import Stage

from . import Claim
from .order_store import OrderStore, demo_target


@dataclass(frozen=True, repr=False)
class ChainResult:
    payment: UUID
    transaction: bytes
    signed_digest: bytes
    sender_hash: bytes
    seqno: int
    invoice_hash: bytes
    amounts: tuple[int, ...]
    fee: int
    network: int
    finalized: bool
    bounced: bool

    def matches(self, sale: Sale, claim: Claim) -> bool:
        return (
            self.payment == claim.payment
            and type(self.signed_digest) is bytes
            and self.signed_digest == claim.digest
            and self.sender_hash == claim.wallet
            and type(self.seqno) is int
            and self.seqno == claim.seqno
            and self.invoice_hash == claim.invoice_hash
            and self.amounts == tuple(m.amount for m in sale.trial_invoice.messages)
            and all(type(n) is int for n in self.amounts)
            and type(self.fee) is int
            and 0 <= self.fee <= sale.offer.reserve
            and type(self.network) is int
            and self.network == -3
            and self.finalized is True
            and self.bounced is False
        )


@dataclass(frozen=True, repr=False)
class ProductResult:
    payment: UUID
    reference: str
    product: Product
    recipient_id: int
    receipt: bytes
    # برای بسته، receipt اثر شناسه بسته پیش‌پرداخت همان کانال است.
    prepaid: bool
    delivered: bool

    def matches(self, sale: Sale) -> bool:
        return (
            self.payment == sale.order.payment_id
            and self.reference == sale.trial_invoice.req_id
            and self.product == sale.product
            and type(self.recipient_id) is int
            and self.recipient_id == demo_target(sale)
            and self.prepaid is (sale.product.winners is not None)
            and self.delivered is True
        )


async def _remember(
    db: AsyncConnection, sale: Sale, claim: Claim, result: ChainResult | ProductResult
) -> bool:
    if isinstance(result, ChainResult):
        reason = "offline_chain"
        evidence = result.transaction
        if not result.matches(sale, claim):
            return False
    else:
        reason = "offline_product"
        evidence = result.receipt
        if not result.matches(sale):
            return False
    if (
        type(evidence) is not bytes
        or len(evidence) != 32
        or not any(evidence)
        or evidence in (claim.digest, claim.invoice_hash, sale.digest, claim.reference)
    ):
        return False
    key = sale.order.id
    detail: dict[str, object] = {
        "attempt": str(claim.attempt),
        "proof": evidence.hex(),
    }
    if isinstance(result, ChainResult):
        detail["fee"] = result.fee
        detail["signed_digest"] = result.signed_digest.hex()
    # قفل مشترک سیاست پیش از خواندن گرفته شده است. مدرک بین دو سفارش یا دو نقش مشترک نیست.
    prior = (
        await db.execute(
            text("""
            SELECT order_id,reason,detail FROM shop.fragment_audit
            WHERE reason IN ('offline_chain','offline_product')
              AND ((order_id=:key AND reason=:reason) OR detail->>'proof'=:proof)
            """),
            {"key": key, "reason": reason, "proof": evidence.hex()},
        )
    ).all()
    if prior:
        return len(prior) == 1 and tuple(prior[0]) == (key, reason, detail)
    await audit(db, sale.order.user_id, key, reason, detail)
    return True


async def _submitted(db: AsyncConnection, sale: Sale, claim: Claim) -> bool:
    """قصد ارسال ثبت‌شده لازم است. قطع پاسخ گیرنده مانع پیگیری نمی‌شود."""
    rows = (
        await db.execute(
            text("""
            SELECT actor,reason,detail FROM shop.fragment_audit
            WHERE order_id=:key AND reason IN ('offline_submit','offline_submitted')
            ORDER BY id
            """),
            {"key": sale.order.id},
        )
    ).all()
    if not rows or claim.digest is None:
        return False
    if [row.reason for row in rows] not in (
        ["offline_submit"],
        ["offline_submit", "offline_submitted"],
    ):
        return False
    first = rows[0].detail
    if not isinstance(first, dict) or not isinstance(first.get("submission"), str):
        return False
    try:
        submission = UUID(first["submission"])
    except ValueError:
        return False
    return (
        submission.version == 4
        and first
        == {
            "submission": str(submission),
            "attempt": str(claim.attempt),
            "digest": claim.digest.hex(),
        }
        and all(row.actor == sale.order.user_id and row.detail == first for row in rows)
    )


async def reconcile(
    store: OrderStore, payment: UUID, result: ChainResult | ProductResult
) -> Stage:
    """فقط یک مشاهده از یک منبع در هر بار. پس از توقف هم پیگیری قبلی مجاز است."""
    worker = store.worker
    async with worker.shop.engine.begin() as db:
        key = await store._key(db, payment)
        account = await worker.account(db, key)
        sale = await worker.sales.read(account, key)
        if sale.order.state != Stage.UNKNOWN:
            return sale.order.state
        claim = await store._event(db, payment)
        if claim is None or claim.digest is None:
            return Stage.UNKNOWN
        await current(db, lock=True)
        if not await _submitted(db, sale, claim):
            await review_once(db, worker.actor, key)
            return Stage.UNKNOWN
        if claim.reference != sha256(
            sale.trial_invoice.req_id.encode()
        ).digest() or not await _remember(db, sale, claim, result):
            await fault(db, worker.actor, key, security=True)
            return Stage.UNKNOWN
        rows = await db.execute(
            text("""
            SELECT actor,reason,detail FROM shop.fragment_audit
            WHERE order_id=:key AND reason IN ('offline_chain','offline_product')
                AND detail->>'attempt'=:attempt
            """),
            {"key": key, "attempt": str(claim.attempt)},
        )
        records = rows.all()
        proofs = {row.reason: row.detail for row in records}
        if (
            len(records) != len(proofs)
            or any(row.actor != worker.actor for row in records)
            or (
                "offline_chain" in proofs
                and proofs["offline_chain"].get("signed_digest") != claim.digest.hex()
            )
        ):
            await fault(db, worker.actor, key, security=True)
            return Stage.UNKNOWN
        if len(proofs) != 2:
            await review_once(db, worker.actor, key)
            return Stage.UNKNOWN
        chain = proofs["offline_chain"]
        receipt = bytes.fromhex(proofs["offline_product"]["proof"])
        return await settle_trial(account, sale, receipt, chain["fee"])
