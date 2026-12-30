"""یک نویسنده، یک حساب و یک صف اعلان در دامنهٔ همان فرایند."""

import asyncio
import json
import os
import time
from contextlib import suppress
from pathlib import Path

from pydantic import SecretStr
from sqlalchemy import text

from app.access import _validate_user_id
from app.fragment_connection_notice import ConnectionNotices
from app.fragment_intents import Intents
from app.fragment_review import ReviewOrders, review_products
from app.fragment_source import Product
from app.fragment_source.client import ReviewError, _principal
from app.fragment_source.connection import Connection, Readiness, Unavailable
from app.fragment_source.live import LiveIdentity
from app.fragment_source.monitor import Monitor
from app.fragment_source.oauth import OAuthError, telegram
from app.fragment_source.ownership import WalletError
from app.fragment_source.service import Service
from app.fragment_source.session import Answer, Challenge, Identity, ServerSession
from app.fragment_source.transport import Wire
from app.fragment_source.vault import Vault, _credential
from app.private_data import PrivateData
from app.shop import Shop
from deploy.fragment_live import PREMIUM_REVIEW, bridge
from deploy.fragment_live.console import SOCKET, Console
from deploy.fragment_live.profile import STATE, Profile, Profiles, credential
from deploy.fragment_review import ToncenterEstimate, destinations, resolve_payer

_TON_DIGITS = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩٫", "01234567890123456789.")
_MAX_NANO = 2**63 - 1


def _ton(nano: int) -> str:
    return f"{nano // 10**9}.{nano % 10**9:09d}".rstrip("0").rstrip(".")


async def _amount(
    console: Console, label: str, *, minimum: int = 1, maximum: int = _MAX_NANO
) -> int:
    """فقط خطای ورودی عددی قابل اصلاح است. هیچ درخواست شبکه‌ای تکرار نمی‌شود."""
    if not 0 < minimum <= maximum <= _MAX_NANO:
        raise Unavailable("changed")
    while True:
        value = await console.ask(label)
        try:
            nano = _principal(value.translate(_TON_DIGITS))
        except Unavailable as exc:
            if exc.reason != "response":
                raise
            await console.send(
                "Enter a positive TON amount with up to 9 decimal places, e.g. 0.1."
            )
            continue
        if nano < minimum:
            await console.send(f"Minimum total for this option is {_ton(minimum)} TON.")
        elif nano > maximum:
            await console.send("The total is out of range. Enter a lower fee limit.")
        else:
            return nano


async def _target(console: Console, *, lookup: bool) -> str:
    if not lookup:
        await console.send(
            "Unsigned quotes only. No payment. For a fee estimate, TON Center will "
            "receive the public wallet address, destination, amount and unsigned reference. "
            "Enter your username to agree, or press Ctrl+C to cancel."
        )
    while True:
        username = (
            await console.ask("Telegram username of the connected account (without @)")
        ).removeprefix("@")
        if not username:
            raise Unavailable("changed")
        try:
            Product("stars", username, 50)
        except ValueError:
            await console.send("Invalid username. Use letters, digits and underscores.")
        else:
            return username


class Runtime:
    def __init__(
        self, shop: Shop, profiles: Profiles, *, customer: PrivateData | None = None
    ):
        self.shop = shop
        self.profiles = profiles
        self.intents = (
            Intents(shop, customer, shop.owner_id, customer_orders=True, sandbox=False)
            if customer is not None
            else Intents(
                shop,
                PrivateData(SecretStr(credential("intents.key"))),
                shop.trial_owner_id,
            )
        )
        self.notices = ConnectionNotices(shop)
        self.lock = asyncio.Lock()
        self.profile: Profile | None = None
        self.monitor: Monitor | None = None
        self.subject: LiveIdentity | None = None
        self.interval = int(os.environ["CHECK_INTERVAL"])
        self.stage = "start"
        self.last = 0

    async def activate(self, profile: Profile) -> None:
        identity = profile.identity
        payer = identity.payer
        vault = await Vault.from_service(
            STATE, telegram_id=identity.telegram_id, address=payer.address
        )
        control = Connection(
            timeout=float(os.environ["REQUEST_TIMEOUT"]),
            spacing=float(os.environ["REQUEST_SPACING"]),
            rate_floor=float(os.environ["RATE_FLOOR"]),
            on_stop=self.notices,
        )
        wire = Wire(control, vault)
        subject = LiveIdentity(identity, wire, profile.binding)
        session = ServerSession(
            wire,
            identity,
            identify=subject,
            device=profile.device,
            lifetime=int(os.environ["SESSION_TTL"]),
            approval_timeout=int(os.environ["APPROVAL_TIMEOUT"]),
        )
        self.profile, self.subject = profile, subject
        self.monitor = Monitor(session, self.notices, interval=self.interval)

    async def enroll(self, console: Console) -> None:
        self.stage = "account"
        user = int(
            await console.ask("Numeric Telegram ID of the dedicated Fragment account")
        )
        _validate_user_id(user)
        address = await console.ask("Public address of the V5R1 purchase wallet")
        app = await console.ask("Choose a wallet app from " + ", ".join(bridge.BRIDGES))
        if app not in bridge.BRIDGES:
            raise Unavailable("session")
        self.stage = "v5r1"
        payer = await resolve_payer(
            address, timeout=float(os.environ["REQUEST_TIMEOUT"])
        )
        profile = Profile(Identity(user, payer), app)
        await self.profiles.store(profile)
        await self.activate(profile)

    async def login(self, console: Console, refresh: bool) -> None:
        if not self.monitor or not self.subject or not self.profile:
            raise Unavailable("session")
        subject, profile = self.subject, self.profile
        session = self.monitor.session
        if not refresh and session.connection.state == Readiness.READY:
            raise Unavailable("changed")
        device = None

        async def approve(challenge: Challenge) -> Answer:
            nonlocal device
            self.stage = "wallet_approval"
            answer = await bridge.connect(
                subject.wire, challenge, session.payer, profile.wallet, console.qr
            )
            await console.send("پاسخ کیف دریافت شد", "clear")
            self.stage = "wallet_verification"
            device = answer.device
            return answer

        async def oauth() -> str:
            self.stage = "telegram_approval"
            result = await telegram(
                subject.wire, profile.identity.telegram_id, console.qr
            )
            await console.send("پاسخ امضاشده تلگرام تایید شد", "clear")
            self.stage = "fragment_login"
            subject.oauth_verified = True
            return result

        if not refresh:
            subject.binding = ""
            subject.oauth_verified = False
        self.stage = "challenge"
        async with self.notices.monitor(session.connection):
            if refresh:
                await session.connect("refresh", wallet=approve)
            else:
                await session.connect("login", wallet=approve, telegram=oauth)
            if not device or not subject.binding:
                await session.revoke()
                raise OAuthError("fragment_binding")
            profile.binding = subject.binding
            profile.device = dict(device)
            try:
                await self.profiles.store(profile)
            except BaseException:
                await session.revoke()
                raise
            self.last = int(time.time())

    async def reviews(
        self,
        console: Console,
        *,
        lookup: bool,
        second_round: bool = False,
        premium_once: bool = False,
    ) -> None:
        if not self.monitor:
            raise Unavailable("session")
        session = self.monitor.session
        session.connection.check()
        service = Service(
            session,
            self.intents,
            recheck_price=True,
            unsigned_mainnet_estimator=ToncenterEstimate,
        )
        orders = ReviewOrders(
            service,
            self.intents,
            session.identity,
            second_round=second_round,
            premium_once=premium_once,
        )
        self.stage = "review_config"
        source = os.environ.get("REVIEW_TARGET_SOURCE", "prompt")
        if source not in ("prompt", "history"):
            raise Unavailable("changed")
        if premium_once:
            if source != "history":
                raise Unavailable("changed")
        elif source == "history":
            # سابقه رضایت تازه برای ارسال اطلاعات به برآوردگر نیست.
            lookup = True
        configured = "" if lookup else os.environ.get("REVIEW_FEE_LIMIT_TON", "")
        automatic = _principal(configured) if configured else None
        if (second_round or premium_once) and not lookup and automatic is None:
            raise Unavailable("changed")
        if second_round:
            await console.send(
                "Round 2 · Status only"
                if lookup
                else "Round 2 · Unsigned quotes only · No payment"
            )
        if automatic is not None:
            await console.send(
                f"Review limits in TON. Network fee up to {_ton(automatic)}. "
                "Total up to the displayed price plus this fee limit."
            )
        if source == "history":
            self.stage = "review_history"
            products = await orders.saved_products()
            if premium_once:
                if len(products) != 1 or (products[0].kind, products[0].amount) != (
                    "premium",
                    3,
                ):
                    raise Unavailable("changed")
                await console.send("Saved account · Premium 3 months · No payment")
                await console.send("TON Center · Unsigned fee estimate only")
            else:
                await console.send("Saved account · Status only · No payment")
        else:
            self.stage = "username"
            products = review_products(await _target(console, lookup=lookup))
        async with self.notices.monitor(session.connection):
            for product in products:
                self.stage = f"{product.kind}_{product.amount}"
                status = await orders.lookup(product)
                if lookup or status != "new":
                    await console.send(f"{self.stage} {status}")
                    continue
                item = self.stage
                self.stage = f"{item}_price"
                price = await session.price(product)
                await console.send(f"{item}  {_ton(price)} TON")
                self.stage = f"{item}_fee"
                if automatic is not None:
                    fee = automatic
                    total = price + fee
                    if total > _MAX_NANO:
                        raise Unavailable("changed")
                    await console.send(f"{item} maximum total {_ton(total)} TON")
                else:
                    fee = await _amount(
                        console,
                        "Network fee limit in TON, e.g. 0.1",
                        maximum=_MAX_NANO - price,
                    )
                    self.stage = f"{item}_total"
                    total = await _amount(
                        console,
                        f"Total review limit in TON, minimum {_ton(price + fee)}",
                        minimum=price + fee,
                    )
                self.stage = f"{item}_review"
                result = await orders.review(
                    product,
                    price=price,
                    allowed_destinations=destinations(),
                    fee_limit=fee,
                    total_limit=total,
                    estimator=lambda q: ToncenterEstimate(
                        session.identity,
                        q,
                        ttl=int(os.environ["FEE_TTL"]),
                        interval=float(os.environ["FEE_INTERVAL"]),
                        timeout=float(os.environ["FEE_TIMEOUT"]),
                    ),
                )
                await console.send(json.dumps(result.summary()))
                if result.review:
                    for msg in result.review.messages:
                        await console.send(
                            f"Private destination  {msg.address}  {msg.amount_nanoton} nTON"
                        )

    def status(self) -> str:
        if not self.monitor:
            return (
                "session_setup_required"
                if self.intents.customer_orders
                else "owner_setup_required"
            )
        mode = "customer-gated" if self.intents.customer_orders else "off"
        return f"{self.monitor.session.connection.state.value} checked={self.last} payments={mode}"

    async def execute(self, console: Console, action: str) -> None:
        if self.intents.customer_orders and action not in {
            "status",
            "check",
            "refresh",
            "login",
            "revoke",
        }:
            raise Unavailable("changed")
        if action == "status":
            await console.send(self.status(), "ok")
            return
        if self.lock.locked():
            await console.send("busy", "failed")
            return
        async with self.lock:
            self.stage = "setup"
            if action == "login" and self.monitor is None:
                await self.enroll(console)
            if not self.monitor:
                raise Unavailable("session")
            session = self.monitor.session
            if action == "owner_session":
                from deploy.fragment_live.owner_bridge import serve
                from deploy.fragment_signer import Stop

                self.stage = "owner_session"
                try:
                    async with self.notices.monitor(session.connection):
                        await serve(console, session, self.intents)
                except Stop as exc:
                    safe = {
                        "scope",
                        "wallet_changed",
                        "price",
                        "balance",
                        "limit",
                        "product",
                        "sender",
                        "recipient",
                        "owner",
                        "destination",
                        "network",
                        "seqno",
                        "payload",
                        "message_container",
                        "packet",
                        "order",
                        "session",
                        "receipt",
                    }
                    reason = str(exc) if str(exc) in safe else "owner_rejected"
                    await console.send(f"stopped owner_session {reason}", "failed")
                return
            if action in ("login", "refresh"):
                await self.login(console, action == "refresh")
            elif action == "revoke":
                await session.revoke()
                await self.notices.flush()
            elif action == "check":
                self.stage = "identity"
                async with self.notices.monitor(session.connection):
                    if session.connection.state == Readiness.READY:
                        await session.heartbeat()
                    else:
                        await session.connect("restore")
                    self.last = int(time.time())
            elif action == PREMIUM_REVIEW:
                if os.environ.get("REVIEW_PREMIUM_ONCE") != "approved":
                    await console.send(
                        "stopped review_config approval_required", "failed"
                    )
                    return
                await self.reviews(console, lookup=False, premium_once=True)
            elif action in ("review", "lookup", "review2", "lookup2"):
                if (
                    action == "review2"
                    and os.environ.get("REVIEW_SECOND_ROUND") != "approved"
                ):
                    await console.send("stopped review2 approval_required", "failed")
                    return
                await self.reviews(
                    console,
                    lookup=action in ("lookup", "lookup2"),
                    second_round=action in ("review2", "lookup2"),
                )
            else:
                raise Unavailable("changed")
            await console.send(self.status(), "ok")

    async def handle(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        console = Console(reader, writer)
        try:
            async with asyncio.timeout(900):
                action = (await asyncio.wait_for(reader.readline(), 5)).decode().strip()
                await self.execute(console, action)
        except Exception as exc:  # noqa: BLE001 - فقط مرحله و دلیل ثابت مجازند
            reason: str = exc.reason if isinstance(exc, Unavailable) else "unavailable"
            if isinstance(exc, (WalletError, OAuthError, ReviewError)):
                reason = exc.code
            with suppress(ConnectionError):
                await console.send(f"stopped {self.stage} {reason}", "failed")
        finally:
            writer.close()
            with suppress(ConnectionError):
                await writer.wait_closed()

    async def run(self) -> None:
        async with self.profiles.writer():
            profile = await self.profiles.read()
            if profile:
                await self.activate(profile)
                if self.monitor:
                    await self.monitor.tick()
                    if self.monitor.session.connection.state == Readiness.READY:
                        self.last = int(time.time())
            await asyncio.to_thread(SOCKET.unlink, missing_ok=True)
            server = await asyncio.start_unix_server(self.handle, SOCKET, limit=65536)
            async with server:
                while True:
                    async with self.shop.engine.connect() as db:
                        await db.execute(text("SELECT 1"))
                    await asyncio.to_thread(Path("/tmp/monitor").touch)
                    if (
                        self.monitor
                        and not self.lock.locked()
                        and time.time() - self.last >= self.interval
                    ):
                        async with self.lock:
                            state = await self.monitor.tick()
                            self.last = int(time.time())
                            if state != Readiness.READY:
                                self.last = 0
                    await asyncio.sleep(min(self.interval, 15))


async def monitor(shop: Shop) -> None:
    profiles = Profiles(
        STATE, await asyncio.to_thread(_credential), f"profile:v1:{shop.trial_owner_id}"
    )
    runtime = await asyncio.to_thread(Runtime, shop, profiles)
    await runtime.run()
