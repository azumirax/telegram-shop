"""کارگزار فروش عادی. نشست و زنجیره در این فرایندند و کلید امضا بیرون از آن است."""

import asyncio
import base64
import os
import time
from dataclasses import asdict
from hashlib import sha256
from uuid import UUID

from sqlalchemy import text

from app.fragment_fulfilment import Market, Plan
from app.fragment_policy import LIVE_WALLET, OFF, Caps, Policy, audit, current, used
from app.fragment_provider import APP_UID, BROKER, SERVICES, ServiceKind, request
from app.fragment_sales import FeeLimitError, Offer, direct_total
from app.fragment_source import Invoice, Product, telegram_user_id
from app.fragment_source.connection import Readiness, Unavailable
from app.fragment_source.inspection import InvoiceExpectation
from app.fragment_source.service import Service
from app.fragment_source.session import ServerSession
from app.fragment_source.vault import _credential
from app.orders import Stage
from app.private_data import PrivateData
from app.sales_mode import control, require_running
from app.shop import Shop
from app.ton_sales import Stock, inventory
from deploy.fragment_review import (
    _amount,
    _fee_parts,
    _post,
    _unsigned,
    _Wallet,
    _wallet,
    destinations,
)
from deploy.fragment_signer import broadcast, chain
from deploy.fragment_signer.customer import CustomerSupplier, Transactions
from deploy.fragment_signer.purchase import check, strict_message

from .authority import committed
from .market_rpc import (
    AUTH_UID,
    AUTHORITY,
    production,
    purchase_wallet,
    serve,
    wait_database,
)
from .profile import STATE, Profiles
from .rates import Rate, Rates
from .runtime import Runtime


def _check_wallet(address: str, raw: dict[str, object]) -> tuple[_Wallet, int]:
    wallet = _wallet(address, raw)
    if not 0 <= time.time() - wallet.synced < 60:
        raise Unavailable("expired")
    return wallet, _amount(raw["balance"])


def _remaining(caps: Caps, spent: dict[str, int]) -> int:
    # سقف خودکار از سقف یک سفارش بزرگ‌تر نیست. تعهدات باز در used لحاظ شده‌اند.
    return max(
        0,
        min(
            caps.auto_nano,
            caps.minute_nano - spent["minute_nano"],
            caps.hour_nano - spent["hour_nano"],
            caps.day_nano - spent["day_nano"],
        ),
    )


def _price(
    kind: ServiceKind,
    units: int,
    nano: int,
    cap: int,
    balance: int,
    stock: Stock,
    rules: Policy,
    rate: Rate,
    remaining: int,
) -> tuple[int | None, str]:
    """همان کنترل‌های عرضه برای هر گزینه، بدون صدور پیشنهاد یا رزرو."""
    if nano + cap > remaining:
        return None, "limit"
    if nano + cap > min(stock.available(rules.direct.reserve_nano), balance):
        return None, "inventory"
    if not rate.rate_at <= time.time() < rate.valid_until:
        return None, "rate"
    try:
        offer, _ = rate.offer(nano, cap)
        return direct_total(rules, stock, kind, units, offer), ""
    except FeeLimitError:
        return None, "fee_toman"
    except ValueError:
        return None, "policy"


class ProductionProvider:
    def __init__(
        self, shop: Shop, session: ServerSession, data: PrivateData, rates: Rates
    ):
        self.data = data
        self.shop = shop
        self.session = session
        self.rates = rates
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
        wallet, balance = _check_wallet(payer.address, raw)
        check(wallet.payer == payer and balance > 0, "wallet_changed")
        return raw, wallet.seqno, balance

    async def _signer(self) -> None:
        result = await request(AUTHORITY, AUTH_UID, {"action": "check"}, seconds=5)
        check(
            result
            == {"sender": sha256(self.session.payer.address.encode()).hexdigest()},
            "wallet_changed",
        )

    async def _stock(
        self, balance: int, kind: ServiceKind
    ) -> tuple[Stock, Policy, int]:
        async with self.shop.engine.begin() as db:
            version = await current(db, sandbox=False)
            rules = version.active()
            stock = await inventory(db, LIVE_WALLET)
            remaining = _remaining(rules, await used(db, wallet=LIVE_WALLET))
        await self.rates.stock_alert(stock, rules, balance)
        check(
            stock.nano > 0
            and stock.cost > 0
            and stock.nano >= stock.held
            and balance >= stock.available(0),
            "balance",
        )
        check(rules.auto_nano > 0 and rules.products[kind].enabled, "limit")
        return stock, rules, remaining

    async def ready(self, kind: ServiceKind, service: Service) -> tuple[str, ...]:
        try:
            self.session.connection.check()
        except Exception:  # noqa: BLE001
            return ("session",)
        try:
            await self._signer()
        except Exception:  # noqa: BLE001
            return ("signer",)
        try:
            _, _, balance = await self._wallet()
        except Exception:  # noqa: BLE001
            return ("wallet",)
        try:
            stock, rules, remaining = await self._stock(balance, kind)
            limits = rules.products[kind]
            options = (limits.min_units,) if kind == "stars" else (3, 6, 12)
            cap = self._fee_cap()
            maximum = min(
                stock.available(rules.direct.reserve_nano), remaining, balance
            )
            check(maximum > cap, "balance")
        except Exception:  # noqa: BLE001
            return ("inventory", "policy")
        try:
            rate = await self.rates.get(rules.direct.refresh_minutes)
        except Exception:  # noqa: BLE001
            return ("rate",)
        # فعال بودن خدمت یعنی وجود حداقل یک گزینه. گزارش خصوصی همه را
        # جدا می‌سنجد و صدور نیز تنها با قیمت و کنترل همان گزینه ممکن است.
        issue = "policy"
        for units in options:
            if limits.min_units <= units <= limits.max_units:
                try:
                    nano = await service.probe_price(kind, units)
                except Exception:  # noqa: BLE001 - رد یک دوره، بدون تفسیر موفقیت سایر دوره‌ها
                    issue = "rate"
                    continue
                _, issue = _price(
                    kind, units, nano, cap, balance, stock, rules, rate, remaining
                )
                if not issue:
                    return ()
        return ("policy" if issue in ("limit", "fee_toman") else issue,)

    @staticmethod
    def _fee_cap() -> int:
        cap = int(os.environ["MARKET_FEE_CAP_NANO"])
        check(0 < cap < 2**63, "limit")
        return cap

    async def capacity(self, product: Product, nano: int, reserve: int) -> Policy:
        self.session.connection.check()
        await self._signer()
        _, _, balance = await self._wallet()
        stock, rules, remaining = await self._stock(balance, product.kind)
        rules.limits(product)
        check(
            0 < reserve <= self._fee_cap()
            and 0 < nano
            and nano + reserve
            <= min(balance, stock.available(rules.direct.reserve_nano), remaining),
            "balance",
        )
        self.session.connection.check()
        return rules

    async def price(self, product: Product, nano: int) -> tuple[Offer, int]:
        cap = self._fee_cap()
        rules = await self.capacity(product, nano, cap)
        rate = await self.rates.get(rules.direct.refresh_minutes)
        self.session.connection.check()
        return rate.offer(nano, cap)

    async def estimate(
        self, invoice: Invoice, expected: InvoiceExpectation
    ) -> tuple[dict[str, object], int, int, int]:
        message = strict_message(invoice, expected)
        checked = int(time.time())
        raw, seqno, _ = await self._wallet()
        check(checked <= time.time() < invoice.valid_until, "clock")
        body = _unsigned(message, seqno, invoice.valid_until)
        result = await self._rpc(
            _post, "estimateFee", self.session.payer.address, 6, body
        )
        check(checked <= time.time() < min(checked + 60, invoice.valid_until), "clock")
        fee, storage = _fee_parts(result)
        return raw, fee, storage, checked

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
            key = (
                await db.execute(
                    text("""
              SELECT a.order_id FROM shop.fragment_audit a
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
            ).scalar_one()
            plan = await committed(
                db, self.shop, self.data, key, self.session.payer.address
            )
            CustomerSupplier(self.session.payer, self).verify_packet(plan, packet)
            check(
                await db.scalar(
                    text("""
               SELECT EXISTS(SELECT FROM shop.fragment_audit a JOIN shop.order_events e USING(order_id)
                 WHERE a.order_id=:key AND a.reason='customer_sign' AND e.state='unknown'
                 AND a.detail->>'digest'=encode(e.reference,'hex')
                 AND (e.detail->>'customer_valid_until')::bigint=:expires)
               AND NOT EXISTS(SELECT FROM shop.fragment_audit WHERE order_id=:key
                     AND reason IN ('customer_broadcast','customer_void'))
            """),
                    {"key": key, "expires": plan.invoice.valid_until},
                ),
                "order",
            )
            await audit(
                db, self.shop.owner_id, key, "customer_broadcast", {"digest": digest}
            )
        self.session.connection.check()
        plan.check(int(time.time()))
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


class Broker:
    def __init__(self, runtime: Runtime):
        self.runtime = runtime
        self.rates = Rates(runtime.shop)
        self.provider: ProductionProvider | None = None

    def _provider(self, session: ServerSession) -> ProductionProvider:
        if not self.provider or self.provider.session is not session:
            self.provider = ProductionProvider(
                self.runtime.shop, session, self.runtime.intents.data, self.rates
            )
        return self.provider

    async def inspect(self, username: str | None) -> dict[str, object]:
        """فقط برای سوکت خصوصی نشست. از ربات در دسترس نیست، حتی در تولید."""
        runtime = self.runtime
        check(runtime.intents.customer_orders and not runtime.intents.sandbox, "scope")
        async with runtime.shop.engine.begin() as db:
            check(not (await control(db)).quarantine, "scope")
            version = await current(db, sandbox=False)
            stock = await inventory(db, LIVE_WALLET)
            draft = version.draft()
            remaining = (
                _remaining(draft.limits, await used(db, wallet=LIVE_WALLET))
                if draft.limits
                else None
            )
        direct = draft.direct
        session = runtime.monitor.session if runtime.monitor else None
        issues = []
        balance = rate = cap = None
        signing = wallet_issue = rate_issue = None
        try:
            address, signing = await purchase_wallet()
            if session:
                check(session.payer.address == address, "wallet_changed")
        except Exception:  # noqa: BLE001 - جزئیات مرزهای بیرونی محرمانه است.
            issues.append("signer")
        else:
            try:
                raw = (
                    await self._provider(session)._rpc(
                        _post, "getAddressInformation", address, 6
                    )
                    if session
                    else await _post("getAddressInformation", address, 6)
                )
                wallet, observed = _check_wallet(address, raw)
                check(not session or wallet.payer == session.payer, "wallet_changed")
                balance = observed
            except Exception as exc:  # noqa: BLE001
                issues.append("wallet")
                code = exc.reason if isinstance(exc, Unavailable) else "response"
                wallet_issue = {
                    "expired": "stale",
                    "offline": "offline",
                    "server": "offline",
                    "blocked": "limited",
                    "limited": "limited",
                    "changed": "changed",
                }.get(code, "response")
        try:
            rate = await self.rates.get(direct.refresh_minutes, inspect=True)
        except Exception:  # noqa: BLE001
            issues.append("rate")
            rate_issue = self.rates.issue
        try:
            cap = ProductionProvider._fee_cap()
        except Exception:  # noqa: BLE001
            issues.append("fee_cap")
        if not version.value:
            issues.append("policy")
        if (
            stock.nano <= stock.held
            or stock.cost <= 0
            or balance is not None
            and balance < stock.available(0)
        ):
            issues.append("inventory")
        free = stock.available(direct.reserve_nano)
        result = {
            "signer": "signer" not in issues,
            "signing": signing,
            "wallet": balance is not None,
            "balance_nano": balance,
            "stock_nano": stock.nano,
            "held_nano": stock.held,
            "cost_toman": stock.cost,
            "free_nano": free,
            "reserve_nano": direct.reserve_nano,
            "auto_nano": draft.limits.auto_nano if draft.limits else None,
            "order_nano": draft.limits.order_nano if draft.limits else None,
            "low_nano": direct.low_nano,
            "low": free <= direct.low_nano
            or (balance is not None and balance < stock.available(0)),
            "wallet_issue": wallet_issue,
            "rate_issue": rate_issue,
            "rate": rate is not None,
            "rate_toman": rate.rate_toman if rate else None,
            "rate_at": rate.rate_at if rate else None,
            "policy": version.value is not None and not version.paused,
            "policy_issue": "paused" if version.value and version.paused else None,
            "fee_cap": cap is not None,
            "fee_cap_nano": cap,
            "remaining_nano": remaining,
        }
        estimates = []
        service = Service(session, runtime.intents) if session else None
        stars = draft.products.get("stars", OFF)
        for kind, units in (
            ("stars", stars.min_units if stars.enabled else 50),
            ("premium", 3),
            ("premium", 6),
            ("premium", 12),
        ):
            limits = draft.products.get(kind, OFF)
            errors = issues.copy()
            price = total = recipient = None
            if not limits.enabled:
                errors.append("disabled")
            elif not limits.min_units <= units <= limits.max_units:
                errors.append("limit")
            if not service or session.connection.state != Readiness.READY:
                errors.append("session")
            else:
                if username:
                    try:
                        await service.resolve_customer(Product(kind, username, units))
                        recipient = True
                    except Exception:  # noqa: BLE001
                        recipient = False
                        errors.append("recipient")
                try:
                    price = await service.probe_price(kind, units)
                except Exception:  # noqa: BLE001
                    errors.append("price")
                if not errors:
                    total, issue = _price(
                        kind,
                        units,
                        price,
                        cap,
                        balance,
                        stock,
                        version.value,
                        rate,
                        remaining,
                    )
                    if issue:
                        errors.append(issue)
            # برآورد خصوصی در توقف، مجوز صدور یا خرید نیست.
            if version.value and version.paused:
                errors.append("paused")
            row = {
                "units": units,
                "price_nano": price,
                "sale_toman": total,
                "recipient": recipient,
                "issues": errors,
            }
            result["stars" if kind == "stars" else f"premium_{units}"] = row
            estimates.append(row)
        # زمان خواندن چهار گزینه ممکن است از مهلت باقی‌ماندهٔ نرخ بگذرد.
        if rate and not rate.rate_at <= time.time() < rate.valid_until:
            result.update(rate=False, rate_issue="rate", rate_toman=None, rate_at=None)
            for row in estimates:
                row["sale_toman"] = None
                if "rate" not in row["issues"]:
                    row["issues"].append("rate")
        result["session"] = bool(
            session and session.connection.state == Readiness.READY
        )
        return result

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
        provider = self._provider(session)
        service = Service(session, runtime.intents)
        if action == "ready":
            return {
                "kind": kind,
                "issues": list(await provider.ready(kind, service)),
            }
        market = Market(
            runtime.shop,
            service,
            CustomerSupplier(session.payer, provider),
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
            proposal = await market.quote(product, myself=uid)
            check(proposal.current(time.time(), sandbox=False), "price")
            return asdict(proposal)
        check(
            query.keys() == {"action", "key"}
            and action in {"verify", "process", "follow"},
            "scope",
        )
        key = UUID(query["key"])
        check(str(key) == query["key"] and key.int != 0, "order")
        # پیگیری حتی در توقف فروش ادامه دارد و هرگز از process عبور نمی‌کند.
        worker = market.worker()
        if action == "verify":
            async with runtime.shop.engine.begin() as db:
                account = await worker.account(db, key)
                sale = await worker.sales.read(account, key)
                check(sale.order.state == Stage.QUOTED, "order")
                (await control(db)).scope(runtime.shop, sale.order.user_id).require(
                    False, sale.sales_revision
                )
                await worker.sales.recheck(db, await current(db, sandbox=False), sale)
            await market.verify(sale)
            await provider.capacity(sale.product, sale.nano, sale.offer.reserve)
            return {"key": str(key), "verified": True}
        stage = await (
            market.follow(worker, key)
            if action == "follow"
            else market.process(worker, key)
        )
        return {"stage": stage.value}


async def main() -> None:
    shop, data = production("market_broker")
    try:
        await wait_database(shop)
        profiles = Profiles(
            STATE, await asyncio.to_thread(_credential), f"profile:v1:{shop.owner_id}"
        )
        runtime = Runtime(shop, profiles, customer=data)
        broker = Broker(runtime)
        runtime.inspection = broker.inspect
        async with asyncio.TaskGroup() as tasks:
            tasks.create_task(runtime.run())
            tasks.create_task(broker.rates.run())
            tasks.create_task(serve(BROKER, APP_UID, broker.handle))
    finally:
        await shop.engine.dispose()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except Exception:  # noqa: BLE001 - توقف بدون ثبت دادهٔ عملیاتی
        raise SystemExit(1) from None
