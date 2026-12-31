"""اعلام یک پرداخت قبلی به Fragment بدون دسترسی به کلید یا مسیر ارسال TON."""

import asyncio
import base64
import re
import time
from collections.abc import Awaitable, Callable
from hashlib import sha256
from hmac import compare_digest
from typing import Literal
from uuid import UUID

from app.fragment_source import Invoice, account_id, decode_response, request_id
from app.fragment_source.client import (
    _FLOWS,
    IntentStore,
    UnsignedClient,
    _check_echo,
    _check_recipient,
)
from app.fragment_source.connection import Unavailable
from app.fragment_source.inspection import InvoiceExpectation, payment_scope
from app.fragment_source.session import Identity, ServerSession
from app.fragment_source.transport import ROOT

_MODE = re.compile(r"[a-zA-Z0-9_-]{1,64}")
# از بازنویسی داده‌های محلی و تغییر مقصد درخواست یا روش پرداخت جلوگیری می‌شود.
_RESERVED = {
    "account",
    "device",
    "boc",
    "method",
    "auth",
    "transaction",
    "hash",
    "redirect",
    "url",
    "confirm_url",
    "confirm_method",
    "confirm_params",
}


def _parameters(
    invoice: Invoice, expected: InvoiceExpectation | None
) -> dict[str, str | int]:
    if expected is not None:
        payment_scope(invoice, expected)
    elif invoice.product.kind != "stars" or invoice.product.amount != 50:
        raise Unavailable("changed")
    page = ROOT + _FLOWS[invoice.product.kind][0][1:]
    raw = invoice.raw
    reference = request_id(invoice.req_id)
    params = raw.get("confirm_params", {})
    if (
        invoice.product.kind not in ("stars", "premium")
        or invoice.product.winners is not None
        or raw.get("confirm_method", "confirmReq") != "confirmReq"
        or raw.get("confirm_url", page) != page
        or not isinstance(params, dict)
        or len(params) > 16
        or not any(k in obj for obj in (raw, params) for k in ("id", "req_id"))
    ):
        raise Unavailable("changed")
    for obj in (raw, params):
        if (
            any(obj.get(k, reference) != reference for k in ("id", "req_id"))
            or any(
                obj.get(k, "-239") != "-239"
                for k in ("network", "chain", "global_id", "network_id")
            )
            or obj.get("payment_method", "ton") != "ton"
        ):
            raise Unavailable("changed")
    # نسخه مرجع پارامترهای صفحه را برمی‌گرداند. فقط فیلدهای تخت و بی‌ابهام.
    fields: dict[str, str | int] = {}
    for key, value in params.items():
        if (
            not re.fullmatch(r"[a-zA-Z][a-zA-Z0-9_]{0,63}", key)
            or key.lower() in _RESERVED
            or key.lower()
            in {
                "id",
                "req_id",
                "payment_method",
                "network",
                "chain",
                "global_id",
                "network_id",
            }
            and key != key.lower()
            or not (
                isinstance(value, str)
                and 0 < len(value) <= 4096
                and value.isprintable()
                or type(value) is int
                and 0 <= value < 2**63
            )
        ):
            raise Unavailable("changed")
        fields[key] = value
    if "id" not in fields and "req_id" not in fields:
        fields["id"] = reference
    return fields


def validate_confirmation(
    invoice: Invoice, *, expected: InvoiceExpectation | None = None
) -> None:
    """پیش از امضا از امکان اعلام همان درخواست مطمئن شوید."""
    _parameters(invoice, expected)


async def _bound(
    session: ServerSession,
    intents: IntentStore,
    payment: UUID,
    identity: Identity,
    invoice: Invoice,
    expected: InvoiceExpectation | None,
) -> int | None:
    if (
        not isinstance(payment, UUID)
        or not payment.int
        or (expected is not None and expected.payment != payment)
        or (
            expected is not None
            and expected.customer_token
            and getattr(intents, "customer_orders", False) is not True
        )
        or session.identity != identity
        or session.payer != identity.payer
        or account_id(invoice.sender_address) != account_id(identity.payer.address)
    ):
        raise Unavailable("changed")
    recipient_id = expected.telegram_id if expected else identity.telegram_id
    raw = invoice.raw
    for obj in (raw, raw.get("confirm_params", {})):
        if not isinstance(obj, dict):
            raise Unavailable("changed")
        _check_recipient(obj, recipient_id)
    try:
        prior = await intents.prior(payment, invoice.product)
    except Exception:  # noqa: BLE001 - خطای پایگاه می‌تواند حاوی داده خصوصی باشد.
        raise Unavailable("unknown") from None
    if prior != invoice.req_id:
        raise Unavailable("changed")
    return recipient_id


async def report(
    session: ServerSession,
    intents: IntentStore,
    payment: UUID,
    identity: Identity,
    invoice: Invoice,
    packet: bytes,
    packet_digest: bytes,
    *,
    expected: InvoiceExpectation | None = None,
) -> Literal["accepted", "reported"]:
    """فقط یک تلاش، پس از اثبات مستقل زنجیره و کنترل تعهد سفارش در فراخواننده.

    اثر بسته از سند ثبت‌شده پیش از ارسال می‌آید. پذیرش اعلام معادل تحویل نیست.
    """
    fields = _parameters(invoice, expected)
    if (
        type(packet) is not bytes
        or not 96 <= len(packet) <= 4096
        or not packet.startswith(bytes.fromhex("b5ee9c72"))
        or type(packet_digest) is not bytes
        or not compare_digest(sha256(packet).digest(), packet_digest)
    ):
        raise Unavailable("changed")
    recipient_id = await _bound(session, intents, payment, identity, invoice, expected)
    fields["account"] = identity.payer.account()
    fields["boc"] = base64.b64encode(packet).decode("ascii")
    async with session.connection.operation():
        await session.connection.before_request(retry=False)
        try:
            async with asyncio.timeout(session.connection.timeout):
                data = decode_response(
                    await session._report_purchase(invoice.product, fields)
                )
        except OSError:
            raise Unavailable("offline") from None
        if data.get("error") or data.get("ok", True) is not True:
            raise Unavailable("response")
        if (
            data.get("evm")
            or data.get("payment_method", "ton") != "ton"
            or any(
                data.get(k, invoice.req_id) != invoice.req_id for k in ("id", "req_id")
            )
        ):
            raise Unavailable("changed")
        _check_recipient(data, recipient_id)
        if expected is not None:
            _check_echo(data, invoice.product, expected.recipient)
            # هیچ نشانهٔ منفی یا شبکهٔ متناقضی در کنار ok مثبت پذیرفته نیست.
            if any(
                data.get(key, "-239") != "-239"
                for key in ("network", "chain", "global_id", "network_id")
            ):
                raise Unavailable("changed")
            if (
                data.get("accepted", True) is not True
                or data.get("success", True) is not True
                or data.get("status", "ok") not in ("ok", "accepted", "success")
            ):
                return "reported"
        if data.get("ok") is True and data.get("pending", False) is False:
            return "accepted"
        return "reported"


async def status(
    session: ServerSession,
    intents: IntentStore,
    payment: UUID,
    identity: Identity,
    invoice: Invoice,
    *,
    polls: int = 1,
    expected: InvoiceExpectation | None = None,
    mode: str = "new",
    save_mode: Callable[[str], Awaitable[None]] | None = None,
) -> Literal["pending", "page_done"]:
    """فقط پیگیری همان مرجع، با حالت آخرین پاسخ معتبر همان پرداخت."""
    if (
        type(polls) is not int
        or not 1 <= polls <= 10
        or not isinstance(mode, str)
        or not _MODE.fullmatch(mode)
    ):
        raise Unavailable("changed")
    _parameters(invoice, expected)
    page, _, state, _, _ = _FLOWS[invoice.product.kind]
    client = UnsignedClient(
        session, intents, identity.payer, connection=session.connection
    )
    for _ in range(polls):
        recipient_id = await _bound(
            session, intents, payment, identity, invoice, expected
        )
        async with session.connection.operation():
            data = await client._call(
                page,
                state,
                id=invoice.req_id,
                mode=mode,
                lv="false",
                dh=str(time.time_ns()),
            )
            _check_recipient(data, recipient_id, step="lookup")
            if expected is not None:
                _check_echo(data, invoice.product, expected.recipient, step="lookup")
            updated = data.get("mode", mode)
            if not isinstance(updated, str) or not _MODE.fullmatch(updated):
                raise Unavailable("response")
            result = client._result(
                {"mode": updated, "need_update": True, **data},
                invoice.req_id,
                invoice.product,
            )
        # پایان صفحه بدون شناسه برای پاسخ بعدی هم مدرک نمی‌سازد.
        if updated == "done" and not ({"id", "req_id"} & data.keys()):
            continue
        if updated != mode:
            mode = updated
            if save_mode is not None:
                try:
                    await save_mode(mode)
                except Exception:  # noqa: BLE001 - خطای ذخیره نباید داده خصوصی را افشا کند.
                    raise Unavailable("unknown") from None
        if result == "page_done":
            return result
    return "pending"
