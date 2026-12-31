"""آماده‌سازی خصوصی خرید مالک. فقط ۵۰ استارز برای حساب احراز شده."""

import json
import time
from dataclasses import asdict, dataclass
from hashlib import sha256
from typing import Any
from uuid import UUID

from nacl.signing import VerifyKey
from ton_core import (
    Cell,
    ExternalMessage,
    NetworkGlobalID,
    SignatureDomain,
    WalletMessage,
    begin_cell,
)

from app.fragment_intents import Intents
from app.fragment_source import (
    Invoice,
    Product,
    account_id,
    decode_response,
)
from app.fragment_source.client import Payer
from app.fragment_source.confirmation import validate_confirmation
from app.fragment_source.connection import Unavailable
from app.fragment_source.inspection import (
    FeeEstimate,
    InvoiceExpectation,
    InvoiceReview,
    inspect_payment,
    network_source,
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
    payment_evidence,
    signing_body,
)

from . import Stop
from .fee_policy import valid_storage, within_authorization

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
    validate_confirmation(invoice, expected=expected)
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
    check(type(seqno) is int and 0 <= seqno < 2**32 - 1, "seqno")
    return signing_body(strict_message(invoice, expected), seqno, invoice.valid_until)


def verified_body_hash(body: Cell, payer: Payer, packet: bytes) -> bytes:
    """بازسازی پاکت V5R1 و تطبیق امضا روی بدنهٔ مورد انتظار کارگزار."""
    check(type(packet) is bytes and 96 <= len(packet) <= 4096, "packet")
    root = Cell.one_from_boc(packet)
    header = root.begin_parse()
    check(header.load_uint(4) == 8, "packet")
    check(header.load_address() is not None and header.load_uint(6) == 0, "packet")
    signed = header.to_cell()
    check(len(signed.bits) == 642 and len(signed.refs) == 1, "packet")
    reader = signed.begin_parse()
    reader.load_uint(130)
    signature = reader.load_bytes(64)
    data = SignatureDomain(NetworkGlobalID.MAINNET).data_to_sign(body.hash)
    VerifyKey(bytes.fromhex(payer.public_key)).verify(data, signature)
    canonical = begin_cell().store_cell(body).store_bytes(signature).end_cell()
    wire = ExternalMessage(dest=payer.address, body=canonical).serialize()
    check(wire.to_boc() == packet and signed.hash == canonical.hash, "packet")
    return bytes(signed.hash)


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
    storage_fee: int | None = None

    @property
    def network(self) -> str:
        return "-239"

    @property
    def network_source(self) -> str:
        return network_source(self.invoice)

    def validate(self, now: int) -> InvoiceReview:
        s, q = self.scope, self.expected
        check(
            valid_storage(self.estimate.fee_nanoton, self.storage_fee), "fee_components"
        )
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
        evidence = payment_evidence(
            self.invoice,
            q,
            self.identity.payer,
            seqno=self.seqno,
            synced=self.synced,
            balance=self.balance,
        )
        result = inspect_payment(self.invoice, q, self.estimate, evidence, now=now)
        check(
            sha256(account_id(result.messages[0].address)).digest()
            == s.destination_hash,
            "destination",
        )
        return result

    def commitment(self, revision: int, total: int, replacement: int) -> str:
        return digest(
            [
                str(self.scope.order_id),
                str(self.scope.payment_id),
                self.scope.actor,
                str(WALLET),
                self.network,
                self.network_source,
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
                *([] if self.storage_fee is None else [self.storage_fee]),
            ]
        ).hex()

    def sealed_data(self) -> str:
        # خروجی فقط برای رمزگذاری در همان تراکنش ثبت سفارش.
        return json.dumps(
            {
                "identity": asdict(self.identity),
                "source": self.invoice._source.decode("utf8"),
                "req_id": self.invoice.req_id,
                "product": asdict(self.invoice.product),
                "recipient": self.expected.recipient,
                "payment": self.invoice.payment_nanoton,
                "reserve": self.invoice.gas_reserve_nanoton,
                "fee": self.estimate.fee_nanoton,
                "storage_fee": self.storage_fee,
                "checked": self.estimate.checked_at,
                "expires": self.estimate.valid_until,
                "seqno": self.seqno,
                "synced": self.synced,
                "balance": self.balance,
                "network": self.network,
                "network_source": self.network_source,
                "payment_digest": self.estimate.digest.hex(),
            },
            separators=(",", ":"),
        )

    @classmethod
    def restore(cls, scope: Scope, data: str) -> "Plan":
        fields: dict[str, Any] = decode_response(data.encode())
        check(
            fields.get("network") == "-239"
            and isinstance(fields.get("payment_digest"), str),
            "network",
        )
        identity = Identity(
            fields["identity"]["telegram_id"], Payer(**fields["identity"]["payer"])
        )
        item = Product(**fields["product"])
        invoice = Invoice(
            _source=fields["source"].encode("utf8"),
            product=item,
            req_id=fields["req_id"],
            sender_address=identity.payer.address,
            payment_nanoton=fields["payment"],
            gas_reserve_nanoton=fields["reserve"],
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
        check(fields.get("network_source") == network_source(invoice), "network")
        fee = FeeEstimate(
            bytes.fromhex(str(fields["payment_digest"])),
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
            fields.get("storage_fee"),
        )
        plan.validate(max(plan.synced, fee.checked_at))
        return plan

    async def reestimate(
        self, *, ttl: int, interval: float, rpc_timeout: float
    ) -> "Plan":
        """فقط تمدید اطلاعات فنی فاکتور معتبر. سفارش یا مرجع تازه ایجاد نمی‌شود."""
        self.validate(max(self.synced, self.estimate.checked_at))
        if int(time.time()) >= self.invoice.valid_until:
            raise Unavailable("expired")
        q = self.expected
        quote = Quote(
            q.payment,
            q.product,
            q.telegram_id,
            q.recipient,
            q.allowed_destinations,
            q.payment_nanoton,
            q.fee_limit_nanoton,
            q.total_limit_nanoton,
        )
        result = await _priced(
            self.scope,
            self.invoice,
            q,
            ToncenterEstimate(self.identity, quote, ttl, interval, rpc_timeout),
        )
        check(
            result.synced >= self.synced
            and result.seqno >= self.seqno
            and result.estimate.checked_at >= self.estimate.checked_at,
            "wallet_changed",
        )
        return result

    def change_reason(self, other: "Plan") -> str | None:
        """مقایسهٔ دو برنامهٔ اعتبارسنجی‌شده، حتی هنگام بازیابی بعد از انقضا."""
        if (self.scope, self.identity, self.invoice, self.expected) != (
            other.scope,
            other.identity,
            other.invoice,
            other.expected,
        ):
            return "invoice_changed"
        if self.seqno != other.seqno:
            return "seqno_changed"
        if self.balance != other.balance:
            return "balance_changed"
        if (
            self.synced > other.synced
            or self.estimate.checked_at > other.estimate.checked_at
        ):
            return "wallet_stale"
        if not within_authorization(
            self.estimate.fee_nanoton,
            self.storage_fee,
            other.estimate.fee_nanoton,
            other.storage_fee,
            self.scope.fee_cap,
        ):
            return "fee_changed"
        return None

    def permits_update(self, other: "Plan") -> bool:
        self.validate(max(self.synced, self.estimate.checked_at))
        other.validate(int(time.time()))
        return self.change_reason(other) is None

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


async def _priced(
    scope: Scope,
    invoice: Invoice,
    expected: InvoiceExpectation,
    estimator: ToncenterEstimate,
) -> Plan:
    strict_message(invoice, expected)
    check(
        sha256(account_id(invoice.messages[0].address)).digest()
        == scope.destination_hash,
        "destination",
    )
    fees, wallet, balance, storage = await estimator.evaluate_payment(invoice, expected)
    plan = Plan(
        scope,
        estimator.identity,
        invoice,
        expected,
        fees,
        wallet.seqno,
        wallet.synced,
        _amount(balance),
        storage,
    )
    plan.validate(int(time.time()))
    return plan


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
    invoice, expected = await service.prepare_once(quote)
    session.connection.check()
    plan = await _priced(scope, invoice, expected, estimator)
    session.connection.check()
    check(session.identity == plan.identity, "session")
    return plan
