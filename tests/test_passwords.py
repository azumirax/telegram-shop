import asyncio
import hashlib
import threading

import pytest

from app.passwords import hash_password, verify_password

# نمونهٔ ثابت برای رمز آزمایشی «الف» با نمک ساختگی
SAMPLE = (
    "s1:000102030405060708090a0b0c0d0e0f:"
    "330abfe4e436831cd4b1abd8aa4a253e39ca04771c8481ce04ee63c05489cef9"
)


def test_unique_salts_and_exact_password() -> None:
    encoded = hash_password(" ع ")
    assert encoded.split(":")[1] != hash_password(" ع ").split(":")[1]
    assert asyncio.run(verify_password(" ع ", encoded))
    assert not asyncio.run(verify_password("ع", encoded))


def test_s1_compatibility() -> None:
    assert asyncio.run(verify_password("الف", SAMPLE))


@pytest.mark.parametrize("password", [None, 123, b"bytes", "", "\ud800"])
def test_invalid_password(password: str) -> None:
    assert not asyncio.run(verify_password(password, SAMPLE))
    with pytest.raises(ValueError, match="^Invalid password input$"):
        hash_password(password)


@pytest.mark.parametrize(
    "encoded",
    [
        None,
        SAMPLE.encode(),
        "",
        SAMPLE.replace("s1:", "s2:"),
        SAMPLE.replace("s1:", "s1:16:"),
        SAMPLE.replace("0001", "000x"),
        SAMPLE.replace("0001", "01"),
        SAMPLE[:-1],
        SAMPLE + "\n",
        SAMPLE + ":extra",
    ],
)
def test_malformed_hash(encoded: str) -> None:
    assert not asyncio.run(verify_password("الف", encoded))


def test_verification_offloads_scrypt(monkeypatch: pytest.MonkeyPatch) -> None:
    loop_thread = threading.get_ident()

    def check_thread(data: bytes, **kwargs: object) -> bytes:
        assert threading.get_ident() != loop_thread
        return bytes.fromhex(SAMPLE.split(":")[2])

    monkeypatch.setattr(hashlib, "scrypt", check_thread)
    assert asyncio.run(verify_password("الف", SAMPLE))
