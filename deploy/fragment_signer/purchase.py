"""آماده‌سازی خصوصی خرید مالک. فقط ۵۰ استارز برای حساب احراز شده."""

import json
import time
from dataclasses import asdict, dataclass
from hashlib import sha256
from uuid import UUID

from ton_core import Cell, WalletMessage

from app.fragment_intents import Intents
from app.fragment_source import Invoice, Product, account_id, prepare_transaction
from app.fragment_source.client import Payer
from app.fragment_source.inspection import (
    FeeEstimate,
    InvoiceExpectation,
    InvoiceReview,
    inspect_invoice,
    invoice_digest,
)
from app.fragment_source.service import Quote, Service
from app.fragment_source.session import Identity, ServerSession
from deploy.fragment_review import (
    ToncenterEstimate,
    _amount,
    _message,
    _post,
    _wallet,
    destinations,
    normalize_payer,
    signing_body,
)

from . import Stop

WALLET = UUID("21878eed-c693-507f-a2b0-d9026f3a9663")


def check(condition: bool, reason: str) -> None:
    if not condition:
        raise Stop(reason)


def digest(data: object) -> bytes:
    encoded = json.dumps(data, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return sha256(b"fragment:owner:stars:v1:" + encoded.encode()).digest()


@dataclass(frozen=True, slots=True, repr=False)
class Scope:
    actor: int
    order_id: UUID
    payment_id: UUID
    wallet: UUID
    sender_hash: bytes
    identity_hash: bytes
    destination_hash: bytes
    cap: int
    fee_cap: int

    def match(self, identity: Identity, product: Product) -> None:
        check(
            self.wallet == WALLET
            and self.order_id != self.payment_id
            and self.payment_id.int != 0
            and self.order_id.int != 0
            and type(self.actor) is int
            and self.actor > 0
            and type(self.cap) is int
            and type(self.fee_cap) is int
            and 0 < self.fee_cap < self.cap < 2**63,
            "scope",
        )
        check(
            product.kind == "stars"
            and product.amount == 50
            and product.winners is None,
            "product",
        )
        check(
            self.identity_hash == digest([identity.telegram_id, product.target]),
            "recipient",
        )
        check(
            normalize_payer(identity.payer) == identity.payer
            and self.sender_hash == sha256(account_id(identity.payer.address)).digest(),
            "sender",
        )
        check(
            any(
                self.destination_hash == sha256(account_id(d)).digest()
                for d in destinations()
            ),
            "destination",
        )


def strict_message(invoice: Invoice, expected: InvoiceExpectation) -> WalletMessage:
    tx = invoice.raw["transaction"]
    check(
        isinstance(tx, dict) and tx.get("network") == "-239",
        "network_explicit_required",
    )
    invoice_digest(invoice, expected)
    message = _message(invoice)
    # بازسازی کامل BOC برای جلوگیری از پذیرش سلول یا داده الحاقی حتی در تک‌سلول.
    payload = invoice.messages[0].payload
    if not payload:
        raise Stop("payload")
    body = Cell.one_from_boc(payload)
    check(
        any(
            payload == body.to_boc(has_idx=i, hash_crc32=c)
            for i in (True, False)
            for c in (True, False)
        ),
        "message_container",
    )
    return message


def strict_body(invoice: Invoice, expected: InvoiceExpectation, seqno: int) -> Cell:
    check(type(seqno) is int and 0 < seqno < 2**32 - 1, "seqno")
    return signing_body(strict_message(invoice, expected), seqno, invoice.valid_until)


@dataclass(frozen=True, slots=True, repr=False)
class Plan:
    scope: Scope
    identity: Identity
    invoice: Invoice
    expected: InvoiceExpectation
    estimate: FeeEstimate
    seqno: int
    synced: int
    balance: int

    def validate(self, now: int) -> InvoiceReview:
        s, q = self.scope, self.expected
        s.match(self.identity, q.product)
        check(
            q.payment == s.payment_id
            and q.telegram_id == self.identity.telegram_id
            and q.sender_address == self.identity.payer.address
            and q.allowed_destinations == destinations()
            and q.fee_limit_nanoton == s.fee_cap
            and q.total_limit_nanoton == s.cap,
            "scope",
        )
        strict_body(self.invoice, q, self.seqno)
        result = inspect_invoice(self.invoice, q, self.estimate, now=now)
        check(
            sha256(account_id(result.messages[0].address)).digest()
            == s.destination_hash,
            "destination",
        )
        check(
            type(self.balance) is int
            and result.maximum_total_nanoton <= self.balance < 2**63,
            "balance",
        )
        check(
            type(self.synced) is int
            and 0 < self.synced <= now
            and self.estimate.valid_until
            <= min(self.synced, self.estimate.checked_at) + 60
            and self.estimate.valid_until <= self.invoice.valid_until,
            "stale",
        )
        return result

    def commitment(self, revision: int, total: int, replacement: int) -> str:
        return digest(
            [
                str(self.scope.order_id),
                str(self.scope.payment_id),
                self.scope.actor,
                str(WALLET),
                self.estimate.digest.hex(),
                self.estimate.fee_nanoton,
                self.estimate.valid_until,
                self.estimate.checked_at,
                self.synced,
                self.balance,
                self.seqno,
                revision,
                total,
                replacement,
                strict_body(self.invoice, self.expected, self.seqno).hash.hex(),
            ]
        ).hex()

    def sealed_data(self) -> str:
        # خروجی فقط برای رمزگذاری در همان تراکنش ثبت سفارش.
        return json.dumps(
            {
                "identity": asdict(self.identity),
                "raw": self.invoice.raw,
                "req_id": self.invoice.req_id,
                "product": asdict(self.invoice.product),
                "recipient": self.expected.recipient,
                "payment": self.invoice.payment_nanoton,
                "reserve": self.invoice.gas_reserve_nanoton,
                "fee": self.estimate.fee_nanoton,
                "checked": self.estimate.checked_at,
                "expires": self.estimate.valid_until,
                "seqno": self.seqno,
                "synced": self.synced,
                "balance": self.balance,
            },
            separators=(",", ":"),
        )

    @classmethod
    def restore(cls, scope: Scope, data: str) -> "Plan":
        fields = json.loads(data)
        identity = Identity(
            fields["identity"]["telegram_id"], Payer(**fields["identity"]["payer"])
        )
        item = Product(**fields["product"])
        invoice = prepare_transaction(
            fields["raw"],
            product=item,
            req_id=fields["req_id"],
            sender_address=identity.payer.address,
            payment_nanoton=fields["payment"],
            gas_reserve_nanoton=fields["reserve"],
            now=0,
        )
        expected = InvoiceExpectation(
            scope.payment_id,
            item,
            identity.telegram_id,
            fields["recipient"],
            invoice.req_id,
            identity.payer.address,
            destinations(),
            fields["payment"],
            scope.fee_cap,
            scope.cap,
        )
        fee = FeeEstimate(
            invoice_digest(invoice, expected),
            fields["fee"],
            fields["checked"],
            fields["expires"],
        )
        plan = cls(
            scope,
            identity,
            invoice,
            expected,
            fee,
            fields["seqno"],
            fields["synced"],
            fields["balance"],
        )
        plan.validate(max(plan.synced, fee.checked_at))
        return plan

    async def refresh(self, rpc_timeout: float) -> None:
        # قبل از قفل پایگاه. در زمان قفل، مهلت همان شاهد دوباره سنجیده می‌شود.
        self.validate(int(time.time()))
        info = await _post(
            "getAddressInformation", self.identity.payer.address, rpc_timeout
        )
        current = _wallet(self.identity.payer.address, info)
        now = int(time.time())
        check(
            current.payer == self.identity.payer
            and current.seqno == self.seqno
            and self.synced <= current.synced <= now
            and _amount(info.get("balance")) == self.balance,
            "wallet_changed",
        )
        self.validate(now)


async def capture(
    scope: Scope,
    session: ServerSession,
    intents: Intents,
    product: Product,
    *,
    ttl: int,
    interval: float,
    rpc_timeout: float,
) -> Plan:
    """فقط پس از رضایت مالک برای استعلام. هیچ فاکتوری از بازبینی‌های قبلی وارد نمی‌شود."""
    scope.match(session.identity, product)
    check(scope.actor == intents.actor, "owner")
    service = Service(session, intents, recheck_price=True)
    recipient = await service.resolve_self(product)
    price = await session.price(product)
    check(price + scope.fee_cap <= scope.cap, "limit")
    quote = Quote(
        scope.payment_id,
        product,
        session.identity.telegram_id,
        recipient,
        destinations(),
        price,
        scope.fee_cap,
        scope.cap,
    )
    estimator = ToncenterEstimate(session.identity, quote, ttl, interval, rpc_timeout)
    plan: Plan | None = None

    async def evaluate(invoice: Invoice, binding: bytes) -> FeeEstimate:
        nonlocal plan
        expected = InvoiceExpectation(
            scope.payment_id,
            product,
            quote.telegram_id,
            recipient,
            invoice.req_id,
            session.payer.address,
            quote.allowed_destinations,
            price,
            scope.fee_cap,
            scope.cap,
        )
        check(invoice_digest(invoice, expected) == binding, "invoice")
        strict_message(invoice, expected)
        check(
            sha256(account_id(invoice.messages[0].address)).digest()
            == scope.destination_hash,
            "destination",
        )
        fees, wallet, balance = await estimator.evaluate(invoice, binding)
        plan = Plan(
            scope,
            session.identity,
            invoice,
            expected,
            fees,
            wallet.seqno,
            wallet.synced,
            _amount(balance),
        )
        return fees

    report = await service.review_once(quote, evaluate)
    if plan is None or plan.validate(int(time.time())) != report:
        raise Stop("invoice")
    return plan
