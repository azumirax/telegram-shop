"""اثبات غیرمالی TON Connect با کلید و چالش ساختگی. بدون ورودی کلید یا پیام مالی."""

import base64
import os
import re
import secrets
import stat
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
    StateInit,
    WalletV5Data,
    WalletV5SubwalletID,
)
from tonutils.contracts.wallet import WalletV5R1

from app.fragment_source import account_id
from app.fragment_source.client import Payer
from app.fragment_source.ownership import proof_digest
from app.fragment_source.session import Identity

from . import _CODE, Stop, _Offline

_DOMAIN = "fragment.com"
_TEST = NetworkGlobalID.TESTNET
_DEMO_SECONDS = 60


def _check(condition: bool) -> None:
    if not condition:
        raise Stop("proof_rejected")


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
        data = proof_digest(request.address, request.payload, now)
        signature = self._key.sign(data).signature
        return Proof(bytes(self._key.verify_key), self._state, now, signature)


def _bind_account(
    address: str, public_key: bytes, state_init: bytes, network: NetworkGlobalID
) -> None:
    _check(type(state_init) is bytes and 0 < len(state_init) <= 8192)
    try:
        initial = StateInit.deserialize(Cell.one_from_boc(state_init).begin_parse())
        data = WalletV5Data.deserialize(initial.data.begin_parse(), network)
        canonical = StateInit(
            code=initial.code,
            data=WalletV5Data(data.public_key, data.subwallet_id).serialize(),
        ).serialize()
        _check(
            initial.code.hash.hex() == _CODE
            and data.subwallet_id.pack() == WalletV5SubwalletID(network=network).pack()
            and data.public_key.as_bytes == public_key
            and canonical.to_boc() == state_init
            and address == "0:" + canonical.hash.hex()
        )
    except Exception:  # noqa: BLE001 - خطای خام تجزیه BOC نباید در خروجی بیاید
        raise Stop("proof_rejected") from None


def public_identity(
    *, telegram_id: int, approved_address: str, payer: Payer
) -> Identity:
    """تطبیق فقط خواندنی حساب عمومی استاندارد V5R1، پیش از ارسال درخواست احراز."""
    try:
        _check(account_id(approved_address) == account_id(payer.address))
        _bind_account(
            payer.address,
            bytes.fromhex(payer.public_key),
            base64.b64decode(payer.state_init, validate=True),
            NetworkGlobalID.MAINNET,
        )
        return Identity(telegram_id, payer)
    except ValueError:
        raise Stop("proof_rejected") from None


def accept_demo(folder: Path, expected: Challenge, proof: Proof) -> None:
    """نشانی و چالش از درخواست مورد انتظارند. پاسخ کیف اجازه تعیین آنها را ندارد."""
    _check(type(expected) is Challenge and type(proof) is Proof)
    expected.check(proof.timestamp, int(time.time()))
    _bind_account(expected.address, proof.public_key, proof.state_init, _TEST)
    digest = proof_digest(expected.address, expected.payload, proof.timestamp)
    _verify(proof.public_key, proof.signature, digest)
    _reserve(folder, "accept", expected.payload)
    expected.check(proof.timestamp, int(time.time()))
