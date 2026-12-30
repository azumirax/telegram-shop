"""یک موتور سفارش با دو مرز تأمین. ربات فقط به سوکت کارگزار واقعی دسترسی دارد."""

import asyncio
import base64
import json
import socket
import stat
import struct
import time
from collections.abc import Mapping
from contextvars import ContextVar
from dataclasses import asdict, dataclass
from hashlib import sha256
from pathlib import Path
from typing import Literal, cast
from uuid import UUID, uuid4

from pydantic import SecretStr
from sqlalchemy import text

from app.fragment_dispatch import Dispatcher, MarketPort
from app.fragment_fulfilment import Chain, Market, Plan
from app.fragment_intents import Intents
from app.fragment_policy import PURCHASE_WALLET, Version
from app.fragment_sales import Offer, Proposal, Recipient, Sale, Sales, simulation
from app.fragment_source import Invoice, Product, decode_response, telegram_user_id
from app.fragment_source.client import Payer
from app.fragment_source.connection import Connection, Unavailable
from app.fragment_source.inspection import (
    FeeEstimate,
    InvoiceExpectation,
    PaymentEvidence,
)
from app.fragment_source.service import Service
from app.fragment_source.session import Identity, ServerSession
from app.orders import Stage
from app.private_data import PrivateData
from app.shop import Shop
from app.ton_sales import Stock, inventory

type ServiceKind = Literal["stars", "premium"]
SERVICES: tuple[ServiceKind, ...] = ("stars", "premium")
BROKER = "/run/starino-market/broker.sock"
APP_UID = 10001
_LIMIT = 16384
ISSUES = frozenset(
    {
        "broker",
        "session",
        "signer",
        "wallet",
        "inventory",
        "rate",
        "recipient",
        "policy",
        "production",
    }
)


def peer(writer: asyncio.StreamWriter) -> int:
    """شناسهٔ فرایند را کرنل لینوکس تعیین می‌کند، نه درخواست."""
    sock = writer.get_extra_info("socket")
    size = struct.calcsize("3i")
    return int(
        struct.unpack(
            "3i", sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, size)
        )[1]
    )


async def request(
    path: str, uid: int, message: dict[str, object], *, seconds: int
) -> dict[str, object]:
    """یک درخواست محدود. پس از قطع ارتباط، درخواست مالی را تکرار نکن."""
    try:
        async with asyncio.timeout(seconds):
            reader, writer = await asyncio.open_unix_connection(path, limit=_LIMIT)
            try:
                if peer(writer) != uid:
                    raise PermissionError
                writer.write(json.dumps(message, allow_nan=False).encode() + b"\n")
                await writer.drain()
                result = decode_response(await reader.readline())
                if not result:
                    raise ValueError
                return result
            finally:
                writer.close()
                await writer.wait_closed()
    except (ValueError, OSError, TypeError):
        raise Unavailable("offline") from None


@dataclass(frozen=True, repr=False)
class RemoteMarket:
    shop: Shop
    data: PrivateData

    @property
    def sandbox(self) -> bool:
        return False

    def worker(self) -> Dispatcher:
        return Dispatcher(
            self.shop,
            Sales(self.data, customer_owner=self.shop.owner_id, sandbox=False),
            self,
        )

    async def _call(self, message: dict[str, object]) -> dict[str, object]:
        if not self.shop.production_allowed:
            raise Unavailable("offline")
        try:
            directory = await asyncio.to_thread(Path(BROKER).parent.lstat)
        except OSError:
            raise Unavailable("offline") from None
        if (
            not stat.S_ISDIR(directory.st_mode)
            or directory.st_uid in {0, APP_UID}
            or directory.st_gid != APP_UID
            or stat.S_IMODE(directory.st_mode) != 0o710
        ):
            raise Unavailable("offline")
        return await request(
            BROKER,
            directory.st_uid,
            message,
            seconds=90 if message["action"] in {"process", "follow"} else 25,
        )

    async def quote(self, product: Product, *, myself: int | None) -> Proposal:
        response = await self._call(
            {"action": "quote", "product": asdict(product), "myself": myself}
        )
        try:
            price = response["price"]
            recipient = response["recipient"]
            expires = response["valid_until"]
            if (
                response["product"] != asdict(product)
                or not isinstance(price, dict)
                or not isinstance(recipient, dict)
                or type(expires) is not int
            ):
                raise ValueError
            user = Recipient(**recipient)
            if user.self_purchase != (myself is not None) or (
                myself is not None
                and user.telegram_id is not None
                and user.telegram_id != myself
            ):
                raise ValueError
            proposal = Proposal(product, user, Offer(**price), expires)
            if not proposal.current(time.time(), sandbox=False):
                raise ValueError
            return proposal
        except (TypeError, KeyError, ValueError):
            raise Unavailable("changed") from None

    async def verify(self, sale: Sale) -> None:
        if sale.order.sandbox or not sale.recipient or sale.order.state != Stage.QUOTED:
            raise PermissionError
        key = str(sale.order.id)
        response = await self._call({"action": "verify", "key": key})
        if response.get("key") != key or response.get("verified") is not True:
            raise Unavailable("recipient")

    async def _stage(self, action: str, worker: Dispatcher, key: UUID) -> Stage:
        if worker.market is not self or worker.shop is not self.shop:
            raise PermissionError
        result = await self._call({"action": action, "key": str(key)})
        stage = result.get("stage")
        if not isinstance(stage, str):
            raise Unavailable("changed")
        return Stage(stage)

    async def process(self, worker: Dispatcher, key: UUID) -> Stage:
        return await self._stage("process", worker, key)

    async def follow(self, worker: Dispatcher, key: UUID) -> Stage:
        return await self._stage("follow", worker, key)


# داده‌های ساختگی فقط روی مرز سرویس بیرونی. بدون شبکه، BOC معتبر یا کلید امضا.
_DESTINATION = "0:" + sha256(b"sandbox:fragment:destination").hexdigest()
_RECIPIENT: ContextVar[int] = ContextVar("sandbox_recipient")


def _digest(label: str, ref: str) -> bytes:
    return sha256(f"sandbox:fragment:{label}:{ref}".encode()).digest()


class _TrialMarket(Market):
    async def quote(self, product: Product, *, myself: int | None) -> Proposal:
        target = int.from_bytes(_digest("friend", product.target.lower())[:6]) + 1
        context = _RECIPIENT.set(myself if myself is not None else target)
        try:
            return await super().quote(product, myself=myself)
        finally:
            _RECIPIENT.reset(context)

    async def verify(self, sale: Sale) -> None:
        if not sale.recipient or sale.recipient.telegram_id is None:
            raise PermissionError
        context = _RECIPIENT.set(sale.recipient.telegram_id)
        try:
            await super().verify(sale)
        finally:
            _RECIPIENT.reset(context)

    async def _send(self, worker: Dispatcher, sale: Sale) -> None:
        if (
            not self.sandbox
            or not sale.order.sandbox
            or not sale.recipient
            or sale.recipient.telegram_id is None
        ):
            raise PermissionError
        context = _RECIPIENT.set(sale.recipient.telegram_id)
        try:
            await super()._send(worker, sale)
        finally:
            _RECIPIENT.reset(context)


class _TrialBoundary:
    def __init__(self, shop: Shop):
        self.shop = shop
        self.payer = Payer(
            "0:" + sha256(PURCHASE_WALLET.bytes).hexdigest(), "23" * 32, "YQ=="
        )
        self.identity = Identity(shop.owner_id, self.payer)
        self.connection = Connection(
            timeout=8, spacing=0.00001, rate_floor=1, on_stop=lambda _: None
        )
        self.connection.authorize(expires_at=2**62)

    async def _price_locked(self, product: Product, *, customer: bool = False) -> int:
        return simulation(product, Stock(1, 1, 0)).nano

    async def call(
        self, page: str, method: str, fields: Mapping[str, str | int]
    ) -> tuple[int, bytes]:
        result: dict[str, object] = {"ok": True}
        if method in {"searchStarsRecipient", "searchPremiumGiftRecipient"}:
            name = str(fields["query"])
            uid = telegram_user_id(_RECIPIENT.get())
            result["found"] = {
                "username": name,
                "recipient": _digest(name, str(uid)).hex(),
                "recipient_id": uid,
            }
        elif method in {
            "initBuyStarsRequest",
            "initGiftPremiumRequest",
            "updateStarsPrices",
        }:
            product = (
                Product("premium", "trial", int(fields["months"]))
                if "months" in fields
                else Product("stars", "trial", int(fields["quantity"]))
            )
            amount = await self._price_locked(product)
            whole, fraction = divmod(amount, 10**9)
            if method == "updateStarsPrices":
                result["cur_price"] = (
                    f'<span class="icon-ton">{whole}<span class="mini-frac">.{fraction:09d}</span></span>'
                )
            else:
                result.update(
                    req_id=f"trial-{amount}-{uuid4().hex}",
                    amount=f"{whole}.{fraction:09d}",
                )
        elif method in {"getBuyStarsLink", "getGiftPremiumLink"}:
            ref = str(fields["id"])
            result.update(
                id=ref,
                transaction={
                    "from": self.payer.address,
                    "network": "-239",
                    "validUntil": int(time.time()) + 150,
                    "messages": [
                        {
                            "address": _DESTINATION,
                            "amount": ref.split("-")[1],
                            "payload": base64.b64encode(
                                _digest("payload", ref)
                            ).decode(),
                        }
                    ],
                },
            )
        elif method in {"updateStarsBuyState", "updatePremiumState"}:
            if "id" in fields:
                result.update(id=fields["id"], mode="done", need_update=False)
        else:
            raise Unavailable("changed")
        return 200, json.dumps(result).encode()

    async def _report_purchase(
        self, product: Product, fields: Mapping[str, str | int]
    ) -> bytes:
        return json.dumps({"id": fields["id"], "ok": True}).encode()

    async def price(self, product: Product, nano: int) -> tuple[Offer, int]:
        async with self.shop.engine.begin() as db:
            offer = simulation(product, await inventory(db, PURCHASE_WALLET))
        if offer.nano != nano:
            raise Unavailable("price_changed")
        return offer, int(time.time()) + 90

    async def preflight(
        self,
        invoice: Invoice,
        expected: InvoiceExpectation,
        *,
        previous: FeeEstimate | None = None,
    ) -> tuple[FeeEstimate, PaymentEvidence]:
        async with self.shop.engine.begin() as db:
            seqno = await db.scalar(
                text("""
                SELECT coalesce(max((detail->>'seqno')::bigint),0)+1
                FROM shop.fragment_audit
                WHERE reason='customer_submit' AND detail->>'wallet'=:wallet
            """),
                {"wallet": str(PURCHASE_WALLET)},
            )
            stock = await inventory(db, PURCHASE_WALLET)
        now = int(time.time())
        proof = PaymentEvidence(
            "-239",
            self.payer.address,
            self.payer.public_key,
            "ab" * 32,
            42,
            seqno,
            now,
            stock.nano,
            _digest("body", invoice.req_id).hex(),
        )
        fee = simulation(invoice.product, stock).fee
        digest = proof.digest(invoice, expected, fee=fee, checked=now, expires=now + 45)
        return FeeEstimate(digest, fee, now, now + 45), proof

    def _packet(self, plan: Plan) -> bytes:
        # سرآیند برای آزمون مرز confirmReq است. بدنهٔ ساختگی BOC قابل پخش نیست.
        return bytes.fromhex("b5ee9c72") + b"trial" + plan.estimate.digest * 3

    async def sign_once(self, plan: Plan) -> bytes:
        return self._packet(plan)

    def verify_packet(self, plan: Plan, packet: bytes) -> bytes:
        if packet != self._packet(plan):
            raise Unavailable("changed")
        return _digest("signed", plan.invoice.req_id)

    async def submit_once(self, packet: bytes) -> None:
        if packet[4:9] != b"trial":
            raise Unavailable("changed")

    async def chain(self, plan: Plan, signed_body: bytes) -> Chain:
        ref = plan.invoice.req_id
        return Chain(
            _digest("source", ref),
            _digest("target", ref),
            signed_body,
            plan.estimate.fee_nanoton,
        )


def build_market(shop: Shop, data_key: SecretStr, *, sandbox: bool) -> MarketPort:
    data = PrivateData(data_key)
    if sandbox is False:
        return RemoteMarket(shop, data)
    if sandbox is not True:
        raise PermissionError
    boundary = _TrialBoundary(shop)
    intents = Intents(shop, data, shop.owner_id, customer_orders=True, sandbox=True)
    return _TrialMarket(
        shop,
        Service(cast(ServerSession, boundary), intents),
        boundary,
        (_DESTINATION,),
        sandbox=True,
    )


async def readiness(
    shop: Shop, data_key: SecretStr, *, sandbox: bool, kind: ServiceKind
) -> tuple[str, ...]:
    if kind not in SERVICES:
        raise ValueError("Unknown product")
    try:
        market = build_market(shop, data_key, sandbox=sandbox)
        if isinstance(market, _TrialMarket):
            market.service.session.connection.check()
            return ()
        if isinstance(market, RemoteMarket):
            if not shop.production_allowed:
                return ("production",)
            reply = await market._call({"action": "ready", "kind": kind})
            failures = reply.get("issues")
            if (
                reply.get("kind") == kind
                and isinstance(failures, list)
                and all(isinstance(item, str) and item in ISSUES for item in failures)
            ):
                return tuple(failures)
    except (OSError, ValueError):
        pass
    return ("broker",)


async def product_status(
    shop: Shop, key: SecretStr, version: Version
) -> dict[ServiceKind, tuple[str, ...]]:
    """فقط خدمات فعالِ همان دامنه را بیرون از تراکنش بررسی کن."""

    async def check(kind: ServiceKind) -> tuple[str, ...]:
        rules = version.value
        if version.paused or not rules or not rules.auto_nano:
            return ("policy",)
        limits = rules.products[kind]
        if not limits.enabled:
            return ("disabled",)
        try:
            limits.check_product(kind)
        except ValueError:
            return ("policy",)
        return await readiness(shop, key, sandbox=version.sandbox, kind=kind)

    results = await asyncio.gather(*(check(kind) for kind in SERVICES))
    return dict(zip(SERVICES, results, strict=True))
