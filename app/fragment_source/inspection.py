"""بازبینی خصوصی پیش‌فاکتور بدون امضا، رزرو، ارسال یا مجوز تسویه."""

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
    telegram_id: int
    recipient: str
    req_id: str
    sender_address: str
    allowed_destinations: tuple[str, ...]
    payment_nanoton: int
    fee_limit_nanoton: int
    total_limit_nanoton: int


@dataclass(frozen=True, slots=True, repr=False)
class FeeEstimate:
    """نتیجه موفق شبیه‌سازی مستقل برای همین اثر و تمام پیام‌ها، فقط هزینه شبکه."""

    digest: bytes
    fee_nanoton: int
    checked_at: int
    valid_until: int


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
    telegram_id: int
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


def _positive(value: int) -> bool:
    return type(value) is int and 0 < value < 2**63


def _validate(invoice: Invoice, expected: InvoiceExpectation) -> None:
    product = expected.product
    if (
        not isinstance(expected.payment, UUID)
        or not expected.payment.int
        or not _positive(expected.telegram_id)
        or not isinstance(expected.recipient, str)
        or not re.fullmatch("[!-~]{1,512}", expected.recipient)
        or not isinstance(product, Product)
        or product.kind not in ("stars", "premium")
        or (product.kind == "stars" and product.amount != 50)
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
        raise ReviewError("invoice", "network", "changed")
    if "from" not in transaction:
        raise ReviewError("invoice", "sender", "changed")
    confirmation = raw.get("confirm_params", {})
    if not isinstance(confirmation, dict) or not (
        (raw.keys() | confirmation.keys()) & {"id", "req_id"}
    ):
        raise ReviewError("invoice", "reference", "changed")
    for obj in (raw, confirmation):
        _check_echo(obj, product, expected.recipient)
        _check_recipient(obj, expected.telegram_id)


def invoice_digest(invoice: Invoice, expected: InvoiceExpectation) -> bytes:
    """اثر تطبیق برای شبیه‌ساز. به تنهایی اعتبار مقصد یا داده باینری را اثبات نمی‌کند."""
    _validate(invoice, expected)
    context = asdict(expected)
    context["payment"] = expected.payment.hex
    context["gas_reserve"] = invoice.gas_reserve_nanoton
    # ترتیب تمام پیام‌ها و قالب اصلی مقادیر از جمله مقصد، مبلغ و داده حفظ می‌شود.
    encoded = json.dumps(
        [context, invoice.raw], sort_keys=True, separators=(",", ":")
    ).encode()
    return sha256(b"fragment:invoice-review:v1:" + encoded).digest()


def inspect_invoice(
    invoice: Invoice,
    expected: InvoiceExpectation,
    estimate: FeeEstimate,
    *,
    now: int,
    previous: InvoiceReview | None = None,
) -> InvoiceReview:
    """در هر بازبینی، هزینه و انقضا را دوباره کنترل کنید. تغییر گزارش نیاز به بررسی تازه دارد."""
    digest = invoice_digest(invoice, expected)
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
    )
    if previous is not None and previous != result:
        raise ReviewError("invoice", "previous", "changed")
    return result
