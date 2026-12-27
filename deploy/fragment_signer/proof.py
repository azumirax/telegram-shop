"""اثبات غیرمالی TON Connect با کلید و چالش ساختگی. بدون ورودی کلید یا پیام مالی."""

import os
import re
import secrets
import stat
import struct
import time
from collections.abc import Callable
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from typing import Literal

from nacl.exceptions import BadSignatureError
from nacl.signing import SigningKey, VerifyKey
from ton_core import (
    Cell,
    NetworkGlobalID,
    PrivateKey,
    SignatureDomain,
    StateInit,
    WalletV5Data,
)
from tonutils.contracts.wallet import WalletV5R1

from . import _CODE, Stop, _Offline

_DOMAIN = "fragment.com"
_TEST = NetworkGlobalID.TESTNET
_DEMO_SECONDS = 60


def _check(condition: bool) -> None:
    if not condition:
        raise Stop("proof_rejected")


def _digest(address: str, payload: str, timestamp: int) -> bytes:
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


def _verify(public_key: bytes, signature: bytes, data: bytes) -> None:
    _check(
        type(public_key) is bytes
        and len(public_key) == 32
        and type(signature) is bytes
        and len(signature) == 64
    )
    try:
        VerifyKey(public_key).verify(data, signature)
    except BadSignatureError:
        raise Stop("proof_rejected") from None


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
        and all(type(n) is int for n in (issued, timestamp, now, expires))
        and 0 < issued <= timestamp <= now < expires < 2**63
    )
    _verify(public_key, signature, _digest(address, payload, timestamp))


@dataclass(frozen=True, slots=True, repr=False)
class Challenge:
    address: str
    payload: str
    issued: int
    expires: int
    domain: str = _DOMAIN
    network: int = -3

    def check(self, timestamp: int, now: int) -> None:
        _check(
            self.domain == _DOMAIN
            and type(self.network) is int
            and self.network == -3
            and type(self.payload) is str
            and bool(re.fullmatch("starino-demo:[0-9a-f]{64}", self.payload))
            and all(type(n) is int for n in (self.issued, self.expires, timestamp, now))
            and 0 < self.issued <= timestamp <= now < self.expires < 2**63
            and self.expires - self.issued == _DEMO_SECONDS
        )


@dataclass(frozen=True, slots=True, repr=False)
class Proof:
    public_key: bytes
    state_init: bytes
    timestamp: int
    signature: bytes


def _reserve(folder: Path, phase: Literal["sign", "accept"], payload: str) -> None:
    """برای آزمون لینوکس. فقط نشانگر خالی با نام برگرفته از اثر چالش."""
    name = phase + "-" + sha256(payload.encode()).hexdigest()
    try:
        fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            info = os.fstat(fd)
            _check(info.st_uid == os.geteuid() and stat.S_IMODE(info.st_mode) == 0o700)
            marker = os.open(
                name,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                0o600,
                dir_fd=fd,
            )
            try:
                os.fsync(marker)
            finally:
                os.close(marker)
            os.fsync(fd)
        finally:
            os.close(fd)
    except OSError:
        raise Stop("proof_rejected") from None


class DemoAuthenticator:
    """یک کلید موقت مستقل و تنها یک چالش محلی. هیچ قابلیت ارسال یا بازیابی کلید ندارد."""

    def __init__(self, folder: Path) -> None:
        self._folder = folder
        self._key = SigningKey.generate()
        wallet = WalletV5R1.from_private_key(_Offline(), PrivateKey(bytes(self._key)))
        self._state = wallet.state_init.serialize().to_boc()
        issued = int(time.time())
        self._deadline = time.monotonic() + _DEMO_SECONDS
        self._request = Challenge(
            wallet.address.to_str(is_user_friendly=False),
            "starino-demo:" + secrets.token_hex(32),
            issued,
            issued + _DEMO_SECONDS,
        )

    @property
    def request(self) -> Challenge:
        return self._request

    def prove(
        self, request: Challenge, *, approve_login: Callable[[Challenge], bool]
    ) -> Proof:
        _check(type(request) is Challenge and request == self._request)
        request.check(request.issued, int(time.time()))
        _check(approve_login(request) is True)
        _reserve(self._folder, "sign", request.payload)
        now = int(time.time())
        request.check(now, now)
        _check(time.monotonic() < self._deadline)
        data = _digest(request.address, request.payload, now)
        signature = self._key.sign(SignatureDomain(_TEST).data_to_sign(data)).signature
        return Proof(bytes(self._key.verify_key), self._state, now, signature)


def accept_demo(folder: Path, expected: Challenge, proof: Proof) -> None:
    """نشانی و چالش از درخواست مورد انتظارند. پاسخ کیف اجازه تعیین آنها را ندارد."""
    _check(type(expected) is Challenge and type(proof) is Proof)
    expected.check(proof.timestamp, int(time.time()))
    _check(type(proof.state_init) is bytes and 0 < len(proof.state_init) <= 8192)
    try:
        initial = StateInit.deserialize(
            Cell.one_from_boc(proof.state_init).begin_parse()
        )
        data = WalletV5Data.deserialize(initial.data.begin_parse(), _TEST)
        canonical = StateInit(
            code=initial.code,
            data=WalletV5Data(data.public_key, data.subwallet_id).serialize(),
        ).serialize()
        _check(
            initial.code.hash.hex() == _CODE
            and data.subwallet_id.pack() == 0x7FFFFFFD
            and data.public_key.as_bytes == proof.public_key
            and canonical.to_boc() == proof.state_init
            and expected.address == "0:" + canonical.hash.hex()
        )
    except Exception:  # noqa: BLE001 - خطای خام تجزیه BOC نباید در خروجی بیاید
        raise Stop("proof_rejected") from None
    digest = _digest(expected.address, expected.payload, proof.timestamp)
    _verify(
        proof.public_key, proof.signature, SignatureDomain(_TEST).data_to_sign(digest)
    )
    _reserve(folder, "accept", expected.payload)
    expected.check(proof.timestamp, int(time.time()))
