"""تأمین تکی در صف فرگمنت. مسیر مشترک با مرز تأمین مستقل."""

import asyncio
import json
from dataclasses import asdict, dataclass, replace
from hashlib import sha256
from typing import Protocol
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from app import orders
from app.customers import CustomerAction
from app.fragment_dispatch import (
    Dispatcher,
    lookup_allowed,
    release,
    review_once,
    settle,
    wallet_busy,
)
from app.fragment_intents import Intents
from app.fragment_policy import LIVE_WALLET, PURCHASE_WALLET, audit, current, fault
from app.fragment_sales import Offer, Proposal, Recipient, Sale, Sales
from app.fragment_source import Invoice, Product, confirmation, prepare_transaction
from app.fragment_source.inspection import (
    FeeEstimate,
    InvoiceExpectation,
    PaymentEvidence,
    inspect_payment,
)
from app.fragment_source.service import Quote, Service
from app.orders import Stage
from app.private_data import PrivateData
from app.sales_mode import control, require_paid
from app.shop import ConflictError, Shop
from app.wallet import _now


@dataclass(frozen=True, repr=False)
class Plan:
    invoice: Invoice
    expected: InvoiceExpectation
    estimate: FeeEstimate
    evidence: PaymentEvidence

    def check(self, now: int) -> None:
        confirmation.validate_confirmation(self.invoice, expected=self.expected)
        inspect_payment(
            self.invoice, self.expected, self.estimate, self.evidence, now=now
        )

    def encode(self) -> str:
        return json.dumps(
            {
                "invoice": self.invoice.raw,
                "request": self.invoice.req_id,
                "estimate": {
                    **asdict(self.estimate),
                    "digest": self.estimate.digest.hex(),
                },
                "evidence": asdict(self.evidence),
            }
        )


@dataclass(frozen=True, repr=False)
class Chain:
    transaction: bytes
    delivery_tx: bytes
    signed_body: bytes
    fee: int


class Supplier(Protocol):
    """فقط کارگزار مستقل مجاز به اعتبارسنجی بسته و دو تراکنش نهایی است."""

    async def price(self, product: Product, nano: int) -> tuple[Offer, int]: ...
    async def preflight(
        self,
        invoice: Invoice,
        expected: InvoiceExpectation,
        *,
        previous: FeeEstimate | None = None,
    ) -> tuple[FeeEstimate, PaymentEvidence]: ...
    async def sign_once(self, plan: Plan) -> bytes: ...
    def verify_packet(self, plan: Plan, packet: bytes) -> bytes: ...
    async def submit_once(self, packet: bytes) -> None: ...
    async def chain(self, plan: Plan, signed_body: bytes) -> Chain | None: ...


async def _record(db: AsyncConnection, key: UUID, reason: str) -> dict[str, str] | None:
    return (
        await db.execute(
            text("""
        SELECT detail FROM shop.fragment_audit WHERE order_id=:key AND reason=:reason
    """),
            {"key": key, "reason": reason},
        )
    ).scalar_one_or_none()


def _proof(value: bytes) -> bool:
    return type(value) is bytes and len(value) == 32 and any(value)


def _quote(sale: Sale, destinations: tuple[str, ...]) -> Quote:
    user = sale.recipient
    if user is None:
        raise PermissionError
    return Quote(
        sale.order.payment_id,
        sale.product,
        user.telegram_id,
        user.token,
        destinations,
        sale.nano,
        sale.offer.reserve,
        sale.nano + sale.offer.reserve,
    )


def restore_plan(
    sale: Sale,
    sealed: str,
    data: PrivateData,
    sender: str,
    destinations: tuple[str, ...],
) -> Plan:
    order = sale.order
    contents = json.loads(
        data.decrypt(
            bytes.fromhex(sealed),
            purpose=f"fragment-plan:{order.id}",
            user_id=order.user_id,
        )
    )
    q = _quote(sale, destinations)
    invoice = prepare_transaction(
        contents["invoice"],
        product=q.product,
        req_id=contents["request"],
        sender_address=sender,
        payment_nanoton=q.price,
        now=0,
    )
    expected = InvoiceExpectation(
        q.payment,
        q.product,
        q.telegram_id,
        q.recipient,
        invoice.req_id,
        sender,
        q.allowed_destinations,
        q.price,
        q.fee_limit,
        q.total_limit,
        customer_token=q.telegram_id is None,
    )
    fee = contents["estimate"]
    fee["digest"] = bytes.fromhex(fee["digest"])
    plan = Plan(
        invoice, expected, FeeEstimate(**fee), PaymentEvidence(**contents["evidence"])
    )
    plan.check(plan.estimate.checked_at)
    return plan


@dataclass(frozen=True, repr=False)
class Market:
    shop: Shop
    service: Service
    supplier: Supplier
    destinations: tuple[str, ...]
    sandbox: bool = True

    @property
    def wallet(self) -> UUID:
        return PURCHASE_WALLET if self.sandbox else LIVE_WALLET

    def __post_init__(self) -> None:
        intents = self.service.intents
        if (
            (not self.sandbox and not self.shop.production_allowed)
            or not isinstance(intents, Intents)
            or intents.shop is not self.shop
            or intents.actor != self.shop.owner_id
            or intents.sandbox != self.sandbox
            or not intents.customer_orders
            or not self.destinations
        ):
            raise PermissionError

    def worker(self) -> Dispatcher:
        store = self.service.intents
        if not isinstance(store, Intents):
            raise PermissionError
        return Dispatcher(
            self.shop,
            Sales(store.data, customer_owner=self.shop.owner_id, sandbox=self.sandbox),
            self,
        )

    async def quote(self, product: Product, *, myself: int | None) -> Proposal:
        token, uid, nano = await self.service.customer_quote(product)
        if myself is not None and uid is not None and uid != myself:
            raise ConflictError
        async with asyncio.timeout(self.service.session.connection.timeout):
            offer, until = await self.supplier.price(product, nano)
        if offer.nano != nano or not 0 < offer.fee <= offer.reserve:
            raise ConflictError
        return Proposal(
            product,
            Recipient(token, uid, self_purchase=myself is not None),
            offer,
            until,
        )

    async def verify(self, sale: Sale) -> None:
        """فقط تطبیق هویت همان پیش‌فاکتور بدون خواندن قیمت یا ساخت درخواست خرید."""
        target = sale.recipient
        if (
            target is None
            or sale.order.sandbox != self.sandbox
            or sale.order.state != Stage.QUOTED
        ):
            raise PermissionError
        token, uid = await self.service.resolve_customer(sale.product)
        if token != target.token or uid != target.telegram_id:
            raise ConflictError

    async def _begin(self, worker: Dispatcher, key: UUID) -> Sale | None:
        async with self.shop.engine.begin() as db:
            action = await worker.account(db, key)
            sale = await worker.sales.read(action, key)
            if sale.order.state != Stage.RESERVED:
                return None
            state = await control(db)
            scope = state.scope(self.shop, sale.order.user_id)
            if (
                not scope.enabled
                or scope.sandbox != self.sandbox
                or sale.sales_revision != scope.revision
            ):
                await release(action, sale, "paused")
                return None
            version = await current(db, lock=True, sandbox=self.sandbox)
            if not await orders.prepaid(db, sale.order):
                raise ConflictError
            if not await version.accepts(
                db, sale.revision, sale.product.kind, customer=True
            ):
                await release(action, sale, "paused")
                return None
            if await wallet_busy(db, self.wallet):
                # مهلت تماس کارگزار ۸۸ ثانیه است. قطع پیش از ثبت unknown
                # نباید نوبت کیف را برای همیشه به همان سفارش اختصاص دهد.
                abandoned = await db.scalar(
                    text("""
                    SELECT max(at) <= clock_timestamp() - interval '90 seconds'
                    FROM shop.fragment_audit WHERE order_id=:key AND reason='preparing'
                    """),
                    {"key": key},
                )
                if not abandoned or await wallet_busy(db, self.wallet, recovering=key):
                    return None
                if await db.scalar(
                    text("""SELECT EXISTS(SELECT FROM shop.fragment_intents
                          WHERE payment_id=:payment)"""),
                    {"payment": sale.order.payment_id},
                ):
                    # ساخت فاکتور تکرار نمی‌شود. زیر قفل سفارش هنوز هیچ مجوز
                    # امضا یا پخشی صادر نشده و بعد از برگشت هم ممکن نیست.
                    await release(action, sale, "unavailable")
                    return None
            await worker.sales.recheck(db, version, sale)
            await audit(db, worker.actor, key, "preparing")
            return sale

    async def _check(
        self,
        worker: Dispatcher,
        db: AsyncConnection,
        sale: Sale,
        plan: Plan,
        stage: Stage,
    ) -> None:
        action = await worker.account(db, sale.order.id)
        order = await orders.get_order(action, sale.order.id)
        (await control(db)).scope(self.shop, order.user_id).require(
            self.sandbox, sale.sales_revision
        )
        await require_paid(db, order.id, self.sandbox)
        version = await current(db, lock=True, sandbox=self.sandbox)
        if order.state != stage or not await orders.prepaid(db, order):
            raise ConflictError
        await worker.sales.recheck(db, version, replace(sale, order=order))
        now = await _now(db)
        if (
            plan.evidence.public_key != self.service.identity.payer.public_key
            or plan.expected.sender_address != self.service.identity.payer.address
        ):
            raise ConflictError
        # خواندن کیف و برآورد بیرون از قفل نشست انجام شده‌اند.
        self.service.session.connection.check()
        plan.check(int(now.timestamp()))

    async def _send(self, worker: Dispatcher, sale: Sale) -> None:
        key = sale.order.id
        invoice, expected = await self.service.prepare_once(
            _quote(sale, self.destinations), customer=True
        )
        confirmation.validate_confirmation(invoice, expected=expected)
        if len(invoice.messages) != 1 or invoice.messages[0].amount != sale.nano:
            raise ConflictError
        async with asyncio.timeout(self.service.session.connection.timeout):
            estimate, evidence = await self.supplier.preflight(invoice, expected)
        plan = Plan(invoice, expected, estimate, evidence)
        async with self.shop.engine.begin() as db:
            await self._check(worker, db, sale, plan, Stage.RESERVED)
            # شناسه و شماره همین کیف باید با آخرین مصرف قطعی سازگار باشند.
            previous = await db.scalar(
                text("""
                SELECT max((a.detail->>'seqno')::bigint) FROM shop.fragment_audit a
                JOIN shop.orders o ON o.id=a.order_id
                WHERE a.reason='customer_submit' AND a.detail->>'wallet'=:wallet
                  AND o.state<>'failed'
            """),
                {"wallet": str(self.wallet)},
            )
            if previous is not None and evidence.seqno <= previous:
                raise ConflictError
            sealed = worker.sales.data.encrypt(
                plan.encode(),
                purpose=f"fragment-plan:{key}",
                user_id=sale.order.user_id,
            )
            await orders.mark_dispatch(
                db,
                sale.order,
                estimate.digest,
                {
                    "customer_plan": sealed.hex(),
                    "customer_seqno": evidence.seqno,
                    "customer_valid_until": invoice.valid_until,
                    "fragment_wallet": str(self.wallet),
                },
            )
        # هیچ مسیر بازیابی مجاز به بازگشت به امضا یا ارسال نیست.
        self.service.session.connection.check()
        async with asyncio.timeout(self.service.session.connection.timeout):
            packet = await self.supplier.sign_once(plan)
        signed = self.supplier.verify_packet(plan, packet)
        if not _proof(signed):
            raise ConflictError
        async with asyncio.timeout(self.service.session.connection.timeout):
            fee, wallet = await self.supplier.preflight(
                invoice, expected, previous=estimate
            )
        refreshed = Plan(invoice, expected, fee, wallet)
        if (
            replace(wallet, synced=evidence.synced) != evidence
            or (
                fee.fee_nanoton > estimate.fee_nanoton
                and (fee.storage_fee is None or estimate.storage_fee is None)
            )
            or wallet.synced < evidence.synced
        ):
            raise ConflictError
        async with self.shop.engine.begin() as db:
            await self._check(worker, db, sale, refreshed, Stage.UNKNOWN)
            plan.check(int((await _now(db)).timestamp()))
            sealed = worker.sales.data.encrypt_bytes(
                packet, purpose=f"fragment-packet:{key}", user_id=sale.order.user_id
            )
            await audit(
                db,
                worker.actor,
                key,
                "customer_submit",
                {
                    "wallet": str(self.wallet),
                    "seqno": evidence.seqno,
                    "packet": sealed.hex(),
                    "digest": sha256(packet).hexdigest(),
                    "signed": signed.hex(),
                },
            )
        async with asyncio.timeout(self.service.session.connection.timeout):
            await self.supplier.submit_once(packet)

    async def _unsent(self, action: CustomerAction, sale: Sale, reason: str) -> Stage:
        return await orders.finish(
            action,
            sale.order,
            delivered=False,
            reason=reason,
            receipt=None,
            cost=0,
            fee=0,
            fee_units=0,
        )

    async def _stop(self, worker: Dispatcher, key: UUID) -> Stage:
        async with self.shop.engine.begin() as db:
            action = await worker.account(db, key)
            sale = await worker.sales.read(action, key)
            if sale.order.state == Stage.RESERVED:
                await current(db, lock=True, sandbox=self.sandbox)
                await fault(db, worker.actor, key)
                return await release(action, sale, "unavailable")
            if sale.order.state == Stage.UNKNOWN:
                if not await _record(db, key, "customer_submit"):
                    # تنها اجراکننده پیش از ثبت قصد پخش برگشته است. پخش مجاز دیگری وجود ندارد.
                    return await self._unsent(action, sale, "rejected")
                await review_once(db, worker.actor, key)
            return sale.order.state

    async def process(self, worker: Dispatcher, key: UUID) -> Stage:
        try:
            sale = await self._begin(worker, key)
            if sale:
                await self._send(worker, sale)
        except (OSError, ValueError, ConflictError):
            return await self._stop(worker, key)
        return await self.follow(worker, key)

    async def follow(self, worker: Dispatcher, key: UUID) -> Stage:
        try:
            return await self._follow(worker, key)
        except (OSError, ValueError, ConflictError):
            async with self.shop.engine.begin() as db:
                action = await worker.account(db, key)
                order = await orders.get_order(action, key)
                if order.state == Stage.UNKNOWN:
                    await review_once(db, worker.actor, key)
                return order.state

    async def _follow(self, worker: Dispatcher, key: UUID) -> Stage:
        async with self.shop.engine.begin() as db:
            action = await worker.account(db, key)
            sale = await worker.sales.read(action, key)
            if sale.order.state != Stage.UNKNOWN:
                return sale.order.state
            event = (
                await db.execute(
                    text(
                        "SELECT reference,detail FROM shop.order_events WHERE order_id=:key AND state='unknown'"
                    ),
                    {"key": key},
                )
            ).one()
            plan = restore_plan(
                sale,
                event.detail["customer_plan"],
                worker.sales.data,
                self.service.identity.payer.address,
                self.destinations,
            )
            if (
                event.reference != plan.estimate.digest
                or event.detail["customer_seqno"] != plan.evidence.seqno
            ):
                raise ConflictError
            attempt = await _record(db, key, "customer_submit")
            if not self.sandbox and attempt:
                broadcast = await _record(db, key, "customer_broadcast")
                if broadcast is None:
                    if (
                        event.detail.get("customer_valid_until")
                        != plan.invoice.valid_until
                    ):
                        raise ConflictError
                    return await worker.expire_unsent(action, sale)
                if broadcast.get("digest") != attempt.get("digest"):
                    raise ConflictError
            if not attempt:
                # ثبت قصد پیش از پخش الزامی است. زیر همان قفل پس از انقضا پخش دیگر ممکن نیست.
                if (await _now(db)).timestamp() >= plan.estimate.valid_until:
                    return await self._unsent(action, sale, "expired")
                await review_once(db, worker.actor, key)
                return Stage.UNKNOWN
            chain = await _record(db, key, "customer_chain")
            # اگر فرایند بعد از ثبت پذیرش قطع شد، تسویهٔ محلی سهمیهٔ شبکه نمی‌خواهد.
            if not chain or await _record(db, key, "accepted") is None:
                if not await lookup_allowed(db, key):
                    await review_once(db, worker.actor, key)
                    return Stage.UNKNOWN
                if chain:
                    self.service.session.connection.check()
                await audit(db, worker.actor, key, "customer_lookup")
        invoice, expected = plan.invoice, plan.expected
        if (
            await self.service.intents.prior(expected.payment, sale.product)
            != invoice.req_id
        ):
            raise ConflictError
        packet = worker.sales.data.decrypt_bytes(
            bytes.fromhex(attempt["packet"]),
            purpose=f"fragment-packet:{key}",
            user_id=sale.order.user_id,
        )
        signed = self.supplier.verify_packet(plan, packet)
        if (
            signed.hex() != attempt["signed"]
            or sha256(packet).hexdigest() != attempt["digest"]
        ):
            raise ConflictError
        if not chain:
            async with asyncio.timeout(self.service.session.connection.timeout):
                result = await self.supplier.chain(plan, signed)
            if not result:
                raise ConflictError
            if (
                result.signed_body != signed
                or not _proof(result.transaction)
                or not _proof(result.delivery_tx)
                or result.transaction == result.delivery_tx
                or type(result.fee) is not int
                or not 0 < result.fee <= sale.offer.reserve
            ):
                raise ConflictError
            chain = {
                "source": result.transaction.hex(),
                "target": result.delivery_tx.hex(),
                "fee": str(result.fee),
            }
            async with self.shop.engine.begin() as db:
                action = await worker.account(db, key)
                order = await orders.get_order(action, key)
                if order.state != Stage.UNKNOWN:
                    return order.state
                await current(db, lock=True, sandbox=self.sandbox)
                prior = await _record(db, key, "customer_chain")
                if prior and prior != chain:
                    raise ConflictError
                if not prior:
                    if await db.scalar(
                        text("""
                        SELECT EXISTS(SELECT FROM shop.fragment_audit WHERE reason='customer_chain' AND
                        (detail->>'source' IN (:source,:target) OR detail->>'target' IN (:source,:target)))
                    """),
                        chain,
                    ):
                        raise ConflictError
                    await audit(db, worker.actor, key, "customer_chain", dict(chain))
                    await audit(db, worker.actor, key, "transfer")
        await self._report(worker, key, plan, packet)
        async with self.shop.engine.begin() as db:
            action = await worker.account(db, key)
            order = await orders.get_order(action, key)
            if order.state != Stage.UNKNOWN:
                return order.state
            intent = await _record(db, key, "report_intent")
            accepted = await _record(db, key, "accepted")
            if accepted is None:
                await review_once(db, worker.actor, key)
                return Stage.UNKNOWN
            # پیش از تغییر سیاست، detail پذیرش خالی بود. اثر بسته از قصد همان گزارش می‌آید.
            digest = attempt["digest"]
            reference = sha256(invoice.req_id.encode()).hexdigest()
            if (
                not intent
                or intent.get("digest") != digest
                or accepted
                and (
                    accepted.get("digest") != digest
                    or accepted.get("request") != reference
                )
                or await _record(db, key, "customer_chain") != chain
            ):
                await fault(db, worker.actor, key, security=True)
                await review_once(db, worker.actor, key)
                return Stage.UNKNOWN
            # کلید یکتای سند حسابداری فروشگاه، بدون ادعای وصول به حساب گیرنده.
            receipt = sha256(
                b"starino:chain-and-accepted:v1:"
                + expected.payment.bytes
                + bytes.fromhex(reference + digest + chain["source"] + chain["target"])
            ).digest()
            await audit(
                db,
                worker.actor,
                key,
                "customer_completion",
                {
                    "policy": "chain_and_accepted",
                    "independent_receipt": False,
                    "request": reference,
                    "digest": digest,
                    "receipt": receipt.hex(),
                },
            )
            return await settle(action, sale, receipt, int(chain["fee"]))

    async def _report(
        self, worker: Dispatcher, key: UUID, plan: Plan, packet: bytes
    ) -> None:
        async with self.shop.engine.begin() as db:
            action = await worker.account(db, key)
            if (await orders.get_order(action, key)).state != Stage.UNKNOWN:
                return
            if await _record(db, key, "accepted") is not None:
                return
            self.service.session.connection.check()
            digest = sha256(packet).hexdigest()
            intent = await _record(db, key, "report_intent")
            send = intent is None
            if intent is not None and intent.get("digest") != digest:
                raise ConflictError
            if send:
                await audit(db, worker.actor, key, "report_intent", {"digest": digest})
            row = (
                await db.execute(
                    text("""
              SELECT count(*) FILTER (WHERE reason='poll') AS attempts, (array_agg(detail->>'mode' ORDER BY (detail->>'attempt')::int DESC) FILTER (WHERE reason='mode'))[1] AS mode,
                bool_or(reason='page_done') AS complete,
                max(id) FILTER (WHERE reason='customer_recheck') >
                    max(id) FILTER (WHERE reason IN ('poll','page_done')) AS manual
              FROM shop.fragment_audit WHERE order_id=:key AND id>(
                   SELECT max(id) FROM shop.fragment_audit WHERE order_id=:key AND reason='customer_chain'
              )
            """),
                    {"key": key},
                )
            ).one()
            if (row.complete or row.attempts >= 10) and not row.manual:
                return
            mode = row.mode or "new"
            await audit(db, worker.actor, key, "poll", {"mode": mode})

        async def save_mode(value: str) -> None:
            async with self.shop.engine.begin() as db:
                await audit(
                    db,
                    worker.actor,
                    key,
                    "mode",
                    {"mode": value, "attempt": row.attempts + 1},
                )

        service = self.service
        try:
            if send:
                result = await confirmation.report(
                    service.session,
                    service.intents,
                    plan.expected.payment,
                    service.identity,
                    plan.invoice,
                    packet,
                    sha256(packet).digest(),
                    expected=plan.expected,
                )
                async with self.shop.engine.begin() as db:
                    await audit(
                        db,
                        worker.actor,
                        key,
                        result,
                        {
                            "digest": digest,
                            "request": sha256(plan.invoice.req_id.encode()).hexdigest(),
                        },
                    )
                if result == "accepted":
                    return
            status = await confirmation.status(
                service.session,
                service.intents,
                plan.expected.payment,
                service.identity,
                plan.invoice,
                expected=plan.expected,
                mode=mode,
                save_mode=save_mode,
            )
            if status == "page_done" and not row.complete:
                async with self.shop.engine.begin() as db:
                    await audit(db, worker.actor, key, "page_done")
        except (ValueError, OSError):
            # ابهام در گزارش یا پیگیری، اجازهٔ تکرار گزارش یا برگشت وجه نمی‌دهد.
            async with self.shop.engine.begin() as db:
                await audit(
                    db,
                    worker.actor,
                    key,
                    "report_uncertain" if send else "poll_uncertain",
                )
