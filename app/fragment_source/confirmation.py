"""اعلام یک پرداخت قبلی به Fragment بدون دسترسی به کلید یا مسیر ارسال TON."""

import asyncio
import base64
import re
import time
from hashlib import sha256
from hmac import compare_digest
from typing import Literal
from uuid import UUID

from app.fragment_source import Invoice, account_id, decode_response, request_id
from app.fragment_source.client import (
    _FLOWS,
    IntentStore,
    UnsignedClient,
    _check_recipient,
)
from app.fragment_source.connection import Unavailable
from app.fragment_source.session import Identity, ServerSession
from app.fragment_source.transport import ROOT

_PAGE = ROOT + _FLOWS["stars"][0][1:]
_STATE = _FLOWS["stars"][2]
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


def _parameters(invoice: Invoice) -> dict[str, str | int]:
    raw = invoice.raw
    reference = request_id(invoice.req_id)
    params = raw.get("confirm_params", {})
    if (
        invoice.product.kind != "stars"
        or invoice.product.winners is not None
        or raw.get("confirm_method", "confirmReq") != "confirmReq"
        or raw.get("confirm_url", _PAGE) != _PAGE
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


def validate_confirmation(invoice: Invoice) -> None:
    """پیش از امضا از امکان اعلام همان درخواست مطمئن شوید."""
    _parameters(invoice)


async def _bound(
    session: ServerSession,
    intents: IntentStore,
    payment: UUID,
    identity: Identity,
    invoice: Invoice,
) -> None:
    if (
        not isinstance(payment, UUID)
        or not payment.int
        or session.identity != identity
        or session.payer != identity.payer
        or account_id(invoice.sender_address) != account_id(identity.payer.address)
    ):
        raise Unavailable("changed")
    raw = invoice.raw
    for obj in (raw, raw.get("confirm_params", {})):
        if not isinstance(obj, dict):
            raise Unavailable("changed")
        _check_recipient(obj, identity.telegram_id)
    try:
        prior = await intents.prior(payment, invoice.product)
    except Exception:  # noqa: BLE001 - خطای پایگاه می‌تواند حاوی داده خصوصی باشد.
        raise Unavailable("unknown") from None
    if prior != invoice.req_id:
        raise Unavailable("changed")


async def report(
    session: ServerSession,
    intents: IntentStore,
    payment: UUID,
    identity: Identity,
    invoice: Invoice,
    packet: bytes,
    packet_digest: bytes,
) -> Literal["accepted", "reported"]:
    """فقط یک تلاش، پس از اثبات مستقل زنجیره و کنترل تعهد سفارش در فراخواننده.

    اثر بسته از سند ثبت‌شده پیش از ارسال می‌آید. پذیرش اعلام معادل تحویل نیست.
    """
    fields = _parameters(invoice)
    if (
        type(packet) is not bytes
        or not 96 <= len(packet) <= 4096
        or not packet.startswith(bytes.fromhex("b5ee9c72"))
        or type(packet_digest) is not bytes
        or not compare_digest(sha256(packet).digest(), packet_digest)
    ):
        raise Unavailable("changed")
    await _bound(session, intents, payment, identity, invoice)
    fields["account"] = identity.payer.account()
    fields["boc"] = base64.b64encode(packet).decode("ascii")
    async with session.connection.operation():
        await session.connection.before_request(retry=False)
        try:
            async with asyncio.timeout(session.connection.timeout):
                data = decode_response(await session._report_stars(fields))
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
        _check_recipient(data, identity.telegram_id)
        if data.get("ok") is True and not data.get("pending"):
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
) -> Literal["pending", "page_done"]:
    """وضعیت صرفاً خواندنی همان درخواست. بازیابی از حالت اولیه شروع می‌شود."""
    if (
        type(polls) is not int
        or not 1 <= polls <= 10
        or invoice.product.kind != "stars"
    ):
        raise Unavailable("changed")
    await _bound(session, intents, payment, identity, invoice)
    client = UnsignedClient(
        session, intents, identity.payer, connection=session.connection
    )
    mode = "new"
    async with session.connection.operation():
        for _ in range(polls):
            data = await client._call(
                _FLOWS["stars"][0],
                _STATE,
                id=invoice.req_id,
                mode=mode,
                lv="false",
                dh=str(time.time_ns()),
            )
            _check_recipient(data, identity.telegram_id, step="lookup")
            updated = data.get("mode", mode)
            if not isinstance(updated, str) or not re.fullmatch(
                r"[a-zA-Z0-9_-]{1,64}", updated
            ):
                raise Unavailable("response")
            mode = updated
            # نبود هر نشانه صریح پایان صرفاً به معنی ادامه انتظار است.
            if (
                client._result(
                    {"mode": mode, "need_update": True, **data},
                    invoice.req_id,
                    invoice.product,
                )
                == "page_done"
                and data.get("mode") == "done"
            ):
                return "page_done"
    return "pending"
