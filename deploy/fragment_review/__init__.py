"""برآورد TON Center و اعتبارسنجی عمومی V5R1 برای بازبینی و خرید، بدون امضا."""

import asyncio
import base64
import math
import re
import time
from dataclasses import dataclass
from typing import Literal

import httpx
from ton_core import (
    CONTRACT_CODES,
    Cell,
    ContractVersion,
    InternalMessage,
    NetworkGlobalID,
    OpCode,
    OutActionSendMsg,
    PublicKey,
    StateInit,
    WalletMessage,
    WalletV5Data,
    WalletV5SubwalletID,
    begin_cell,
)

from app.fragment_source import Invoice, Product, account_id, decode_response
from app.fragment_source.client import Payer, ReviewError, check_http_status
from app.fragment_source.connection import Unavailable
from app.fragment_source.inspection import (
    FeeEstimate,
    InvoiceExpectation,
    MainnetEvidence,
    PaymentEvidence,
    estimate_scope,
    mainnet_estimate_digest,
    payment_scope,
)
from app.fragment_source.service import Quote
from app.fragment_source.session import Identity

_NETWORK = NetworkGlobalID.MAINNET
_CODE = Cell.one_from_boc(bytes.fromhex(CONTRACT_CODES[ContractVersion.WalletV5R1]))


def destinations() -> tuple[str, ...]:
    """برچسب عمومی Fragment در tonkeeper/ton-assets@8a97801. خرید به مقصد دقیق هم مقید است."""
    return (
        "0:408da3b28b6c065a593e10391269baaa9c5f8caebc0c69d9f0aabbab2a99256b",
        "0:852443f8599fe6a5da34fe43049ac4e0beb3071bb2bfb56635ea9421287c283a",
        "0:5e69bec3dfc448c32a5e81b37b619810cf00db6fc41f30cc18f28b89737a8f97",
        "0:43512860d54980cf24d59868a30e679927fb1373c10964db7500edcdf690abc4",
        "0:e6f3d8824f46b1efbab9afc684793428c55fed69b46a15a49be69a29bc49e530",
    )


def _encode(cell: Cell) -> str:
    return base64.b64encode(cell.to_boc()).decode("ascii")


def _decode(value: object) -> Cell:
    if not isinstance(value, str) or not 0 < len(value) <= 8192:
        raise Unavailable("response")
    raw = base64.b64decode(
        value + "=" * (-len(value) % 4), altchars=b"-_", validate=True
    )
    return Cell.one_from_boc(raw)


def _payer(approved_address: str, key: PublicKey) -> Payer:
    data = WalletV5Data(key, WalletV5SubwalletID(network=_NETWORK)).serialize()
    initial = StateInit(code=_CODE, data=data).serialize()
    raw = "0:" + initial.hash.hex()
    if account_id(raw) != account_id(approved_address):
        raise Unavailable("changed")
    return Payer(raw, key.as_bytes.hex(), _encode(initial))


def normalize_payer(payer: Payer) -> Payer:
    """پذیرش تفاوت CRC و ترتیب ذخیره سلول‌ها فقط با برابری ریشه حالت اولیه."""
    try:
        canonical = _payer(payer.address, PublicKey(bytes.fromhex(payer.public_key)))
        if "0:" + _decode(payer.state_init).hash.hex() != canonical.address:
            raise Unavailable("changed")
        return canonical
    except Exception:  # noqa: BLE001 - متن خطاهای BOC نباید از ماژول خارج شود
        raise Unavailable("changed") from None


def _amount(value: object) -> int:
    if isinstance(value, str) and re.fullmatch("0|[1-9][0-9]{0,18}", value):
        value = int(value)
    if type(value) is not int or not 0 <= value < 2**63:
        raise Unavailable("response")
    return value


@dataclass(frozen=True, slots=True, repr=False)
class _Wallet:
    payer: Payer
    seqno: int
    synced: int


def _wallet(address: str, result: dict[str, object]) -> _Wallet:
    try:
        if (
            result.get("@type") != "raw.fullAccountState"
            or any(
                name in result
                and (
                    type(result[name]) not in (str, int)
                    or result[name] not in ("-239", -239)
                )
                for name in ("network", "chain", "global_id", "network_id")
            )
            or result.get("state") != "active"
            or result.get("suspended", False) is not False
            or _decode(result["code"]).hash != _CODE.hash
        ):
            raise Unavailable("changed")
        stored = _decode(result["data"])
        data = WalletV5Data.deserialize(stored.begin_parse(), _NETWORK)
        # رد افزونه، غیرفعال بودن امضا، شناسه کیف متفاوت و داده اضافی.
        expected = WalletV5Data(
            data.public_key, WalletV5SubwalletID(network=_NETWORK), seqno=data.seqno
        )
        if stored.hash != expected.serialize().hash or data.seqno == 2**32 - 1:
            raise Unavailable("changed")
        return _Wallet(
            _payer(address, data.public_key), data.seqno, _amount(result["sync_utime"])
        )
    except Exception:  # noqa: BLE001 - خطاهای خام پاسخ و داده قرارداد محرمانه‌اند
        raise Unavailable("changed") from None


async def _post(
    method: Literal["getAddressInformation", "estimateFee"],
    address: str,
    deadline: float,
    body: str | None = None,
) -> dict[str, object]:
    if type(deadline) not in (int, float) or not 0 < deadline < math.inf:
        raise Unavailable("changed")
    params: dict[str, object] = {"address": "0:" + account_id(address)[1:].hex()}
    if method == "estimateFee" and body:
        params.update(body=body, ignore_chksig=True)
    elif method != "getAddressInformation" or body is not None:
        raise Unavailable("changed")
    try:
        async with (
            asyncio.timeout(deadline),
            httpx.AsyncClient(
                trust_env=False, follow_redirects=False, timeout=deadline
            ) as client,
            client.stream(
                "POST",
                "https://toncenter.com/api/v2/" + method,
                json=params,
                headers={"Accept-Encoding": "identity"},
            ) as response,
        ):
            check_http_status(response.status_code)
            if response.headers.get("content-encoding", "identity") != "identity":
                raise Unavailable("response")
            raw = bytearray()
            async for part in response.aiter_raw():
                if len(raw) + len(part) > 65536:
                    raise Unavailable("response")
                raw.extend(part)
            data = decode_response(bytes(raw))
            result = data.get("result")
            if (
                data.get("ok") is not True
                or "error" in data
                or not isinstance(result, dict)
            ):
                raise Unavailable("response")
            return result
    except Unavailable:
        raise
    except (httpx.HTTPError, OSError, TimeoutError):
        raise Unavailable("offline") from None
    except ValueError:
        raise Unavailable("response") from None


async def resolve_payer(
    approved_address: str,
    *,
    timeout: float,  # noqa: ASYNC109 - مهلت به asyncio.timeout در _post داده می‌شود
) -> Payer:
    """بازسازی حساب عمومی بدون دریافت هیچ اطلاعاتی از مرورگر یا کلید خصوصی."""
    result = await _post("getAddressInformation", approved_address, timeout)
    wallet = _wallet(approved_address, result)
    if not 0 <= time.time() - wallet.synced < 60:
        raise Unavailable("expired")
    return wallet.payer


_TITLES = {
    ("premium", 3): b"Telegram Premium for 3 months",
    ("premium", 6): b"Telegram Premium for 6 months",
    ("premium", 12): b"Telegram Premium for 1 year",
}


def _check_comment(product: Product, data: bytes) -> None:
    """فقط قالب‌های مشاهده‌شده، بدون بازنویسی حتی یک بایت از شرح اصلی."""
    if not data.startswith(bytes(4)):
        raise ReviewError("estimate_message", "opcode", "unknown")
    title = (
        f"{product.amount} Telegram Stars".encode("ascii")
        if product.kind == "stars"
        else _TITLES.get((product.kind, product.amount))
    )
    if not title or not data.startswith(title, 4):
        raise ReviewError("estimate_message", "title", "unknown")
    tail = data[4 + len(title) :]
    # علاوه بر فاصله یا LF، جداکننده 20 0a 0a در پیام‌های عمومی مقصدهای فرگمنت دیده شد.
    separator, marker, reference = tail.partition(b"Ref#")
    if not marker:
        raise ReviewError("estimate_message", "reference", "unknown")
    if separator not in (b" ", b"\n", b" \n\n"):
        raise ReviewError("estimate_message", "separator", "unknown")
    if not re.fullmatch(rb"[a-zA-Z0-9]{9}", reference):
        raise ReviewError("estimate_message", "reference", "unknown")


def _comment_part(cell: Cell) -> bytes:
    if cell.is_exotic:
        raise ReviewError("estimate_message", "exotic", "unknown")
    if len(cell.bits) % 8:
        raise ReviewError("estimate_message", "alignment", "unknown")
    part: bytes = cell.bits.tobytes()
    return part


def _check_body(product: Product, body: Cell, payload: bytes) -> None:
    data = _comment_part(body)
    if body.refs:
        # فقط شکل مشاهده‌شده پرمیوم. متن برای کنترل خوانده می‌شود و خود
        # سلول اصلی با همان ارجاع در برآورد باقی می‌ماند.
        if len(body.refs) != 1:
            raise ReviewError("estimate_message", "branch", "unknown")
        tail = body.refs[0]
        if tail.refs:
            raise ReviewError("estimate_message", "depth", "unknown")
        rest = _comment_part(tail)
        if (
            product.kind != "premium"
            or len(data) != 39
            or len(rest) != {3: 10, 6: 10, 12: 8}.get(product.amount)
        ):
            raise ReviewError("estimate_message", "split", "unknown")
        # بسته باید فقط همین دو سلول را داشته باشد، بدون داده یا سلول جدا.
        if not any(
            payload == body.to_boc(has_idx=index, hash_crc32=crc)
            for index in (False, True)
            for crc in (False, True)
        ):
            raise ReviewError("estimate_message", "container", "unknown")
        data += rest
    _check_comment(product, data)


def _message(invoice: Invoice) -> WalletMessage:
    # در نسخه حاضر فقط یک پرداخت ساده TON با شرح و مرجع قابل تشخیص است.
    # در فاکتور چندپیامی کل بازبینی متوقف می‌شود. هیچ پیامی حذف نمی‌شود.
    if len(invoice.messages) != 1:
        raise ReviewError("estimate_message", "count", "unknown")
    row = invoice.messages[0]
    if row.state_init is not None:
        raise ReviewError("estimate_message", "state_init", "unknown")
    if not row.payload:
        raise ReviewError("estimate_message", "payload", "unknown")
    if len(row.payload) > 256:
        raise ReviewError("estimate_message", "size", "unknown")
    if row.amount != invoice.payment_nanoton:
        raise ReviewError("estimate_message", "amount", "unknown")
    if "0:" + account_id(row.address)[1:].hex() not in destinations():
        raise ReviewError("estimate_message", "destination", "unknown")
    try:
        body = Cell.one_from_boc(row.payload)
    except Exception:  # noqa: BLE001 - داده خام BOC خصوصی است
        raise ReviewError("estimate_message", "boc", "unknown") from None
    _check_body(invoice.product, body, row.payload)
    try:
        return WalletMessage(
            3, InternalMessage(dest=row.address, value=row.amount, body=body)
        )
    except Exception:  # noqa: BLE001 - شرح، مرجع و داده پیام در خطا نیایند
        raise ReviewError("estimate_message", "encoding", "unknown") from None


def signing_body(message: WalletMessage, seqno: int, expires: int) -> Cell:
    # Wallet V5R1، یک عمل ارسال با پرداخت جداگانه هزینه، بدون افزونه.
    actions = (
        begin_cell()
        .store_ref(Cell.empty())
        .store_cell(OutActionSendMsg(message).serialize())
        .end_cell()
    )
    return (
        begin_cell()
        .store_uint(OpCode.AUTH_SIGNED_EXTERNAL, 32)
        .store_uint(WalletV5SubwalletID(network=_NETWORK).pack(), 32)
        .store_uint(expires, 32)
        .store_uint(seqno, 32)
        .store_maybe_ref(actions)
        .store_bit(0)
        .end_cell()
    )


def payment_evidence(
    invoice: Invoice,
    expected: InvoiceExpectation,
    payer: Payer,
    *,
    seqno: int,
    synced: int,
    balance: int,
) -> PaymentEvidence:
    """بازسازی داده‌های قابل بررسی کیف از هویت مستقل، به همراه پیام دقیق V5R1."""
    if (
        normalize_payer(payer) != payer
        or payer.address != expected.sender_address
        or type(seqno) is not int
        or not 0 <= seqno < 2**32 - 1
    ):
        raise ReviewError("estimate", "wallet", "changed")
    return PaymentEvidence(
        str(int(_NETWORK)),
        payer.address,
        payer.public_key,
        _CODE.hash.hex(),
        WalletV5SubwalletID(network=_NETWORK).pack(),
        seqno,
        synced,
        balance,
        signing_body(_message(invoice), seqno, invoice.valid_until).hash.hex(),
    )


def payment_fee(
    invoice: Invoice,
    expected: InvoiceExpectation,
    payer: Payer,
    *,
    seqno: int,
    synced: int,
    balance: int,
    fee: int,
    checked: int,
    expires: int,
) -> FeeEstimate:
    """فقط با پاسخ تازه قرارداد و هزینه شبکه برای همین سفارش فراخوانی شود."""
    evidence = payment_evidence(
        invoice, expected, payer, seqno=seqno, synced=synced, balance=balance
    )
    digest = evidence.digest(
        invoice, expected, fee=fee, checked=checked, expires=expires
    )
    return FeeEstimate(digest, fee, checked, expires)


def _unsigned(message: WalletMessage, seqno: int, expires: int) -> str:
    body = (
        begin_cell()
        .store_cell(signing_body(message, seqno, expires))
        .store_bytes(bytes(64))
        .end_cell()
    )
    return _encode(body)


def _fee_parts(result: dict[str, object]) -> tuple[int, int]:
    fields = {"in_fwd_fee", "storage_fee", "gas_fee", "fwd_fee"}
    fees = result.get("source_fees")
    if (
        result.get("@type") != "query.fees"
        or result.get("destination_fees") != []
        or not isinstance(fees, dict)
        or fees.keys() != fields | {"@type"}
        or fees["@type"] != "fees"
    ):
        raise Unavailable("response")
    amounts = {key: _amount(fees[key]) for key in fields}
    if not all(amounts[k] for k in fields - {"storage_fee"}):
        raise Unavailable("response")
    return _amount(sum(amounts.values())), amounts["storage_fee"]


def _fee(result: dict[str, object]) -> int:
    return _fee_parts(result)[0]


@dataclass(frozen=True, slots=True, repr=False)
class ToncenterEstimate:
    identity: Identity
    quote: Quote
    ttl: int
    interval: float
    timeout: float

    def __post_init__(self) -> None:
        if (
            type(self.ttl) is not int
            or not 0 < self.ttl <= 60
            or type(self.interval) not in (float, int)
            or not 1 <= self.interval < self.ttl
            or type(self.timeout) not in (float, int)
            or not 0 < self.timeout < self.ttl
            or self.quote.telegram_id != self.identity.telegram_id
            or normalize_payer(self.identity.payer) != self.identity.payer
        ):
            raise Unavailable("changed")

    async def __call__(self, invoice: Invoice, digest: bytes) -> FeeEstimate:
        estimate, _, _ = await self.evaluate(invoice, digest)
        return estimate

    async def evaluate(
        self, invoice: Invoice, digest: bytes
    ) -> tuple[FeeEstimate, _Wallet, object]:
        """برآورد غیرمالی. حاصل این مسیر در مسیر امضا پذیرفته نمی‌شود."""
        fees, wallet, balance, _ = await self._estimate(invoice, digest, purchase=False)
        return fees, wallet, balance

    async def evaluate_payment(
        self, invoice: Invoice, expected: InvoiceExpectation
    ) -> tuple[FeeEstimate, _Wallet, object, int]:
        """خرید از پاسخ‌های جدید و اثر مستقل از بازبینی استفاده می‌کند."""
        return await self._estimate(
            invoice, payment_scope(invoice, expected), purchase=True
        )

    async def _estimate(
        self, invoice: Invoice, digest: bytes, *, purchase: bool
    ) -> tuple[FeeEstimate, _Wallet, object, int]:
        q = self.quote
        payer = self.identity.payer
        expected = InvoiceExpectation(
            q.payment,
            q.product,
            q.telegram_id,
            q.recipient,
            invoice.req_id,
            payer.address,
            q.allowed_destinations,
            q.price,
            q.fee_limit,
            q.total_limit,
        )
        binding = payment_scope if purchase else estimate_scope
        if type(digest) is not bytes or digest != binding(invoice, expected):
            raise Unavailable("changed")
        tx = invoice.raw["transaction"]
        implicit = isinstance(tx, dict) and "network" not in tx
        message = _message(invoice)
        checked = int(time.time())
        if checked >= invoice.valid_until:
            raise Unavailable("expired")
        try:
            info = await _post("getAddressInformation", payer.address, self.timeout)
            wallet = _wallet(payer.address, info)
        except Unavailable:
            raise ReviewError("estimate", "wallet", "unknown") from None
        if wallet.payer != payer:
            raise ReviewError("estimate", "wallet", "unknown")
        end = min(invoice.valid_until, wallet.synced + self.ttl, checked + self.ttl)
        if wallet.synced > time.time() or time.time() + self.interval >= end:
            raise Unavailable("expired")
        await asyncio.sleep(self.interval)
        if not checked <= time.time() < end:
            raise Unavailable("expired")
        evidence = None
        if implicit and not purchase:
            # _wallet قرارداد فعال، شناسه کیف شبکه اصلی، کلید، نشانی و نبود افزونه را تایید کرده است.
            evidence = MainnetEvidence(
                str(int(_NETWORK)),
                wallet.payer.address,
                wallet.synced,
                wallet.seqno,
                digest,
            )
            if evidence.network != "-239":
                raise ReviewError("estimate", "wallet", "unknown")
            digest = mainnet_estimate_digest(evidence, checked, end)
        body = _unsigned(message, wallet.seqno, invoice.valid_until)
        try:
            result = await _post("estimateFee", payer.address, self.timeout, body)
        except Unavailable:
            raise ReviewError("estimate", "rpc", "unknown") from None
        if not checked <= time.time() < end:
            raise Unavailable("expired")
        try:
            fee, storage = _fee_parts(result)
        except Unavailable:
            raise ReviewError("estimate", "fee", "unknown") from None
        if purchase:
            balance = _amount(info.get("balance"))
            fees = payment_fee(
                invoice,
                expected,
                payer,
                seqno=wallet.seqno,
                synced=wallet.synced,
                balance=balance,
                fee=fee,
                checked=checked,
                expires=end,
            )
            return fees, wallet, balance, storage
        return (
            FeeEstimate(digest, fee, checked, end, evidence),
            wallet,
            info.get("balance"),
            storage,
        )
