"""احراز تازه برای یک تغییر مشخص. ثبت کلید فقط در ابزار خصوصی مالک انجام می‌شود."""

import base64
import hashlib
import json
import logging
import re
import secrets
import struct
from dataclasses import dataclass
from time import monotonic
from time import time as _now
from typing import Never

from cryptography.exceptions import InvalidSignature, UnsupportedAlgorithm
from cryptography.hazmat.primitives.hashes import SHA1
from cryptography.hazmat.primitives.twofactor import InvalidToken
from cryptography.hazmat.primitives.twofactor.totp import TOTP
from fastapi import HTTPException
from fido2.server import Fido2Server, reject_cross_origin
from fido2.utils import websafe_decode, websafe_encode
from fido2.webauthn import (
    AttestedCredentialData,
    AuthenticationResponse,
    PublicKeyCredentialRpEntity,
    PublicKeyCredentialUserEntity,
    ResidentKeyRequirement,
    UserVerificationRequirement,
)
from pydantic import BaseModel, ConfigDict, Field, HttpUrl, SecretStr
from redis.asyncio import Redis

from app.auth import Session, _cached, _valid_origin
from app.config import Settings
from app.passwords import verify_password

# Yubico در سطح INFO شناسه دستگاه را ثبت می‌کند.
logging.getLogger("fido2.server").setLevel(logging.WARNING)
_log = logging.getLogger("uvicorn.error")
_SECONDS = 90
_UV = UserVerificationRequirement.REQUIRED
_ALGORITHMS = (-7, -8, -257)
_INVALID = (
    ValueError,
    TypeError,
    LookupError,
    AttributeError,
    struct.error,
    OverflowError,
    RecursionError,
    InvalidSignature,
    InvalidToken,
    UnsupportedAlgorithm,
)


# صدور و بررسی بین همه نشست‌های مالک محدودند. هر تلاش قبل از بررسی
# یک جایگاه می‌گیرد و فقط موفقیت آن را آزاد می‌کند.
_START = """
local now = tonumber(redis.call('TIME')[1])
local window = tonumber(ARGV[1])
redis.call('ZREMRANGEBYSCORE', KEYS[1], '-inf', now - window)
if redis.call('ZCARD', KEYS[1]) >= tonumber(ARGV[2]) then return -1 end
redis.call('ZADD', KEYS[1], now, ARGV[3])
redis.call('EXPIRE', KEYS[1], window)
if ARGV[5] == 'issue' then
    if redis.call('SET', KEYS[2], ARGV[4], 'EX', ARGV[6], 'NX') then return 1 end
    return 0
end
local binding = redis.call('GET', KEYS[2])
if not binding or string.sub(binding,1,1) == '!' then return 0 end
if binding ~= ARGV[4] then redis.call('DEL', KEYS[2]); return 0 end
redis.call('SET', KEYS[2], ARGV[3], 'KEEPTTL')
return 1
"""

# رسیدن به پایان مهلت حین بررسی یا تکرار کد در چالشی دیگر هم باید رد شود.
_ACCEPT = """
if redis.call('GET', KEYS[2]) ~= ARGV[1] then return 0 end
redis.call('DEL', KEYS[2])
local last = math.max(tonumber(ARGV[2]), tonumber(redis.call('GET', KEYS[3]) or '0'))
local count = tonumber(ARGV[3])
if count > 0 or last > 0 then
    if count <= last then return 0 end
    redis.call('SET', KEYS[3], ARGV[3])
end
redis.call('ZREM', KEYS[1], ARGV[1])
return 1
"""


class Proof(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True, strict=True)
    challenge: str = Field(pattern=r"^[A-Za-z0-9_-]{43}$", repr=False)
    assertion: dict[str, object] | None = Field(default=None, repr=False)
    password: SecretStr | None = Field(default=None, max_length=128, repr=False)
    code: SecretStr | None = Field(default=None, max_length=6, repr=False)


def _server(origin: str) -> Fido2Server:
    if not _valid_origin(origin) or not origin.startswith("https://"):
        raise ValueError("HTTPS required")
    return Fido2Server(
        PublicKeyCredentialRpEntity(id=HttpUrl(origin).host, name="استارینو"),
        verify_origin=lambda actual: actual == origin,
        verify_top_origin=reject_cross_origin,
        timeout=_SECONDS * 1000,
        allowed_algorithms=_ALGORITHMS,
    )


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


@dataclass(frozen=True, repr=False)
class _Device:
    credential: AttestedCredentialData
    handle: bytes
    counter: int


def _devices(settings: Settings) -> dict[bytes, _Device]:
    raw = settings.owner_passkeys.get_secret_value()
    if not raw:
        return {}
    records = json.loads(raw)
    if not isinstance(records, list) or not records:
        raise ValueError
    devices = {}
    for record in records:
        credential = AttestedCredentialData(websafe_decode(record["credential"]))
        handle = websafe_decode(record["handle"])
        counter = record["counter"]
        if (
            record["origin"] != settings.panel_origin
            or record["actor"] != settings.owner_id
            or not credential.credential_id
            or credential.credential_id in devices
            or credential.public_key[3] not in _ALGORITHMS
            or len(handle) != 32
            or type(counter) is not int
            or not 0 <= counter < 2**32
        ):
            raise ValueError
        devices[credential.credential_id] = _Device(credential, handle, counter)
    return devices


class OwnerProof:
    """فقط بعد از کنترل Current و مجوز زنده مالک فراخوانی شود."""

    def __init__(self, cache: Redis, settings: Settings) -> None:
        self._cache = cache
        self._owner = settings.owner_id
        self._password = settings.owner_hash
        self._prefix = "panel:proof:" + _digest(str(self._owner).encode()) + ":"
        self._ready = False
        if not settings.accounts() or not (
            settings.owner_passkeys.get_secret_value()
            or settings.owner_totp.get_secret_value()
        ):
            return
        try:
            self._rp = _server(settings.panel_origin)
            self._devices = _devices(settings)
            otp = settings.owner_totp.get_secret_value()
            if otp and not re.fullmatch("[A-Z2-7]{32}", otp):
                raise ValueError
            self._totp = TOTP(base64.b32decode(otp), 6, SHA1(), 30) if otp else None
            self._config = _digest(
                json.dumps(
                    [
                        settings.accounts()[0].binding(settings.panel_origin),
                        settings.owner_passkeys.get_secret_value(),
                        otp,
                    ]
                ).encode()
            )
            self._ready = bool(self._devices or self._totp)
        except _INVALID:
            # خواندن CBOR/JSON نامعتبر نباید به لاگ شدن ورودی یا کاهش حفاظت بینجامد.
            _log.warning("owner_proof_disabled")

    def _binding(self, user: Session, intent: dict[str, object]) -> str:
        if not self._owner or user.actor_id != self._owner or not user.csrf:
            raise HTTPException(403, "forbidden")
        if not self._ready:
            raise HTTPException(503, "proof_unavailable")
        return _digest(
            json.dumps(
                [self._config, user.csrf, intent],
                sort_keys=True,
                allow_nan=False,
                separators=(",", ":"),
            ).encode()
        )

    async def _start(
        self, challenge: str, binding: str, *, issue: bool
    ) -> tuple[str, str, str]:
        attempts = self._prefix + ("issued" if issue else "attempts")
        key = self._prefix + "once:" + _digest(challenge.encode())
        claim = "!" + secrets.token_hex(16)
        result = await _cached(
            self._cache.eval(
                _START,
                2,
                attempts,
                key,
                60 if issue else 300,
                12 if issue else 5,
                claim,
                binding,
                "issue" if issue else "verify",
                _SECONDS,
            )
        )
        if result == -1:
            _log.warning("owner_proof_limited")
            raise HTTPException(429, "slow_down")
        if result != 1:
            _denied()
        return attempts, key, claim

    async def begin(
        self, user: Session, intent: dict[str, object]
    ) -> dict[str, object]:
        binding = self._binding(user, intent)
        token = secrets.token_bytes(32)
        challenge = websafe_encode(token)
        await self._start(challenge, binding, issue=True)
        public = None
        if self._devices:
            options, _ = self._rp.authenticate_begin(
                credentials=[d.credential for d in self._devices.values()],
                user_verification=_UV,
                challenge=token,
            )
            public = dict(options.public_key)
        return {
            "challenge": challenge,
            "expires_in": _SECONDS,
            "publicKey": public,
            "fallback": self._totp is not None,
        }

    def _passkey(
        self, challenge: str, assertion: dict[str, object]
    ) -> tuple[str, int, int]:
        if assertion.get("type") != "public-key":
            raise ValueError
        reply = AuthenticationResponse.from_dict(assertion)
        device = self._devices[reply.raw_id]
        if reply.response.user_handle not in (None, device.handle):
            raise ValueError
        self._rp.authenticate_complete(
            {"challenge": challenge, "user_verification": _UV},
            [device.credential],
            reply,
        )
        return (
            "passkey:" + _digest(reply.raw_id),
            device.counter,
            reply.response.authenticator_data.counter,
        )

    async def _check(self, proof: Proof) -> tuple[str, int, int]:
        if proof.assertion is not None:
            if proof.password is not None or proof.code is not None:
                raise ValueError
            return self._passkey(proof.challenge, proof.assertion)
        if not self._totp or not proof.password or not proof.code:
            raise ValueError
        code = proof.code.get_secret_value()
        if not re.fullmatch("[0-9]{6}", code) or not await verify_password(
            proof.password.get_secret_value(), self._password.get_secret_value()
        ):
            raise ValueError
        now = int(_now())
        self._totp.verify(code.encode(), now)
        return "otp", 0, now // 30

    async def verify(
        self, user: Session, intent: dict[str, object], proof: Proof | None
    ) -> None:
        binding = self._binding(user, intent)
        if not proof:
            _denied()
        attempts, key, claim = await self._start(proof.challenge, binding, issue=False)
        try:
            factor, initial, current = await self._check(proof)
        except _INVALID:
            # خروجی کتابخانه ممکن است شامل داده خام دستگاه باشد.
            _denied()
        if (
            await _cached(
                self._cache.eval(
                    _ACCEPT,
                    3,
                    attempts,
                    key,
                    self._prefix + factor,
                    claim,
                    initial,
                    current,
                )
            )
            != 1
        ):
            _denied()


def _denied() -> Never:
    _log.warning("owner_proof_rejected")
    raise HTTPException(403, "invalid_proof") from None


class Enrollment:
    """فرایند خصوصی ثبت اولیه. قابلیت ثبت از نشست پنل وجود ندارد."""

    def __init__(self, origin: str, actor: int) -> None:
        if not 0 < actor < 2**52:
            raise ValueError
        self._actor = actor
        self._origin = origin
        self._server = _server(origin)
        self._handle = secrets.token_bytes(32)
        options, self._state = self._server.register_begin(
            PublicKeyCredentialUserEntity(
                id=self._handle, name="owner", display_name="مالک استارینو"
            ),
            user_verification=_UV,
            resident_key_requirement=ResidentKeyRequirement.PREFERRED,
        )
        self.options = dict(options.public_key)
        self._deadline = monotonic() + _SECONDS

    def finish(self, response: dict[str, object]) -> SecretStr:
        state, self._state = self._state, None
        if not state or monotonic() >= self._deadline:
            raise ValueError("Expired enrollment")
        try:
            result = self._server.register_complete(state, response)
            key = result.credential_data
            if (
                not key
                or response.get("type") != "public-key"
                or response.get("rawId") != websafe_encode(key.credential_id)
            ):
                raise ValueError
            return SecretStr(
                json.dumps(
                    {
                        "origin": self._origin,
                        "actor": self._actor,
                        "credential": websafe_encode(bytes(key)),
                        "handle": websafe_encode(self._handle),
                        "counter": result.counter,
                    }
                )
            )
        except _INVALID:
            raise ValueError("Invalid enrollment") from None


def _enroll() -> None:
    """فقط روی میز کار قابل اعتماد مالک و در پوشه خصوصی خارج از مخزن."""
    import getpass
    import os
    import sys
    from pathlib import Path

    def private_file(path: str, value: str) -> None:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        with os.fdopen(fd, "w") as output:
            output.write(value)

    directory = Path.cwd().stat()
    if (
        not sys.stdin.isatty()
        or directory.st_uid != os.getuid()
        or directory.st_mode & 0o077
        or any((d / ".git").exists() for d in (Path.cwd(), *Path.cwd().parents))
    ):
        raise SystemExit("ثبت کلید فقط در ترمینال و پوشه خصوصی خارج از مخزن مجاز است.")
    try:
        registration = Enrollment(
            os.environ["SHOP_PANEL_ORIGIN"], int(os.environ["SHOP_OWNER_ID"])
        )
        private_file("creation.json", json.dumps(registration.options))
        reply = getpass.getpass(
            "پاسخ ثبت دستگاه در مبدا معتبر را وارد کنید. ورودی نمایش داده نمی‌شود. "
        )
        credential = registration.finish(json.loads(reply))
        private_file("credential.json", "[" + credential.get_secret_value() + "]")
    except (*_INVALID, OSError, EOFError):
        raise SystemExit(
            "ثبت ناموفق بود. ابتدا مبدا و مسیر خصوصی را بررسی کنید."
        ) from None


if __name__ == "__main__":
    _enroll()
