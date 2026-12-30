"""کارگزار فروش عادی. نشست و زنجیره در این فرایندند و کلید امضا بیرون از آن است."""

import asyncio
import base64
import os
import time
from contextvars import ContextVar
from dataclasses import asdict
from hashlib import sha256
from uuid import UUID

from sqlalchemy import text

from app.fragment_fulfilment import Delivery, Market, Plan
from app.fragment_policy import LIVE_WALLET, Policy, audit, current
from app.fragment_provider import APP_UID, BROKER, SERVICES, ServiceKind, request
from app.fragment_sales import Offer, offer_total
from app.fragment_source import Invoice, Product, telegram_user_id
from app.fragment_source.inspection import InvoiceExpectation
from app.fragment_source.service import Service
from app.fragment_source.session import ServerSession
from app.fragment_source.vault import _credential
from app.private_data import PrivateData
from app.sales_mode import control, require_running
from app.shop import Shop
from app.ton_sales import Stock, inventory
from deploy.fragment_review import (
    _amount,
    _fee,
    _post,
    _unsigned,
    _wallet,
    destinations,
)
from deploy.fragment_signer import broadcast, chain
from deploy.fragment_signer.customer import CustomerSupplier, Transactions
from deploy.fragment_signer.purchase import check, strict_message

from .attestation import Attestation
from .authority import committed
from .market_rpc import AUTH_UID, AUTHORITY, production, serve
from .profile import STATE, Profiles
from .runtime import Runtime

# فقط در همان درخواست قیمت. پیشنهادهای هم‌زمان نمی‌توانند مهلت یکدیگر را بخوانند.
_commercial_until: ContextVar[int | None] = ContextVar("commercial_until", default=None)


class ProductionProvider:
    def __init__(self, shop: Shop, session: ServerSession, data: PrivateData):
        self.data = data
        self.shop = shop
        self.session = session
        self.source = Attestation()
        self.rpc_lock = asyncio.Lock()
        self.next_rpc = 0.0

    async def _rpc(self, method, *args):
        async with self.rpc_lock:
            await asyncio.sleep(max(0, self.next_rpc - time.monotonic()))
            self.next_rpc = time.monotonic() + 1.25
            return await method(*args)

    async def _wallet(self) -> tuple[dict[str, object], int, int]:
        payer = self.session.payer
        raw = await self._rpc(_post, "getAddressInformation", payer.address, 6)
        wallet = _wallet(payer.address, raw)
        balance = _amount(raw["balance"])
        check(
            wallet.payer == payer
            and 0 <= time.time() - wallet.synced < 60
            and balance > 0,
            "wallet_changed",
        )
        return raw, wallet.seqno, balance

    async def _signer(self) -> None:
        result = await request(AUTHORITY, AUTH_UID, {"action": "check"}, seconds=5)
        check(
            result
            == {"sender": sha256(self.session.payer.address.encode()).hexdigest()},
            "wallet_changed",
        )

    async def _stock(self, balance: int, kind: ServiceKind) -> tuple[Stock, Policy]:
        async with self.shop.engine.begin() as db:
            version = await current(db, sandbox=False)
            rules = version.active()
            stock = await inventory(db, LIVE_WALLET)
        check(
            stock.nano > 0
            and stock.cost > 0
            and stock.nano >= stock.held
            and balance >= stock.available(0),
            "balance",
        )
        check(rules.auto_nano > 0 and rules.products[kind].enabled, "limit")
        return stock, rules

    async def ready(self, kind: ServiceKind, service: Service) -> tuple[str, ...]:
        try:
            self.session.connection.check()
        except Exception:  # noqa: BLE001
            return ("session",)
        try:
            issues = await self.source.capabilities(kind)
            if issues:
                return issues
        except Exception:  # noqa: BLE001
            return ("delivery", "rate")
        try:
            await self._signer()
        except Exception:  # noqa: BLE001
            return ("signer",)
        try:
            _, _, balance = await self._wallet()
        except Exception:  # noqa: BLE001
            return ("wallet",)
        try:
            stock, rules = await self._stock(balance, kind)
            limits = rules.products[kind]
            units = (
                limits.min_units
                if kind == "stars"
                else next(
                    term
                    for term in (3, 6, 12)
                    if limits.min_units <= term <= limits.max_units
                )
            )
            cap = self._fee_cap()
            maximum = min(stock.available(0), rules.auto_nano, balance)
            check(maximum > cap, "balance")
        except Exception:  # noqa: BLE001
            return ("inventory", "policy")
        try:
            # گزینهٔ واقعیِ همین سیاست، بدون گیرنده یا ایجاد فاکتور. سفارش
            # مشتری همیشه برای حجم خودش جداگانه قیمت‌گذاری می‌شود.
            nano = await service.probe_price(kind, units)
            if nano + cap > maximum:
                return ("inventory",)
            replacement, _, observed_until = await self.source.replacement(nano, cap)
            check(time.time() < observed_until, "price")
        except Exception:  # noqa: BLE001
            return ("rate",)
        try:
            offer_total(
                limits, stock, Offer(nano, cap, cap, replacement), wallet=LIVE_WALLET
            )
        except Exception:  # noqa: BLE001
            return ("policy",)
        return ()

    @staticmethod
    def _fee_cap() -> int:
        cap = int(os.environ["MARKET_FEE_CAP_NANO"])
        check(0 < cap < 2**63, "limit")
        return cap

    async def price(self, product: Product, nano: int) -> tuple[Offer, int]:
        self.session.connection.check()
        check(not await self.source.capabilities(product.kind), "receipt")
        await self._signer()
        _, _, balance = await self._wallet()
        stock, rules = await self._stock(balance, product.kind)
        rules.limits(product)
        cap = self._fee_cap()
        # سفارش در صف از قبل در held منظور شده است. ظرفیت آزاد پیشنهاد
        # جدید در تراکنش فروش، زیر همان قفل موجودی کنترل می‌شود.
        check(
            0 < nano and nano + cap <= min(balance, stock.nano, rules.auto_nano),
            "balance",
        )
        replacement, until, observed_until = await self.source.replacement(nano, cap)
        self.session.connection.check()
        check(time.time() < observed_until <= until, "price")
        if _commercial_until.get() is not None:
            _commercial_until.set(until)
        # در اقدام مالی، فقط مهلت کوتاه‌ترِ شاهد نرخ پذیرفته می‌شود.
        return Offer(nano, cap, cap, replacement), observed_until

    async def estimate(
        self, invoice: Invoice, expected: InvoiceExpectation
    ) -> tuple[dict[str, object], int, int]:
        message = strict_message(invoice, expected)
        checked = int(time.time())
        raw, seqno, _ = await self._wallet()
        check(checked <= time.time() < invoice.valid_until, "clock")
        body = _unsigned(message, seqno, invoice.valid_until)
        result = await self._rpc(
            _post, "estimateFee", self.session.payer.address, 6, body
        )
        check(checked <= time.time() < min(checked + 60, invoice.valid_until), "clock")
        return raw, _fee(result), checked

    async def sign_once(self, plan: Plan) -> bytes:
        self.session.connection.check()
        result = await request(
            AUTHORITY,
            AUTH_UID,
            {
                "action": "authorize",
                "payment": str(plan.expected.payment),
                "sender": self.session.payer.address,
                "digest": plan.estimate.digest.hex(),
            },
            seconds=12,
        )
        return base64.b64decode(result["packet"], validate=True)

    async def submit_once(self, packet: bytes) -> None:
        digest = sha256(packet).hexdigest()
        self.session.connection.check()
        async with self.shop.engine.begin() as db:
            key, price_until = (
                await db.execute(
                    text("""
              SELECT a.order_id, a.detail->'price_until' FROM shop.fragment_audit a
              JOIN shop.fragment_sales s USING(order_id)
              WHERE a.reason='customer_submit' AND a.detail->>'digest'=:digest
              AND a.actor=:actor AND s.wallet=:wallet AND NOT s.sandbox
            """),
                    {
                        "digest": digest,
                        "actor": self.shop.owner_id,
                        "wallet": LIVE_WALLET,
                    },
                )
            ).one()
            check(type(price_until) is int and time.time() < price_until, "clock")
            plan, _ = await committed(
                db, self.shop, self.data, key, self.session.payer.address
            )
            CustomerSupplier(self.session.payer, self).verify_packet(plan, packet)
            check(
                await db.scalar(
                    text("""
               SELECT EXISTS(SELECT FROM shop.fragment_audit a JOIN shop.order_events e USING(order_id)
                 WHERE a.order_id=:key AND a.reason='customer_sign' AND e.state='unknown'
                 AND a.detail->>'digest'=encode(e.reference,'hex'))
               AND NOT EXISTS(SELECT FROM shop.fragment_audit WHERE order_id=:key AND reason='customer_broadcast')
            """),
                    {"key": key},
                ),
                "order",
            )
            await audit(
                db, self.shop.owner_id, key, "customer_broadcast", {"digest": digest}
            )
        self.session.connection.check()
        plan.check(int(time.time()))
        check(time.time() < price_until, "clock")
        await broadcast.submit(packet, rpc_timeout=6)

    async def transactions(self, signed_body: bytes) -> Transactions:
        source = await self._rpc(chain._read, "body_hash", signed_body, 6)
        chain._final(source, self.session.payer.address)
        check(
            chain._hash(
                chain.obj(chain.obj(source["in_msg"])["message_content"])["hash"]
            )
            == signed_body,
            "chain_signed",
        )
        outgoing = chain._hash(chain._outgoing(source)["hash"])
        target = await self._rpc(chain._read, "msg_hash", outgoing, 6)
        return source, target

    async def delivery(self, expected: InvoiceExpectation) -> Delivery | None:
        return await self.source.delivery(expected)


class Broker:
    def __init__(self, runtime: Runtime):
        self.runtime = runtime
        self.provider: ProductionProvider | None = None

    async def handle(self, query: dict[str, object]) -> dict[str, object]:
        runtime = self.runtime
        await require_running(runtime.shop)
        check(
            runtime.shop.production_allowed
            and runtime.intents.customer_orders
            and not runtime.intents.sandbox,
            "scope",
        )
        action = query.get("action")
        if action == "ready":
            kind = query.get("kind")
            check(query.keys() == {"action", "kind"} and kind in SERVICES, "scope")
            if not runtime.monitor:
                return {"kind": kind, "issues": ["session"]}
        if not runtime.monitor:
            return {}
        session = runtime.monitor.session
        if not self.provider or self.provider.session is not session:
            self.provider = ProductionProvider(
                runtime.shop, session, runtime.intents.data
            )
        service = Service(session, runtime.intents)
        if action == "ready":
            return {
                "kind": kind,
                "issues": list(await self.provider.ready(kind, service)),
            }
        market = Market(
            runtime.shop,
            service,
            CustomerSupplier(session.payer, self.provider),
            destinations(),
            sandbox=False,
        )
        if action == "quote" and query.keys() == {"action", "product", "myself"}:
            uid = query["myself"]
            check(
                uid is None or type(uid) is int and telegram_user_id(uid) == uid,
                "recipient",
            )
            product = Product(**query["product"])
            check(product.kind in {"stars", "premium"}, "product")
            async with runtime.shop.engine.begin() as db:
                state = await control(db)
                check(
                    state.mode in {"limited", "public"} and not state.quarantine,
                    "scope",
                )
                (await current(db, sandbox=False)).active().limits(product)
            check(not await self.provider.source.capabilities(product.kind), "scope")
            context = _commercial_until.set(0)
            try:
                proposal = await market.quote(product, myself=uid)
                until = _commercial_until.get()
                check(
                    type(until) is int and time.time() < proposal.valid_until <= until,
                    "price",
                )
                return asdict(proposal) | {
                    "valid_until": until,
                    "observed_until": proposal.valid_until,
                }
            finally:
                _commercial_until.reset(context)
        check(
            query.keys() == {"action", "key"} and action in {"process", "follow"},
            "scope",
        )
        key = UUID(query["key"])
        check(str(key) == query["key"] and key.int != 0, "order")
        # پیگیری حتی در توقف فروش ادامه دارد و هرگز از process عبور نمی‌کند.
        worker = market.worker()
        stage = await (
            market.follow(worker, key)
            if action == "follow"
            else market.process(worker, key)
        )
        return {"stage": stage.value}


async def main() -> None:
    shop, data = production("market_broker")
    try:
        await require_running(shop)
        profiles = Profiles(
            STATE, await asyncio.to_thread(_credential), f"profile:v1:{shop.owner_id}"
        )
        runtime = Runtime(shop, profiles, customer=data)
        broker = Broker(runtime)
        async with asyncio.TaskGroup() as tasks:
            tasks.create_task(runtime.run())
            tasks.create_task(serve(BROKER, APP_UID, broker.handle))
    finally:
        await shop.engine.dispose()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except Exception:  # noqa: BLE001 - توقف بدون ثبت دادهٔ عملیاتی
        raise SystemExit(1) from None
