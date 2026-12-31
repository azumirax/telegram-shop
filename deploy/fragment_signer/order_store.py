"""اتصال آزمایشی به سفارش پایدار. فقط با مدرک ساختگی مستقل در فرایند امضا."""

import os
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from uuid import UUID, uuid4

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from app import orders
from app.fragment_dispatch import Dispatcher, review_once
from app.fragment_policy import PURCHASE_WALLET, audit, current, fault
from app.fragment_sales import Offer, Sale
from app.orders import Stage
from app.wallet import _now, statement

from . import Checkpoint, Claim, OfflineDevice, Order, Stop, _Rejected, _require
from . import _check as check_offline


def _digest(value: str) -> bytes:
    data = bytes.fromhex(value)
    if len(data) != 32:
        raise Stop()
    return data


def _offline_submit(digest: bytes) -> bool:
    """گیرنده ساختگی محلی فقط اثر امضا را می‌پذیرد. هیچ داده‌ای پخش نمی‌شود."""
    return type(digest) is bytes and len(digest) == 32 and any(digest)


def demo_target(sale: Sale) -> int:
    return {
        "demo_self": sale.order.user_id,
        "demo_user": 123,
        "demo_channel": -1000000000123,
    }[sale.product.target]


@dataclass(frozen=True, repr=False)
class OrderStore:
    worker: Dispatcher
    # فقط شاهد محلی فرایند مستقل، بدون فراخوانی شبکه یا ورود اطلاعات از پنل.
    witness: Callable[[UUID], Checkpoint]

    def __post_init__(self) -> None:
        if os.getenv("SHOP_ENVIRONMENT") != "test":
            raise PermissionError

    async def _key(self, db: AsyncConnection, payment: UUID) -> UUID:
        key = await db.scalar(
            text("""
            SELECT o.id FROM shop.orders o JOIN shop.fragment_sales s ON o.id=s.order_id
            WHERE o.payment_id=:payment AND o.user_id=:actor AND o.sandbox
              AND s.wallet=:wallet
            """),
            {"payment": payment, "actor": self.worker.actor, "wallet": PURCHASE_WALLET},
        )
        if not key:
            raise PermissionError
        return UUID(str(key))

    async def _event(self, db: AsyncConnection, payment: UUID) -> Claim | None:
        key = await self._key(db, payment)
        account = await self.worker.account(db, key)
        sale = await self.worker.sales.read(account, key)
        row = (
            await db.execute(
                text("""
                SELECT e.reference,e.detail,a.detail AS result
                FROM shop.order_events e LEFT JOIN shop.fragment_audit a
                  ON a.order_id=e.order_id AND a.reason='offline_signed'
                WHERE e.order_id=:key AND e.state='unknown'
                """),
                {"key": key},
            )
        ).one_or_none()
        if not row:
            if sale.order.state != Stage.RESERVED:
                raise Stop()
            return None
        fields = row.detail
        if (
            row.reference != sale.digest
            or fields["fragment_wallet"] != str(PURCHASE_WALLET)
            or type(fields["seqno"]) is not int
            or not 0 < fields["seqno"] < 2**32
            or (
                row.result is not None
                and row.result["attempt"] != fields["offline_attempt"]
            )
        ):
            raise Stop()
        return Claim(
            payment,
            key,
            _digest(fields["offline_reference"]),
            _digest(fields["offline_sender"]),
            fields["seqno"],
            _digest(fields["offline_invoice"]),
            UUID(fields["offline_attempt"]),
            _digest(row.result["digest"]) if row.result is not None else None,
        )

    async def event(self, payment: UUID) -> Claim | None:
        async with self.worker.shop.engine.begin() as db:
            return await self._event(db, payment)

    async def _last_seqno(self, db: AsyncConnection, key: UUID) -> int:
        # همان صف کیف خرید. شمارنده شبیه‌ساز منبع شماره بعدی نیست.
        conflict = await db.scalar(
            text("""
            SELECT EXISTS(SELECT FROM shop.fragment_sales s JOIN shop.orders o ON o.id=s.order_id
              WHERE s.wallet=:wallet AND o.id<>:key AND o.state='unknown')
            """),
            {"key": key, "wallet": PURCHASE_WALLET},
        )
        _require(not conflict, "reconcile_only")
        previous = await db.scalar(
            text("""
            SELECT coalesce(max((detail->>'seqno')::bigint),0) FROM shop.order_events
            WHERE state='unknown' AND order_id<>:key AND detail->>'fragment_wallet'=:wallet
              AND detail ? 'offline_attempt'
            """),
            {"key": key, "wallet": str(PURCHASE_WALLET)},
        )
        return int(previous)

    def _match(self, sale: Sale, fresh: Offer, data: Checkpoint) -> None:
        limits, proof = data.limits, data.approval
        item = sale.product
        expected = Order(
            payment=sale.order.payment_id,
            order=sale.order.id,
            reference=sale.trial_invoice.req_id,
            kind=item.kind,
            target_id=demo_target(sale),
            recipient=item.target,
            units=item.amount,
            winners=item.winners,
            principal=sale.nano,
            seqno=limits.seqno,
            expires=sale.trial_invoice.valid_until,
            revision=sale.revision,
        )
        amounts = tuple(message.amount for message in sale.trial_invoice.messages)
        _require(
            data.order == expected
            and proof.amounts == amounts
            and proof.reserved == sale.trial_invoice.required_nanoton
            and proof.fee_reserve == sale.offer.reserve
            and proof.fee_estimate == fresh.fee
            and limits.quoted_cost == sale.offer.replacement
            and limits.current_cost == fresh.replacement,
            "order",
        )

    async def _check(
        self, db: AsyncConnection, payment: UUID, stage: Stage
    ) -> tuple[Checkpoint, Sale]:
        key = await self._key(db, payment)
        account = await self.worker.account(db, key)
        sale = await self.worker.sales.read(account, key)
        version = await current(db, lock=True)
        rules = version.active()
        _require(sale.order.state == stage and not sale.needs_approval, "paused")
        fresh, _ = await self.worker.sales.recheck(db, version, sale)
        credit = await statement(account, sandbox=True)
        funded = (
            credit.purchase_hold >= sale.order.total
            if sale.product.winners is not None
            else await orders.prepaid(db, sale.order)
        )
        _require(credit.matches and funded, "reserve")
        previous = await self._last_seqno(db, key)
        data = self.witness(payment)
        limits, proof = data.limits, data.approval
        _require(previous < limits.seqno == data.order.seqno, "seqno")
        self._match(sale, fresh, data)
        # حدود مستقل در _check امضاکننده و حدود سفارش در recheck هر دو الزام‌آورند.
        if proof.reserved > rules.auto_nano:
            approved = await db.scalar(
                text("""
                SELECT EXISTS(SELECT FROM shop.fragment_audit
                 WHERE order_id=:key AND actor=:actor AND reason='approved'
                   AND detail->>'decision'=:decision)
                """),
                {
                    "key": key,
                    "actor": self.worker.actor,
                    "decision": sale.decision_hash,
                },
            )
            _require(
                approved is True
                and limits.approved_payment == payment
                and limits.approved_invoice_hash == proof.invoice_hash,
                "limit",
            )
        _require(int((await _now(db)).timestamp()) < data.order.expires, "expired")
        return data, sale

    async def load(self, payment: UUID) -> Checkpoint:
        async with self.worker.shop.engine.begin() as db:
            data, _ = await self._check(db, payment, Stage.RESERVED)
            return data

    async def claim(self, claim: Claim, checked: Checkpoint) -> bool:
        async with self.worker.shop.engine.begin() as db:
            if await self._event(db, claim.payment) is not None:
                return False
            data, sale = await self._check(db, claim.payment, Stage.RESERVED)
            if data != checked or claim != Claim.for_order(data, claim.attempt):
                return False
            await orders.mark_dispatch(
                db,
                sale.order,
                sale.digest,
                {
                    "fragment_wallet": str(PURCHASE_WALLET),
                    "seqno": claim.seqno,
                    "fee": data.approval.fee_estimate,
                    "offline_attempt": str(claim.attempt),
                    "offline_reference": claim.reference.hex(),
                    "offline_invoice": claim.invoice_hash.hex(),
                    "offline_sender": claim.wallet.hex(),
                },
            )
        return True

    @asynccontextmanager
    async def guard(self, claim: Claim) -> AsyncIterator[Checkpoint]:
        async with self.worker.shop.engine.begin() as db:
            _require(await self._event(db, claim.payment) == claim, "reconcile_only")
            data, _ = await self._check(db, claim.payment, Stage.UNKNOWN)
            yield data

    async def record(self, claim: Claim, digest: bytes) -> None:
        async with self.worker.shop.engine.begin() as db:
            # خواندن رخداد زیر قفل سفارش مانع ثبت هم‌زمان دو نتیجه می‌شود.
            if (
                claim.digest is not None
                or type(digest) is not bytes
                or len(digest) != 32
                or await self._event(db, claim.payment) != claim
            ):
                raise Stop()
            await audit(
                db,
                self.worker.actor,
                claim.order,
                "offline_signed",
                {"attempt": str(claim.attempt), "digest": digest.hex()},
            )

    async def _submission(
        self,
        db: AsyncConnection,
        payment: UUID,
        device: OfflineDevice,
        expected: dict[str, object] | None = None,
    ) -> tuple[Claim, bytes]:
        # _event قفل سفارش را می‌گیرد. حتی یک شاهد پرداخت یا تحویل مانع ارسال است.
        claim = await self._event(db, payment)
        if claim is None or claim.digest is None or not any(claim.digest):
            raise Stop()
        rows = await db.execute(
            text("""
            SELECT reason,detail FROM shop.fragment_audit WHERE order_id=:key
            AND reason IN ('offline_submit','offline_submitted','offline_chain','offline_product')
            """),
            {"key": claim.order},
        )
        _require(
            [tuple(row) for row in rows]
            == ([] if expected is None else [("offline_submit", expected)]),
            "reconcile_only",
        )
        data, _ = await self._check(db, payment, Stage.UNKNOWN)
        _require(
            replace(claim, digest=None) == Claim.for_order(data, claim.attempt), "order"
        )
        check_offline(payment, data, device)
        return claim, claim.digest

    async def send_once(self, payment: UUID, device: OfflineDevice) -> None:
        """پذیرش محلی اثر پیام، بدون تغییر وضعیت نامعلوم و بدون مجوز بازپخش."""
        try:
            async with self.worker.shop.engine.begin() as db:
                claim, digest = await self._submission(db, payment, device)
                intent: dict[str, object] = {
                    "attempt": str(claim.attempt),
                    "submission": str(uuid4()),
                    "digest": digest.hex(),
                }
                await audit(
                    db, self.worker.actor, claim.order, "offline_submit", intent
                )
            # پس از ثبت قطعی قصد، فقط همان اجرا زیر قفل سفارش و توقف حق ادامه دارد.
            async with self.worker.shop.engine.begin() as db:
                current_claim, recorded = await self._submission(
                    db, payment, device, intent
                )
                _require(current_claim == claim, "reconcile_only")
                _require(_offline_submit(recorded) is True, "reconcile_only")
                await audit(
                    db, self.worker.actor, claim.order, "offline_submitted", intent
                )
            return
        except _Rejected as error:
            reason = str(error)
        except Exception:  # noqa: BLE001 - خطای خام ذخیره یا پاسخ نامعلوم منتشر نشود
            reason = "reconcile_only"
        try:
            await self.alert(payment, reason)
        except Exception:  # noqa: BLE001 - خطای ذخیره فقط با علت ثابت گزارش شود
            reason = "alert_unavailable"
        raise Stop(reason)

    async def alert(self, payment: UUID, reason: str) -> None:
        async with self.worker.shop.engine.begin() as db:
            key = await self._key(db, payment)
            account = await self.worker.account(db, key)
            order = await orders.get_order(account, key)
            if reason in {"order", "wallet", "messages", "simulation", "duplicate"}:
                await fault(db, self.worker.actor, key, security=True)
            elif order.state == Stage.UNKNOWN:
                await review_once(db, self.worker.actor, key)
