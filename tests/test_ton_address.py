import base64
import binascii

import pytest

from app.ton_address import account_id, validate_destination

# Synthetic vectors for account bytes 0..31 on the basechain.
_MAIN = "EQAAAQIDBAUGBwgJCgsMDQ4PEBESExQVFhcYGRobHB0eHx2j"
_TEST = "0QAAAQIDBAUGBwgJCgsMDQ4PEBESExQVFhcYGRobHB0eH_vs"


def friendly(tag: int, workchain: int = 0, account: bytes = bytes(range(32))) -> str:
    payload = bytes((tag, workchain)) + account
    checksum = binascii.crc_hqx(payload, 0).to_bytes(2, "big")
    return base64.b64encode(payload + checksum).decode("ascii")


def test_matching_across_bounce_flags_and_base64_alphabets() -> None:
    raw = b"\x00" + bytes(range(32))
    assert account_id(_MAIN, testnet=False) == raw
    assert account_id(friendly(0x51), testnet=False) == raw
    assert account_id(_TEST, testnet=True) == raw
    assert account_id(friendly(0x91), testnet=True) == raw
    other = b"\xff" * 32
    standard = friendly(0xD1, account=other)
    urlsafe = standard.replace("/", "_").replace("+", "-")
    assert standard != urlsafe
    for address in (standard, urlsafe):
        assert account_id(address, testnet=True) == b"\x00" + other


def test_wrong_network_and_mixed_alphabets() -> None:
    with pytest.raises(ValueError):
        validate_destination(_MAIN, "", testnet=True)
    with pytest.raises(ValueError):
        validate_destination(_TEST, "", testnet=False)
    mixed = friendly(0x11, account=b"\xff" * 32).replace("/", "_", 1)
    assert "/" in mixed and "_" in mixed
    with pytest.raises(ValueError):
        account_id(mixed, testnet=False)


@pytest.mark.parametrize(
    "address",
    [
        "",
        "0:" + "01" * 32,
        _MAIN[:-1],
        _MAIN + "=",
        _MAIN[:-1] + "=",
        _MAIN[:-1] + "k",
        _MAIN[:3] + " " + _MAIN[4:],
        _MAIN[:-1] + "۱",
        _MAIN + "\n",
        friendly(0x12),
        friendly(0x11, workchain=1),
        friendly(0x11, workchain=255),
        friendly(0x51, account=bytes(32)),
    ],
)
def test_invalid_destination(address: str) -> None:
    with pytest.raises(ValueError):
        validate_destination(address, "", testnet=False)


def test_optional_plaintext_memo_fits_one_cell() -> None:
    for memo in ("", "000123", "خرید ۱۲۳", "a" * 123, "ت" * 61 + "1", "💎" * 30):
        validate_destination(_TEST, memo, testnet=True)


@pytest.mark.parametrize(
    "memo",
    [
        " ",
        " 001",
        "001 ",
        "a" * 124,
        "ت" * 62,
        "💎" * 31,
        "a\nb",
        "a\x00b",
        "a\u202eb",
        "a\u2066b",
        "a\u200bb",
        "a\ud800b",
    ],
)
def test_unsafe_memo(memo: str) -> None:
    with pytest.raises(ValueError):
        validate_destination(_MAIN, memo, testnet=False)
