"""ساخت پیام عمومی TON Connect و بررسی امضا با کلید از پیش تطبیق‌داده‌شده."""

import re
import struct
from hashlib import sha256

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from app.fragment_source.connection import Unavailable

_DOMAIN = "fragment.com"


def _check(condition: bool) -> None:
    if not condition:
        raise Unavailable("session")


def proof_digest(address: str, payload: str, timestamp: int) -> bytes:
    """قالب شبکه‌ناوابسته نسخه ۱۴٫۷٫۰، اقتباس از FragmentAPI/utils/auth.py با مجوز MIT."""
    _check(
        type(address) is str
        and bool(re.fullmatch(r"0:[a-f0-9]{64}", address))
        and address != "0:" + "0" * 64
        and type(payload) is str
        and 0 < len(payload) <= 1024
        and payload.isprintable()
        and type(timestamp) is int
        and 0 < timestamp < 2**63
    )
    domain = _DOMAIN.encode("ascii")
    message = (
        b"ton-proof-item-v2/"
        + struct.pack(">i", 0)
        + bytes.fromhex(address[2:])
        + struct.pack("<I", len(domain))
        + domain
        + struct.pack("<Q", timestamp)
        + payload.encode("utf-8")
    )
    return sha256(b"\xff\xffton-connect" + sha256(message).digest()).digest()


def verify_v2(
    *,
    address: str,
    public_key: bytes,
    domain: str,
    payload: str,
    expected_payload: str,
    issued: int,
    expires: int,
    timestamp: int,
    signature: bytes,
    now: int,
) -> None:
    """بررسی امضای مستقیم بالادست. پیوند کلید به حساب و مصرف چالش با فراخواننده است."""
    _check(
        type(domain) is str
        and domain == _DOMAIN
        and type(expected_payload) is str
        and type(payload) is str
        and payload == expected_payload
        and not payload.startswith("starino-demo:")
        and type(public_key) is bytes
        and len(public_key) == 32
        and any(public_key)
        and type(signature) is bytes
        and len(signature) == 64
        and all(type(n) is int for n in (issued, timestamp, now, expires))
        and 0 < issued <= timestamp <= now < expires < 2**63
    )
    try:
        Ed25519PublicKey.from_public_bytes(public_key).verify(
            signature, proof_digest(address, payload, timestamp)
        )
    except InvalidSignature:
        raise Unavailable("session") from None
