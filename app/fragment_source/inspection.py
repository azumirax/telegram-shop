"""تطبیق فاکتور و تفکیک شاهد برآورد غیرمالی از تعهد هزینه خرید."""

import json
import re
from dataclasses import asdict, dataclass, replace
from hashlib import sha256
from uuid import UUID

from app.fragment_source import Invoice, Product, account_id
from app.fragment_source.client import ReviewError, _check_echo, _check_recipient
from app.fragment_source.connection import Unavailable


@dataclass(frozen=True, slots=True, repr=False)
class InvoiceExpectation:
    """از قصد ثبت‌شده، گیرنده احرازشده و سیاست مستقل. از خود فاکتور ساخته نشود."""

    payment: UUID
    product: Product
    telegram_id: int | None
    recipient: str
    req_id: str
    sender_address: str
    allowed_destinations: tuple[str, ...]
    payment_nanoton: int
    fee_limit_nanoton: int
    total_limit_nanoton: int
    customer_token: bool = False


@dataclass(frozen=True, slots=True, repr=False)
class MainnetEvidence:
    """فقط برای تخمین بدون امضا، پس از تطبیق قرارداد عمومی V5R1 در شبکه اصلی."""

    network: str
    sender: str
    synced_at: int
    seqno: int
    scope: bytes


@dataclass(frozen=True, slots=True, repr=False)
class FeeEstimate:
    """نتیجه موفق شبیه‌سازی مستقل برای همین اثر و تمام پیام‌ها، فقط هزینه شبکه."""

    digest: bytes
    fee_nanoton: int
    checked_at: int
    valid_until: int
    mainnet: MainnetEvidence | None = None
    storage_fee: int | None = None


@dataclass(frozen=True, slots=True, repr=False)
class MessageReview:
    address: str
    amount_nanoton: int
    payload_hash: bytes | None
    state_init_hash: bytes | None


@dataclass(frozen=True, slots=True, repr=False)
class InvoiceReview:
    payment: UUID
    product: Product
    telegram_id: int | None
    sender_address: str
    messages: tuple[MessageReview, ...]
    payment_nanoton: int
    messages_nanoton: int
    fee_nanoton: int
    estimated_total_nanoton: int
    fee_limit_nanoton: int
    maximum_total_nanoton: int
    invoice_expires: int
    review_expires: int
    digest: bytes
    network_from_wallet: bool = False


def _positive(value: int) -> bool:
    return type(value) is int and 0 < value < 2**63


def _validate(
    invoice: Invoice,
    expected: InvoiceExpectation,
    *,
    allow_implicit: bool = False,
    purchase: bool = False,
) -> None:
    product = expected.product
    if (
        not isinstance(expected.payment, UUID)
        or not expected.payment.int
        or not (
            purchase
            and expected.customer_token is True
            and expected.telegram_id is None
            or expected.customer_token is False
            and expected.telegram_id is not None
            and _positive(expected.telegram_id)
        )
        or not isinstance(expected.recipient, str)
        or not re.fullmatch("[!-~]{1,512}", expected.recipient)
        or not isinstance(product, Product)
        or product.kind not in ("stars", "premium")
        or (not purchase and product.kind == "stars" and product.amount != 50)
        or invoice.product != product
        or invoice.req_id != expected.req_id
        or invoice.payment_nanoton != expected.payment_nanoton
        or invoice.fee_nanoton != 0
        or not all(
            _positive(n)
            for n in (
                expected.payment_nanoton,
                expected.fee_limit_nanoton,
                expected.total_limit_nanoton,
            )
        )
        or invoice.gas_reserve_nanoton > expected.fee_limit_nanoton
        or not isinstance(expected.allowed_destinations, tuple)
        or not expected.allowed_destinations
    ):
        raise ReviewError("invoice", "expectation", "changed")
    try:
        # تطبیق فیلدهای مشتق شده با منبع اصلی پیش از استفاده در گزارش.
        if invoice != replace(invoice):
            raise ValueError
    except ValueError:
        raise ReviewError("invoice", "integrity", "changed") from None
    try:
        sender = account_id(expected.sender_address)
        if account_id(invoice.sender_address) != sender:
            raise ValueError
    except ValueError:
        raise ReviewError("invoice", "sender", "changed") from None
    try:
        allowed = {account_id(a) for a in expected.allowed_destinations}
        if any(
            account_id(m.address) not in allowed or account_id(m.address) == sender
            for m in invoice.messages
        ):
            raise ValueError
    except ValueError:
        raise ReviewError("invoice", "destination", "changed") from None
    raw = invoice.raw
    transaction = raw["transaction"]
    if not isinstance(transaction, dict) or transaction.keys() - {
        "from",
        "network",
        "messages",
        "validUntil",
        "valid_until",
    }:
        raise ReviewError("invoice", "fields", "changed")
    if transaction.get("network") != "-239":
        if "from" not in transaction:
            raise ReviewError("invoice", "network_sender", "changed")
        if not allow_implicit or "network" in transaction:
            raise ReviewError("invoice", "network", "changed")
    if "from" not in transaction:
        raise ReviewError("invoice", "sender", "changed")
    confirmation = raw.get("confirm_params", {})
    if not isinstance(confirmation, dict) or not (
        (raw.keys() | confirmation.keys()) & {"id", "req_id"}
    ):
        raise ReviewError("invoice", "reference", "changed")
    for obj in (raw, confirmation):
        if any(
            field in obj and obj[field] != "-239"
            for field in ("network", "chain", "network_id", "global_id")
        ):
            raise ReviewError("invoice", "network", "changed")
        _check_echo(obj, product, expected.recipient)
        _check_recipient(obj, expected.telegram_id)


def invoice_digest(invoice: Invoice, expected: InvoiceExpectation) -> bytes:
    """اثر تطبیق برای شبیه‌ساز. به تنهایی اعتبار مقصد یا داده باینری را اثبات نمی‌کند."""
    _validate(invoice, expected)
    return _digest(invoice, expected, b"fragment:invoice-review:v1:")


def estimate_scope(invoice: Invoice, expected: InvoiceExpectation) -> bytes:
    """کنترل تمام شرایط دیگر، پیش از استعلام کیف. این اثر مجوز پرداخت نیست."""
    inner = invoice.raw["transaction"]
    if not isinstance(inner, dict) or "network" in inner:
        return invoice_digest(invoice, expected)
    _validate(invoice, expected, allow_implicit=True)
    return _digest(invoice, expected, b"fragment:unsigned-estimate:v1:-239:")


def network_source(invoice: Invoice) -> str:
    """فقط مبنای انتخاب شبکه، بدون اعطای مجوز و بدون تغییر در داده اصلی."""
    tx = invoice.raw["transaction"]
    if not isinstance(tx, dict) or "from" not in tx:
        raise ReviewError("invoice", "network_sender", "changed")
    if "network" not in tx:
        return "connected_v5r1_mainnet"
    if tx["network"] != "-239":
        raise ReviewError("invoice", "network", "changed")
    return "transaction_mainnet"


def payment_scope(invoice: Invoice, expected: InvoiceExpectation) -> bytes:
    """تعهد اولیه خرید. پذیرش قطعی نیازمند شاهد کیف، کارمزد و زمان است."""
    _validate(invoice, expected, allow_implicit=True, purchase=True)
    return _digest(
        invoice,
        expected,
        b"fragment:payment:v1:-239:" + network_source(invoice).encode() + b":",
    )


@dataclass(frozen=True, slots=True, repr=False)
class PaymentEvidence:
    """از همان استعلام مستقل قرارداد و همان پیام اصلی ورودی تخمین هزینه."""

    network: str
    sender: str
    public_key: str
    code_hash: str
    wallet_id: int
    seqno: int
    synced: int
    balance: int
    body_hash: str

    def digest(
        self,
        invoice: Invoice,
        expected: InvoiceExpectation,
        *,
        fee: int,
        checked: int,
        expires: int,
        storage_fee: int | None = None,
    ) -> bytes:
        if (
            self.network != "-239"
            or self.sender != expected.sender_address
            or type(self.wallet_id) is not int
            or not 0 <= self.wallet_id < 2**32
            or any(
                not isinstance(value, str) or not re.fullmatch(r"[a-f0-9]{64}", value)
                for value in (self.code_hash, self.public_key, self.body_hash)
            )
            or type(self.seqno) is not int
            or not 0 <= self.seqno < 2**32 - 1
            or not all(
                _positive(value)
                for value in (self.synced, self.balance, fee, checked, expires)
            )
            or not max(checked, self.synced)
            < expires
            <= min(checked + 60, self.synced + 60, invoice.valid_until)
        ):
            raise ReviewError("estimate", "network", "changed")
        # دستگاه آفلاین بدون فاکتور خام نیز باید این بخش را مستقل بازسازی کند.
        terms = {
            "network_source": network_source(invoice),
            "payment_id": str(expected.payment),
            "username": expected.product.target,
            "telegram_id": expected.telegram_id,
            "req_id": expected.req_id,
            "amount": expected.payment_nanoton,
            "fee_cap": expected.fee_limit_nanoton,
            "cap": expected.total_limit_nanoton,
        }
        # اثر مجوزهای پیشین، فاقد تفکیک کارمزد، بدون تغییر می‌ماند.
        if storage_fee is not None:
            if type(storage_fee) is not int or not 0 <= storage_fee < fee:
                raise ReviewError("estimate", "fee", "changed")
            terms["storage_fee"] = storage_fee
        body = json.dumps(
            [asdict(self), terms, fee, checked, expires],
            sort_keys=True,
            separators=(",", ":"),
        ).encode()
        return sha256(
            b"fragment:payment-v5r1:v1:" + payment_scope(invoice, expected) + body
        ).digest()


def inspect_payment(
    invoice: Invoice,
    expected: InvoiceExpectation,
    estimate: FeeEstimate,
    evidence: PaymentEvidence,
    *,
    now: int,
) -> InvoiceReview:
    """پیش از امضا و پس از بازیابی، اثر اصلی با وضعیت قرارداد و پیام بازسازی شود."""
    if (
        not isinstance(estimate, FeeEstimate)
        or estimate.mainnet is not None
        or not isinstance(evidence, PaymentEvidence)
        or not _positive(now)
        or not _positive(evidence.synced)
        or evidence.synced > now
    ):
        raise ReviewError("estimate", "network", "changed")
    binding = evidence.digest(
        invoice,
        expected,
        fee=estimate.fee_nanoton,
        checked=estimate.checked_at,
        expires=estimate.valid_until,
        storage_fee=estimate.storage_fee,
    )
    result = _report(
        invoice,
        expected,
        estimate,
        binding,
        now=now,
        from_wallet=network_source(invoice) == "connected_v5r1_mainnet",
    )
    if result.maximum_total_nanoton > evidence.balance:
        raise ReviewError("invoice", "total", "changed")
    return result


def _digest(invoice: Invoice, expected: InvoiceExpectation, prefix: bytes) -> bytes:
    context = asdict(expected)
    # تعهدهای پیشین و مسیر مالک باید عیناً همان اثر نسخهٔ قبلی را بدهند.
    if not expected.customer_token:
        context.pop("customer_token")
    context["payment"] = expected.payment.hex
    context["gas_reserve"] = invoice.gas_reserve_nanoton
    # ترتیب تمام پیام‌ها و قالب اصلی مقادیر از جمله مقصد، مبلغ و داده حفظ می‌شود.
    encoded = json.dumps(
        [context, invoice.raw], sort_keys=True, separators=(",", ":")
    ).encode()
    return sha256(prefix + encoded).digest()


def mainnet_estimate_digest(
    evidence: MainnetEvidence, checked_at: int, valid_until: int
) -> bytes:
    """اثر مجزای شاهد شبکه، همان فاکتور و مهلت بررسی."""
    body = json.dumps(
        [
            evidence.network,
            evidence.sender,
            evidence.synced_at,
            evidence.seqno,
            checked_at,
            valid_until,
        ],
        separators=(",", ":"),
    ).encode()
    return sha256(b"fragment:unsigned-v5r1:v1:" + evidence.scope + body).digest()


def _verified_digest(
    invoice: Invoice, expected: InvoiceExpectation, estimate: FeeEstimate, now: int
) -> bytes:
    evidence = estimate.mainnet
    inner = invoice.raw["transaction"]
    if (
        not isinstance(evidence, MainnetEvidence)
        or not isinstance(inner, dict)
        or "network" in inner
        or evidence.network != "-239"
        or evidence.sender != expected.sender_address
        or type(evidence.scope) is not bytes
        or evidence.scope != estimate_scope(invoice, expected)
        or type(evidence.seqno) is not int
        or not 0 <= evidence.seqno < 2**32 - 1
        or not all(
            _positive(n)
            for n in (
                evidence.synced_at,
                estimate.checked_at,
                estimate.valid_until,
                now,
            )
        )
        or not max(evidence.synced_at, estimate.checked_at)
        <= now
        < estimate.valid_until
        or estimate.valid_until > min(evidence.synced_at, estimate.checked_at) + 60
        or estimate.valid_until > invoice.valid_until
    ):
        raise ReviewError("estimate", "network", "changed")
    return mainnet_estimate_digest(evidence, estimate.checked_at, estimate.valid_until)


def inspect_invoice(
    invoice: Invoice,
    expected: InvoiceExpectation,
    estimate: FeeEstimate,
    *,
    now: int,
    previous: InvoiceReview | None = None,
    unsigned_mainnet: bool = False,
) -> InvoiceReview:
    """در هر بازبینی، هزینه و انقضا را دوباره کنترل کنید. تغییر گزارش نیاز به بررسی تازه دارد."""
    if unsigned_mainnet is True and isinstance(estimate, FeeEstimate):
        digest = _verified_digest(invoice, expected, estimate, now)
    else:
        digest = invoice_digest(invoice, expected)
        if isinstance(estimate, FeeEstimate) and estimate.mainnet is not None:
            raise ReviewError("estimate", "network", "changed")
    return _report(
        invoice,
        expected,
        estimate,
        digest,
        now=now,
        from_wallet=unsigned_mainnet is True,
        previous=previous,
    )


def _report(
    invoice: Invoice,
    expected: InvoiceExpectation,
    estimate: FeeEstimate,
    digest: bytes,
    *,
    now: int,
    from_wallet: bool,
    previous: InvoiceReview | None = None,
) -> InvoiceReview:
    if (
        not isinstance(estimate, FeeEstimate)
        or type(estimate.digest) is not bytes
        or estimate.digest != digest
    ):
        raise ReviewError("estimate", "digest", "changed")
    if not _positive(estimate.fee_nanoton):
        raise ReviewError("estimate", "fee", "changed")
    if estimate.fee_nanoton > expected.fee_limit_nanoton:
        raise ReviewError("estimate", "limit", "changed")
    if (
        not all(_positive(n) for n in (estimate.checked_at, now, estimate.valid_until))
        or not estimate.checked_at
        <= now
        < min(invoice.valid_until, estimate.valid_until)
        or (previous is not None and now >= previous.review_expires)
    ):
        raise Unavailable("expired")
    amounts = sum(m.amount for m in invoice.messages)
    # ذخیره و اصل در جمع دوباره وارد نمی‌شوند. سقف کارمزد شامل کل ذخیره است.
    maximum = amounts + expected.fee_limit_nanoton
    if maximum > expected.total_limit_nanoton:
        raise ReviewError("invoice", "total", "changed")
    result = InvoiceReview(
        payment=expected.payment,
        product=expected.product,
        telegram_id=expected.telegram_id,
        sender_address=invoice.sender_address,
        messages=tuple(
            MessageReview(
                m.address,
                m.amount,
                sha256(m.payload).digest() if m.payload is not None else None,
                sha256(m.state_init).digest() if m.state_init is not None else None,
            )
            for m in invoice.messages
        ),
        payment_nanoton=invoice.payment_nanoton,
        messages_nanoton=amounts,
        fee_nanoton=estimate.fee_nanoton,
        estimated_total_nanoton=amounts + estimate.fee_nanoton,
        fee_limit_nanoton=expected.fee_limit_nanoton,
        maximum_total_nanoton=maximum,
        invoice_expires=invoice.valid_until,
        review_expires=min(invoice.valid_until, estimate.valid_until),
        digest=digest,
        network_from_wallet=from_wallet,
    )
    if previous is not None and previous != result:
        raise ReviewError("invoice", "previous", "changed")
    return result
