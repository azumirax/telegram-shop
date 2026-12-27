"""امضای کاملا آفلاین V5R1 برای آزمایش. بدون ورودی کلید، سوکت، شبکه و خروجی قابل پخش."""

import base64
import json
import secrets
import time
from contextlib import AbstractAsyncContextManager
from dataclasses import asdict, dataclass, replace
from hashlib import sha256
from typing import Protocol
from uuid import UUID, uuid4

from nacl.signing import VerifyKey
from ton_core import (
    Address,
    Cell,
    NetworkGlobalID,
    PrivateKey,
    SignatureDomain,
    WalletMessage,
    WalletV5Params,
    begin_cell,
)
from tonutils.contracts.wallet import TONTransferBuilder, WalletV5R1

_CODE = "20834b7b72b112147e1b2fb457b84e74d1a30f04f737d4f62a668e9552d2b72f"
_MAX = 2**63 - 1


class Stop(Exception):
    """علت ثابت برای توقف. داده ورودی یا متن خام خطا وارد اعلان نمی‌شود."""


class _Rejected(Exception):
    """فقط خطاهای کنترل محلی."""


def _require(condition: bool, code: str) -> None:
    if not condition:
        raise _Rejected(code)


def _number(value: int, minimum: int = 1) -> bool:
    return type(value) is int and minimum <= value <= _MAX


@dataclass(frozen=True, slots=True, repr=False)
class Order:
    payment: UUID
    order: UUID
    reference: str
    kind: str
    target_id: int
    recipient: str
    units: int
    winners: int | None
    principal: int
    seqno: int
    expires: int
    revision: int


@dataclass(frozen=True, slots=True, repr=False)
class Approval:
    """مدرک مستقل از ورودی ربات. شبیه‌سازی هزینه و خروجی‌ها باید مربوط به همین سفارش باشد."""

    expected: Order
    sender: str
    network: int
    invoice_hash: bytes
    amounts: tuple[int, ...]
    fee_estimate: int
    fee_reserve: int
    reserved: int
    simulation_ok: bool
    channel_admin: bool


@dataclass(frozen=True, slots=True, repr=False)
class Limits:
    """مقادیر لحظه‌ای پس از کسر مصرف و تعهدهای دیگر از بودجه و مانده."""

    revision: int
    seqno: int
    order_cap: int
    auto_cap: int
    minute_left: int
    hour_left: int
    day_left: int
    available: int
    quoted_cost: int
    current_cost: int
    max_change_bps: int
    paused: bool
    approved_payment: UUID | None = None
    approved_invoice_hash: bytes | None = None


@dataclass(frozen=True, slots=True, repr=False)
class Checkpoint:
    order: Order
    approval: Approval
    raw_invoice: bytes
    limits: Limits


@dataclass(frozen=True, slots=True, repr=False)
class Claim:
    """تصویر رخداد سفارش. شناسه اجرا فقط برای تشخیص برنده ثبت هم‌زمان است."""

    payment: UUID
    order: UUID
    reference: bytes
    wallet: bytes
    seqno: int
    invoice_hash: bytes
    attempt: UUID
    digest: bytes | None = None

    @classmethod
    def for_order(cls, data: Checkpoint, attempt: UUID) -> "Claim":
        return cls(
            data.order.payment,
            data.order.order,
            sha256(data.order.reference.encode()).digest(),
            sha256(data.approval.sender.encode()).digest(),
            data.order.seqno,
            data.approval.invoice_hash,
            attempt,
        )


class Store(Protocol):
    """فقط داده مستقلا مجاز. ثبت قصد پایدار و اتمیک در سفارش قبلی پیش‌شرط امضاست."""

    async def load(self, payment: UUID) -> Checkpoint: ...
    async def event(self, payment: UUID) -> Claim | None: ...
    async def claim(self, claim: Claim, checked: Checkpoint) -> bool: ...
    def guard(self, claim: Claim) -> AbstractAsyncContextManager[Checkpoint]: ...
    async def record(self, claim: Claim, digest: bytes) -> None: ...
    async def alert(self, payment: UUID, reason: str) -> None: ...


class _Offline:
    network = NetworkGlobalID.TESTNET


class OfflineDevice:
    """فقط کلید آزمایشی کوتاه‌عمر در حافظه همان پردازشگر. هیچ مسیر بارگذاری کلید ندارد."""

    def __init__(self) -> None:
        self._wallet = WalletV5R1.from_private_key(
            _Offline(), PrivateKey(secrets.token_bytes(32))
        )

    @property
    def sender(self) -> str:
        return str(self._wallet.address.to_str(is_user_friendly=False))


def _product(order: Order) -> None:
    _require(
        _number(order.units)
        and _number(abs(order.target_id))
        and type(order.target_id) is int
        and abs(order.target_id) < 2**52
        and order.recipient
        in (
            ("demo_channel",)
            if order.winners is not None
            else ("demo_user", "demo_self")
        ),
        "recipient",
    )
    if order.kind in ("giveaway_stars", "giveaway_premium"):
        _require(
            order.target_id < -(10**12)
            and order.winners is not None
            and _number(order.winners),
            "channel",
        )
    else:
        _require(
            order.kind in ("stars", "premium")
            and order.target_id > 0
            and order.winners is None,
            "recipient",
        )
    if order.kind == "stars":
        _require(50 <= order.units <= 10_000_000, "units")
    elif order.kind == "giveaway_stars":
        _require(
            order.units
            in {
                500,
                1000,
                1500,
                2500,
                5000,
                10000,
                25000,
                35000,
                50000,
                100000,
                150000,
                500000,
                1000000,
            }
            and order.winners is not None
            and order.winners <= min(10000, order.units // 100),
            "package",
        )
    else:
        _require(
            order.units in (3, 6, 12)
            and (order.winners is None or order.winners <= 24000),
            "duration",
        )


def _check(payment: UUID, data: Checkpoint, device: OfflineDevice) -> None:
    order, proof, limits = data.order, data.approval, data.limits
    wallet = device._wallet
    _require(
        wallet.client.network == NetworkGlobalID.TESTNET
        and wallet.config.subwallet_id.pack() == 0x7FFFFFFD
        and wallet.address.wc == 0
        and wallet.state_init.code.hash.hex() == _CODE
        and type(proof.network) is int
        and proof.network == -3
        and proof.sender == device.sender,
        "wallet",
    )
    _require(
        type(payment) is UUID
        and payment.int != 0
        and type(order.order) is UUID
        and order.order.int != 0
        and order.payment == payment
        and order == proof.expected
        and order.order != payment
        and isinstance(order.reference, str)
        and 0 < len(order.reference) <= 256,
        "order",
    )
    _product(order)
    _require(
        proof.simulation_ok is True
        and (order.winners is None or proof.channel_admin is True)
        and isinstance(data.raw_invoice, bytes)
        and len(data.raw_invoice) <= 1_048_576
        and type(proof.invoice_hash) is bytes
        and sha256(data.raw_invoice).digest() == proof.invoice_hash,
        "simulation",
    )
    _require(
        limits.paused is False
        and _number(limits.revision)
        and _number(order.revision)
        and order.revision == limits.revision,
        "paused",
    )
    _require(
        _number(order.seqno)
        and _number(limits.seqno)
        and order.seqno == limits.seqno < 2**32,
        "seqno",
    )
    _require(
        _number(order.expires) and int(time.time()) < order.expires < 2**32, "expired"
    )
    _require(
        isinstance(proof.amounts, tuple)
        and 1 <= len(proof.amounts) <= 255
        and all(_number(x) for x in proof.amounts)
        and _number(order.principal)
        and order.principal <= sum(proof.amounts),
        "amount",
    )
    _require(
        _number(proof.fee_estimate, 0)
        and _number(proof.fee_reserve, 0)
        and proof.fee_estimate <= proof.fee_reserve
        and _number(proof.reserved)
        and proof.reserved == sum(proof.amounts) + proof.fee_reserve,
        "reserve",
    )
    caps = (
        limits.order_cap,
        limits.minute_left,
        limits.hour_left,
        limits.day_left,
        limits.available,
    )
    _require(
        all(_number(x) and proof.reserved <= x for x in caps)
        and _number(limits.auto_cap, 0)
        and limits.auto_cap <= limits.order_cap
        and (
            proof.reserved <= limits.auto_cap
            or (
                limits.approved_payment == payment
                and limits.approved_invoice_hash == proof.invoice_hash
            )
        ),
        "limit",
    )
    _require(
        _number(limits.current_cost)
        and _number(limits.quoted_cost)
        and _number(limits.max_change_bps, 0)
        and limits.max_change_bps <= 10_000
        and abs(limits.current_cost - limits.quoted_cost) * 10_000
        <= limits.max_change_bps * limits.quoted_cost,
        "price",
    )


def _demo_message(order: Order, index: int, amount: int) -> dict[str, str]:
    """قالب بسته، مقصد و بدنه ساختگی. هیچ مقصد یا داده دلخواهی قابل امضا نیست."""
    commitment = sha256(
        json.dumps(asdict(order), sort_keys=True, default=str).encode()
        + index.to_bytes(2, "big")
        + amount.to_bytes(8, "big")
    ).digest()
    body = (
        begin_cell()
        .store_uint(0, 32)
        .store_bytes(b"offline-demo:" + commitment)
        .end_cell()
    )
    address = "0:" + sha256(b"unfunded-test-only:" + commitment).hexdigest()
    return {
        "address": address,
        "amount": str(amount),
        "payload": base64.b64encode(body.to_boc()).decode(),
    }


def _unique(pairs: list[tuple[str, object]]) -> dict[str, object]:
    data = dict(pairs)
    _require(len(data) == len(pairs), "duplicate")
    return data


async def _compile(data: Checkpoint, device: OfflineDevice) -> list[WalletMessage]:
    raw = json.loads(data.raw_invoice, object_pairs_hook=_unique)
    order, proof = data.order, data.approval
    expected = [
        _demo_message(order, i, amount) for i, amount in enumerate(proof.amounts)
    ]
    # فقط پاکت مصنوعی شبکه -۳. پاسخ واقعی فرگمنت و stateInit هرگز پذیرفته نمی‌شوند.
    _require(
        raw
        == {
            "ok": True,
            "confirm_params": {"id": order.reference},
            "transaction": {
                "network": "-3",
                "from": proof.sender,
                "validUntil": order.expires,
                "messages": expected,
            },
        },
        "messages",
    )
    _require(
        raw["ok"] is True and type(raw["transaction"]["validUntil"]) is int, "messages"
    )
    compiled = []
    for row in raw["transaction"]["messages"]:
        payload = base64.b64decode(row["payload"], validate=True)
        transfer = TONTransferBuilder(
            destination=Address(row["address"]),
            amount=int(row["amount"]),
            body=Cell.one_from_boc(payload),
            send_mode=3,
            bounce=True,
        )
        compiled.append(await transfer.build(device._wallet))
    return compiled


async def sign_once(payment: UUID, store: Store, device: OfflineDevice) -> bytes:
    """از فرایند جدا، فقط با شناسه پرداخت. نتیجه اثر آزمایشی است و قابل پخش نیست."""
    attempted = False
    try:
        _require(type(payment) is UUID and payment.int != 0, "order")
        # بعد از قطع فرایند، حتی در صورت تغییر کیف یا Seqno، ورود به امضا مجاز نیست.
        _require(await store.event(payment) is None, "reconcile_only")
        data = await store.load(payment)
        _check(payment, data, device)
        messages = await _compile(data, device)
        wallet = device._wallet
        params = WalletV5Params(seqno=data.order.seqno, valid_until=data.order.expires)
        unsigned = await wallet._build_msg_cell(messages, params)
        claim = Claim.for_order(data, uuid4())
        attempted = True
        _require(await store.claim(claim, data) is True, "reconcile_only")
        # نتیجه مثبت claim به تنهایی کافی نیست. رخداد باید پس از commit خوانده شود.
        _require(await store.event(payment) == claim, "reconcile_only")
        # قفل‌های توقف و رزرو تا ساخت امضای محلی حفظ می‌شوند. قصد قبلا ثبت شده است.
        async with store.guard(claim) as current:
            _require(current == data, "changed")
            _check(payment, current, device)
            signed = await wallet._build_signed_msg_cell(messages, params)
        signature = signed.bits[-512:].tobytes()
        domain = SignatureDomain(NetworkGlobalID.TESTNET)
        VerifyKey(wallet.config.public_key.as_bytes).verify(
            domain.data_to_sign(unsigned.hash), signature
        )
        digest = sha256(b"offline-only:" + signed.hash).digest()
        await store.record(claim, digest)
        _require(
            await store.event(payment) == replace(claim, digest=digest),
            "reconcile_only",
        )
        return digest
    except _Rejected as error:
        reason = str(error)
    except Exception:  # noqa: BLE001 - never expose exceptions from SDK or storage
        # هیچ استثنای داخلی SDK نباید شامل متن یا داده خصوصی به مصرف‌کننده برسد.
        reason = "reconcile_only" if attempted else "unavailable"
    try:
        await store.alert(payment, reason)
    except Exception:  # noqa: BLE001 - never expose exceptions from SDK or storage
        reason = "alert_unavailable"
    raise Stop(reason)
