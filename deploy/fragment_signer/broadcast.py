"""تحویل تک‌باره پیام ساخته‌شده امضاکننده به TON Center شبکه اصلی."""

import base64
import time

import httpx
from ton_core import Cell, NetworkGlobalID, OpCode, WalletV5SubwalletID, begin_cell

from . import Stop
from .chain import _exchange, _hash, obj
from .purchase import check


def _fingerprints(packet: bytes) -> tuple[bytes, bytes]:
    """اثر سلول اصلی و نسخه استاندارد پیام ورودی مطابق raw.sendMessageReturnHash."""
    check(type(packet) is bytes and 96 <= len(packet) <= 4096, "broadcast_packet")
    root = Cell.one_from_boc(packet)
    check(root.to_boc() == packet, "broadcast_packet")
    data = root.begin_parse()
    check(data.load_uint(4) == 8, "broadcast_header")  # ext_in, addr_none
    dest = data.load_address()
    # بیرونی V5R1 فعال، بدون هزینه واردات و داده شروع. بدنه امضاکننده داخل ریشه است.
    check(
        dest is not None
        and dest.wc == 0
        and any(dest.hash_part)
        and not dest.anycast
        and data.load_uint(6) == 0,
        "broadcast_header",
    )
    body = data.to_cell()
    check(len(body.bits) == 642 and len(body.refs) == 1, "broadcast_body")
    message = body.begin_parse()
    mainnet = WalletV5SubwalletID(network=NetworkGlobalID.MAINNET).pack()
    check(
        message.load_uint(32) == OpCode.AUTH_SIGNED_EXTERNAL
        and message.load_uint(32) == mainnet,
        "broadcast_network",
    )
    check(message.load_uint(32) > time.time(), "expired")
    check(
        message.load_uint(32) < 2**32 - 1
        and message.load_uint(2) == 2
        and any(message.load_bytes(64)),
        "broadcast_body",
    )
    # Tonlib برای hash_norm بدنه را به صورت ارجاع و در پیام اصلی بدون init قرار می‌دهد.
    normalized = (
        begin_cell()
        .store_uint(8, 4)
        .store_address(dest)
        .store_uint(1, 6)
        .store_ref(body)
        .end_cell()
    )
    return root.hash, normalized.hash


async def submit(packet: bytes, *, rpc_timeout: float) -> None:
    """تنها پس از ثبت قصد ارسال. خطا یا قطع پاسخ هرگز اجازه تکرار نیست."""
    try:
        original, normalized = _fingerprints(packet)
        request = httpx.Request(
            "POST",
            "https://toncenter.com/api/v2/sendBocReturnHash",
            headers={"Accept-Encoding": "identity"},
            json={"boc": base64.b64encode(packet).decode("ascii")},
        )
        data = await _exchange(request, rpc_timeout, 16384)
        check(data.get("ok") is True, "broadcast_response")
        info = obj(data.get("result"))
        check(
            info.get("@type") == "raw.extMessageInfo"
            and _hash(info.get("hash")) == original
            and _hash(info.get("hash_norm")) == normalized,
            "broadcast_hash",
        )
    except Stop:
        raise
    except Exception:  # noqa: BLE001 - خطای درخواست، پاسخ و بسته محرمانه‌اند.
        raise Stop("broadcast_unknown") from None
