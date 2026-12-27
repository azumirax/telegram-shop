"""Validate the exact customer input before quoting a native TON transfer."""

import base64
import binascii
import re

_FRIENDLY = re.compile(r"[A-Za-z0-9+/]{48}|[A-Za-z0-9_-]{48}")
# A single cell has 1023 bits, including the 32-bit plaintext comment opcode.
_MAX_MEMO_BYTES = (1023 - 32) // 8


def account_id(address: str, *, testnet: bool) -> bytes:
    """Return workchain and 32-byte account for matching within one network."""
    if not isinstance(address, str) or not _FRIENDLY.fullmatch(address):
        raise ValueError("Invalid TON address")
    raw = base64.b64decode(address, altchars=b"-_", validate=True)
    payload, checksum = raw[:34], raw[34:]
    if binascii.crc_hqx(payload, 0).to_bytes(2, "big") != checksum:
        raise ValueError("Invalid TON checksum")
    tag, workchain = payload[:2]
    if (tag & 0x7F) not in (0x11, 0x51) or bool(tag & 0x80) is not testnet:
        raise ValueError("Invalid TON address flags or network")
    if workchain != 0 or not any(payload[2:]):
        raise ValueError("Unsupported TON destination")
    return payload[1:]


def validate_destination(address: str, memo: str, *, testnet: bool) -> None:
    """Check the destination without rewriting the address or the optional memo."""
    account_id(address, testnet=testnet)
    if (
        not isinstance(memo, str)
        or len(memo) > _MAX_MEMO_BYTES
        or not memo.isprintable()
        or memo != memo.strip()
        or len(memo.encode("utf-8")) > _MAX_MEMO_BYTES
    ):
        raise ValueError("Invalid TON memo")
