"""بخش محدود و بدون امضای fragment-api-py 14.7.0، اثر S1qwy با مجوز MIT."""

import base64
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import ClassVar, Literal

from app.ton_address import account_id as friendly_account

Kind = Literal["stars", "premium", "giveaway_stars", "giveaway_premium"]
STARS_GIVEAWAY_PACKAGES = frozenset(
    {
        500,
        1_000,
        1_500,
        2_500,
        5_000,
        10_000,
        25_000,
        35_000,
        50_000,
        100_000,
        150_000,
        500_000,
        1_000_000,
    }
)
MAX_MESSAGES = 255  # WalletV5R1
_MAX_AMOUNT = 2**63 - 1
_MAX_RESPONSE = 1_048_576


def _integer(value: object, low: int, high: int) -> int:
    if type(value) is not int or not low <= value <= high:
        raise ValueError("Out of range")
    return value


def _digits(value: object, maximum: int) -> int:
    if isinstance(value, str) and re.fullmatch(r"[1-9][0-9]{0,18}", value):
        value = int(value)
    return _integer(value, 1, maximum)


def telegram_user_id(value: object) -> int:
    """فقط برای مقایسه در مرز پاسخ خارجی. داده اصلی بازنویسی نمی‌شود."""
    return _digits(value, 2**52 - 1)


@dataclass(frozen=True, slots=True)
class Product:
    kind: Kind
    target: str = field(repr=False)
    amount: int
    winners: int | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.target, str) or not re.fullmatch(
            r"[A-Za-z][A-Za-z0-9_]{0,31}", self.target
        ):
            raise ValueError("Expected a resolved public username")
        _integer(self.amount, 1, 10_000_000)
        if self.kind in ("premium", "giveaway_premium"):
            if self.amount not in (3, 6, 12):
                raise ValueError("Invalid Premium term")
        elif self.kind == "stars":
            _integer(self.amount, 50, 10_000_000)
        elif (
            self.kind != "giveaway_stars" or self.amount not in STARS_GIVEAWAY_PACKAGES
        ):
            raise ValueError("Invalid product or Stars package")
        if self.kind == "giveaway_stars":
            _integer(self.winners, 1, min(self.amount // 100, 10_000))
        elif self.kind == "giveaway_premium":
            _integer(self.winners, 1, 24_000)
        elif self.winners is not None:
            raise ValueError("Unexpected winners")


def account_id(address: str) -> bytes:
    """همان شناسه ۳۳ بایتی فاز چهارم برای سنجش برابری، بدون بازنویسی پیام."""
    if isinstance(address, str) and re.fullmatch(r"0:[a-fA-F0-9]{64}", address):
        raw = bytes.fromhex(address[2:])
        if any(raw):
            return b"\0" + raw
    return friendly_account(address, testnet=False)


def _binary(value: object) -> bytes | None:
    if value is None:
        return None
    if not isinstance(value, str) or not re.fullmatch(
        r"(?:[A-Za-z0-9+/]+|[A-Za-z0-9_-]+)={0,2}", value
    ):
        raise ValueError("Invalid binary data")
    try:
        result = base64.b64decode(
            value + "=" * (-len(value) % 4), altchars=b"-_", validate=True
        )
    except ValueError:
        raise ValueError("Invalid binary encoding") from None
    canonical = base64.b64encode(result).decode()
    normalized = value.replace("-", "+").replace("_", "/")
    if normalized not in (canonical, canonical.rstrip("=")):
        raise ValueError("Noncanonical binary data")
    return result


@dataclass(frozen=True, slots=True, repr=False)
class Message:
    address: str
    amount: int
    payload: bytes | None
    state_init: bytes | None


def _message(row: object) -> Message:
    if (
        not isinstance(row, dict)
        or row.keys() - {"address", "amount", "payload", "stateInit", "state_init"}
        or {"stateInit", "state_init"} <= row.keys()
        or not isinstance(row.get("address"), str)
    ):
        raise ValueError("Unsupported TON message")
    account_id(row["address"])
    return Message(
        row["address"],
        _digits(row.get("amount"), _MAX_AMOUNT),
        _binary(row.get("payload")),
        _binary(row.get("stateInit", row.get("state_init"))),
    )


def _object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    data = dict(pairs)
    if len(data) != len(pairs):
        raise ValueError("Duplicate field")
    return data


def _invalid_number(value: str) -> int:
    raise ValueError("Expected exact numbers")


def decode_response(encoded: bytes) -> dict[str, object]:
    if not isinstance(encoded, bytes) or len(encoded) > _MAX_RESPONSE:
        raise ValueError("Invalid response size")
    try:
        data = json.loads(
            encoded.decode("utf-8"),
            object_pairs_hook=_object,
            parse_float=_invalid_number,
            parse_constant=_invalid_number,
        )
    except (ValueError, RecursionError):
        raise ValueError("Invalid response") from None
    if not isinstance(data, dict) or not data:
        raise ValueError("Invalid response type")
    return data


def request_id(value: object) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[a-zA-Z0-9_:-]{1,256}", value):
        raise ValueError("Invalid request reference")
    return value


@dataclass(frozen=True, slots=True, repr=False)
class Invoice:
    product: Product
    req_id: str
    sender_address: str
    payment_nanoton: int
    gas_reserve_nanoton: int
    _source: bytes
    valid_until: int = field(init=False)
    messages: tuple[Message, ...] = field(init=False)
    fee_nanoton: ClassVar[int] = 0

    @property
    def raw(self) -> dict[str, object]:
        """هیچ مرجعی به فاکتور یا فهرست پیام قابل تغییر بیرون نمی‌رود."""
        return decode_response(self._source)

    @property
    def required_nanoton(self) -> int:
        return sum(m.amount for m in self.messages) + self.gas_reserve_nanoton

    def __post_init__(self) -> None:
        request_id(self.req_id)
        sender = account_id(self.sender_address)
        _integer(self.payment_nanoton, 1, _MAX_AMOUNT)
        _integer(self.gas_reserve_nanoton, 0, _MAX_AMOUNT)
        raw = self.raw
        inner = raw.get("transaction")
        confirm = raw.get("confirm_params", {})
        if (
            not isinstance(self.product, Product)
            or not isinstance(inner, dict)
            or not isinstance(confirm, dict)
            or raw.get("evm")
            or raw.get("error")
            or raw.get("ok", True) is not True
            or raw.get("payment_method", "ton") != "ton"
            or inner.get("network", "-239") != "-239"
            or any(
                obj.get(key, self.req_id) != self.req_id
                for obj in (raw, confirm)
                for key in ("id", "req_id")
            )
            or account_id(inner.get("from", self.sender_address)) != sender
            or {"validUntil", "valid_until"} <= inner.keys()
        ):
            raise ValueError("Invoice mismatch")
        valid_until = _digits(
            inner.get("validUntil", inner.get("valid_until")), 2**32 - 1
        )
        rows = inner.get("messages")
        if not isinstance(rows, list) or not 1 <= len(rows) <= MAX_MESSAGES:
            raise ValueError("Invalid V5R1 message count")
        messages = tuple(_message(row) for row in rows)
        if (
            not self.payment_nanoton
            <= sum(m.amount for m in messages)
            <= _MAX_AMOUNT - self.gas_reserve_nanoton
        ):
            raise ValueError("Invalid invoice amount")
        object.__setattr__(self, "valid_until", valid_until)
        object.__setattr__(self, "messages", messages)


def prepare_transaction(
    transaction_data: Mapping[str, object],
    *,
    product: Product,
    req_id: str,
    sender_address: str,
    payment_nanoton: int,
    now: int,
    gas_reserve_nanoton: int = 0,
) -> Invoice:
    """برگرفته از utils/wallet.py. هر پیام اصلی حفظ می‌شود. کارمزد داخلی صفر است."""
    try:
        source = json.dumps(
            dict(transaction_data), allow_nan=False, separators=(",", ":")
        ).encode()
    except (TypeError, ValueError, RecursionError):
        raise ValueError("Invalid invoice") from None
    invoice = Invoice(
        product, req_id, sender_address, payment_nanoton, gas_reserve_nanoton, source
    )
    if invoice.valid_until <= _integer(now, 0, 2**32 - 1):
        raise ValueError("Expired invoice")
    return invoice


@dataclass(frozen=True, slots=True, repr=False)
class Batch:
    invoices: tuple[Invoice, ...]
    fee_nanoton: ClassVar[int] = 0

    @property
    def messages(self) -> tuple[Message, ...]:
        return tuple(m for invoice in self.invoices for m in invoice.messages)

    @property
    def valid_until(self) -> int:
        return min(invoice.valid_until for invoice in self.invoices)

    @property
    def payment_nanoton(self) -> int:
        return sum(invoice.payment_nanoton for invoice in self.invoices)

    @property
    def gas_reserve_nanoton(self) -> int:
        return max(invoice.gas_reserve_nanoton for invoice in self.invoices)

    @property
    def required_nanoton(self) -> int:
        return sum(m.amount for m in self.messages) + self.gas_reserve_nanoton


def combine_prepared(invoices: Sequence[Invoice], *, now: int) -> Batch:
    """بدون حذف آخرین پیام، تجمیع هزینه یا افزودن پیام تازه."""
    batch = Batch(tuple(invoices))
    if (
        not 1 <= len(batch.invoices) <= MAX_MESSAGES
        or not all(isinstance(i, Invoice) for i in batch.invoices)
        or len({i.req_id for i in batch.invoices}) != len(batch.invoices)
        or len({account_id(i.sender_address) for i in batch.invoices}) != 1
        or len(batch.messages) > MAX_MESSAGES
        or batch.valid_until <= _integer(now, 0, 2**32 - 1)
        or batch.required_nanoton > _MAX_AMOUNT
    ):
        raise ValueError("Invalid invoice batch")
    return batch
