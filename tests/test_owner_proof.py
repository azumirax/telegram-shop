"""فقط اعتبارنامه‌های موقت. مبدا و دستگاه در حافظه شبیه‌سازی می‌شوند."""

import asyncio
import base64
import hashlib
import secrets
from collections import defaultdict
from unittest.mock import MagicMock

import pytest
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.hashes import SHA1, SHA256
from cryptography.hazmat.primitives.twofactor.totp import TOTP
from fastapi import HTTPException
from fido2.cose import ES256
from fido2.utils import websafe_decode, websafe_encode
from fido2.webauthn import (
    AttestationObject,
    AttestedCredentialData,
    AuthenticatorData,
    CollectedClientData,
)
from pydantic import SecretStr, ValidationError
from redis.asyncio import Redis
from redis.exceptions import RedisError

from app import owner_proof
from app.auth import Session
from app.config import Settings
from app.owner_proof import Enrollment, OwnerProof, Proof
from app.passwords import hash_password

ACTOR = 101
ORIGIN = "https://panel.example"
RP = "panel.example"
UV = AuthenticatorData.FLAG.UV
UP = AuthenticatorData.FLAG.UP
USER = Session(ACTOR, secrets.token_hex(32))
INTENT: dict[str, object] = {
    "action": "limit",
    "revision": 1,
    "value": {"day": "42"},
    "reason": "نمونه",
}
DEMO_PASSWORD = secrets.token_urlsafe(16)
OTP = secrets.token_bytes(20)
NOW = 1770000100


class Cache:
    """مدل دستورهای اتمیک Redis با امکان شبیه‌سازی انقضا."""

    def __init__(self) -> None:
        self.entries: dict[str, str] = {}
        self.rates: dict[str, set[str]] = defaultdict(set)
        self.redis = MagicMock(spec=Redis)
        self.redis.eval = self.eval

    async def eval(
        self, script: str, n: int, attempts: str, key: str, *args: str
    ) -> int:
        if n == 2:
            assert script == owner_proof._START
            window, limit, claim, binding, mode, seconds = args
            assert int(seconds) == 90
            if len(self.rates[attempts]) >= int(limit):
                return -1
            self.rates[attempts].add(claim)
            if mode == "issue":
                assert int(window) == 60 and key not in self.entries
                self.entries[key] = binding
                return 1
            assert int(window) == 300
            saved = self.entries.get(key)
            if not saved or saved.startswith("!"):
                return 0
            if saved != binding:
                del self.entries[key]
                return 0
            self.entries[key] = claim
            return 1
        assert script == owner_proof._ACCEPT and n == 3
        factor, claim, initial, current = args
        if self.entries.get(key) != claim:
            return 0
        del self.entries[key]
        last = max(int(initial), int(self.entries.get(factor, 0)))
        if last or current:
            if int(current) <= last:
                return 0
            self.entries[factor] = str(current)
        self.rates[attempts].discard(claim)
        return 1


class Device:
    def __init__(self) -> None:
        self.secret = ec.generate_private_key(ec.SECP256R1())
        self.id = secrets.token_bytes(32)
        key = self.secret.public_key().public_numbers()
        self.credential = AttestedCredentialData.create(
            bytes(16),
            self.id,
            ES256(
                {
                    1: 2,
                    3: -7,
                    -1: 1,
                    -2: key.x.to_bytes(32, "big"),
                    -3: key.y.to_bytes(32, "big"),
                }
            ),
        )
        self.enrollment = Enrollment(ORIGIN, ACTOR)
        self.handle = self.enrollment.options["user"]["id"]

    def registration(self) -> dict[str, object]:
        data = AuthenticatorData.create(
            hashlib.sha256(RP.encode()).digest(),
            UP | UV | AuthenticatorData.FLAG.AT,
            0,
            self.credential,
        )
        response = AttestationObject.create("none", data, {})
        client = CollectedClientData.create(
            "webauthn.create", self.enrollment.options["challenge"], ORIGIN
        )
        return {
            "type": "public-key",
            "rawId": websafe_encode(self.id),
            "response": {
                "clientDataJSON": websafe_encode(client),
                "attestationObject": websafe_encode(response),
            },
        }

    def enroll(self) -> SecretStr:
        registered = self.enrollment.finish(self.registration())
        return SecretStr("[" + registered.get_secret_value() + "]")

    def assertion(
        self,
        token: str,
        *,
        rp: str = RP,
        origin: str = ORIGIN,
        flags: AuthenticatorData.FLAG = UP | UV,
        counter: int = 0,
        cross: bool = False,
    ) -> dict[str, object]:
        data = AuthenticatorData.create(
            hashlib.sha256(rp.encode()).digest(), flags, counter
        )
        client = CollectedClientData.create(
            "webauthn.get", token, origin, cross_origin=cross
        )
        signature = self.secret.sign(data + client.hash, ec.ECDSA(SHA256()))
        return {
            "id": websafe_encode(self.id),
            "rawId": websafe_encode(self.id),
            "type": "public-key",
            "response": {
                "authenticatorData": websafe_encode(data),
                "clientDataJSON": websafe_encode(client),
                "signature": websafe_encode(signature),
                "userHandle": self.handle,
            },
        }


@pytest.fixture(scope="module")
def settings() -> Settings:
    return Settings(
        environment="test",
        db_password=SecretStr("x" * 32),
        redis_password=SecretStr("y" * 32),
        owner_id=ACTOR,
        owner_username="demo",
        owner_hash=SecretStr(hash_password(DEMO_PASSWORD)),
        panel_origin=ORIGIN,
        owner_totp=SecretStr(base64.b32encode(OTP).decode()),
        owner_passkeys=SecretStr(""),
    )


@pytest.fixture
def cache() -> Cache:
    return Cache()


async def issue(service: OwnerProof, user: Session = USER) -> str:
    challenge = await service.begin(user, INTENT)
    assert challenge["expires_in"] == 90
    return str(challenge["challenge"])


def factors(challenge: str) -> Proof:
    code = TOTP(OTP, 6, SHA1(), 30).generate(NOW).decode()
    return Proof.model_validate(
        {"challenge": challenge, "password": DEMO_PASSWORD, "code": code}
    )


def test_passkey_bootstrap(
    settings: Settings, cache: Cache, caplog: pytest.LogCaptureFixture
) -> None:
    d = Device()
    enrolled = d.enroll()
    with pytest.raises(ValueError):
        d.enroll()
    original = settings.model_copy(update={"owner_totp": SecretStr("")})
    active = original.model_copy(update={"owner_passkeys": enrolled})
    rotated = active.model_copy(update={"owner_passkeys": Device().enroll()})
    assert (
        len(
            {
                s.accounts()[0].binding(ORIGIN)
                for s in (original, active, rotated, settings)
            }
        )
        == 4
    )
    store = OwnerProof(cache.redis, active)

    async def run() -> None:
        options = await store.begin(USER, INTENT)
        public = options["publicKey"]
        assert isinstance(public, dict)
        assert public["rpId"] == RP and public["userVerification"] == "required"
        challenge = public["challenge"]
        assert (
            len(websafe_decode(challenge)) == 32 and challenge == options["challenge"]
        )
        assert public["allowCredentials"][0]["id"] == websafe_encode(d.id)
        assert not options["fallback"]
        proof = Proof(challenge=challenge, assertion=d.assertion(challenge))
        assert challenge not in repr(proof)
        await store.verify(USER, INTENT, proof)
        with pytest.raises(HTTPException):
            await store.verify(USER, INTENT, proof)
        for count in [0, 3, 3, 0]:
            token = await issue(store)
            key = Proof(challenge=token, assertion=d.assertion(token, counter=count))
            if any("passkey" in k for k in cache.entries):
                with pytest.raises(HTTPException):
                    await store.verify(USER, INTENT, key)
            else:
                await store.verify(USER, INTENT, key)
        assert d.id.hex() not in caplog.text and challenge not in caplog.text

    asyncio.run(run())


@pytest.mark.parametrize(
    "case",
    [
        "rp",
        "origin",
        "uv",
        "up",
        "other_key",
        "wrong_challenge",
        "signature",
        "handle",
        "cross",
        "malformed",
    ],
)
def test_webauthn_negative(settings: Settings, cache: Cache, case: str) -> None:
    d = Device()
    store = OwnerProof(
        cache.redis, settings.model_copy(update={"owner_passkeys": d.enroll()})
    )

    async def run() -> None:
        token = await issue(store)
        assertion = d.assertion(
            websafe_encode(secrets.token_bytes(32))
            if case == "wrong_challenge"
            else token,
            rp="other.example" if case == "rp" else RP,
            origin="https://sub." + RP if case == "origin" else ORIGIN,
            flags=UP if case == "uv" else UV if case == "up" else UP | UV,
            cross=case == "cross",
        )
        response = assertion["response"]
        assert isinstance(response, dict)
        if case == "signature":
            response["signature"] = "AA"
        if case == "handle":
            response["userHandle"] = "AA"
        if case == "malformed":
            assertion = {"type": "public-key"}
        if case == "other_key":
            assertion = Device().assertion(token)
        with pytest.raises(HTTPException) as denied:
            await store.verify(
                USER, INTENT, Proof(challenge=token, assertion=assertion)
            )
        assert denied.value.status_code == 403
        with pytest.raises(HTTPException):
            await store.verify(
                USER, INTENT, Proof(challenge=token, assertion=d.assertion(token))
            )

    asyncio.run(run())


@pytest.mark.parametrize("invalid", ["password", "code", "password_only", "code_only"])
def test_fallback_requires_both(
    cache: Cache, settings: Settings, invalid: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(owner_proof, "_now", lambda: NOW)
    store = OwnerProof(cache.redis, settings)

    async def run() -> None:
        proof = factors(await issue(store))
        assert proof.code
        wrong = "123456" if proof.code.get_secret_value() != "123456" else "654321"
        field, value = {
            "password": ("password", SecretStr("wrong")),
            "code": ("code", SecretStr(wrong)),
            "password_only": ("code", None),
            "code_only": ("password", None),
        }[invalid]
        with pytest.raises(HTTPException):
            await store.verify(USER, INTENT, proof.model_copy(update={field: value}))

    asyncio.run(run())


def test_one_use_even_with_concurrent_challenges(
    settings: Settings, cache: Cache, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(owner_proof, "_now", lambda: NOW)

    async def run() -> None:
        store = OwnerProof(cache.redis, settings)
        a, b = factors(await issue(store)), factors(await issue(store))
        results = await asyncio.gather(
            *(store.verify(USER, INTENT, p) for p in (a, a, b)), return_exceptions=True
        )
        assert (
            results.count(None) == 1
            and sum(isinstance(e, HTTPException) for e in results) == 2
        )
        assert DEMO_PASSWORD not in repr(a) + str(cache.entries)
        assert a.challenge not in str(cache.entries)
        assert USER.csrf not in str(cache.entries)
        assert "نمونه" not in str(cache.entries)

    asyncio.run(run())


@pytest.mark.parametrize(
    "changes",
    [
        {"action": "resume"},
        {"value": {"day": "43"}},
        {"revision": 2},
        {"reason": "جدید"},
        {},
    ],
)
def test_exact_change_and_session(
    settings: Settings, cache: Cache, changes: dict[str, object]
) -> None:
    d = Device()
    store = OwnerProof(
        cache.redis, settings.model_copy(update={"owner_passkeys": d.enroll()})
    )

    async def run() -> None:
        token = await issue(store)
        user = USER if changes else Session(ACTOR, "different-session")
        with pytest.raises(HTTPException):
            await store.verify(
                user,
                {**INTENT, **changes},
                Proof(challenge=token, assertion=d.assertion(token)),
            )

    asyncio.run(run())


def test_no_proof_expiry_and_nonowner(settings: Settings, cache: Cache) -> None:
    store = OwnerProof(cache.redis, settings)

    async def run() -> None:
        other = Session(ACTOR + 1, USER.csrf)
        with pytest.raises(HTTPException):
            await store.begin(other, INTENT)
        with pytest.raises(HTTPException):
            await store.verify(USER, INTENT, None)
        proof = factors(await issue(store))
        with pytest.raises(HTTPException):
            await store.verify(other, INTENT, proof)
        cache.entries.clear()
        with pytest.raises(HTTPException):
            await store.verify(USER, INTENT, proof)
        with pytest.raises(ValidationError):
            Proof.model_validate({"challenge": "invalid", "unexpected": True})

    asyncio.run(run())


def test_limits_apply_across_sessions(settings: Settings, cache: Cache) -> None:
    store = OwnerProof(cache.redis, settings)

    async def run() -> None:
        for n in range(12):
            session = Session(ACTOR, secrets.token_hex(32))
            token = await issue(store, session)
            with pytest.raises(HTTPException) as denied:
                await store.verify(session, INTENT, Proof(challenge=token))
            assert denied.value.status_code == (403 if n < 5 else 429)
        with pytest.raises(HTTPException) as denied:
            await issue(store)
        assert denied.value.status_code == 429

    asyncio.run(run())


def test_disabled_and_cache_failure(settings: Settings, cache: Cache) -> None:
    for changed in (
        {"owner_totp": SecretStr("")},
        {"panel_origin": "http://localhost:8765"},
        {"owner_passkeys": SecretStr("invalid")},
    ):
        store = OwnerProof(cache.redis, settings.model_copy(update=changed))
        with pytest.raises(HTTPException) as unavailable:
            asyncio.run(issue(store))
        assert unavailable.value.status_code == 503
    redis = MagicMock(spec=Redis)

    async def offline(*args: object) -> None:
        raise RedisError

    redis.eval = offline
    with pytest.raises(HTTPException) as error:
        asyncio.run(issue(OwnerProof(redis, settings)))
    assert error.value.status_code == 503


@pytest.mark.parametrize("scenario", ["expired", "substitution", "replay"])
def test_sales_section_passkey(settings: Settings, cache: Cache, scenario: str) -> None:
    from uuid import uuid4

    from app.fragment_api import Change

    device = Device()
    store = OwnerProof(
        cache.redis, settings.model_copy(update={"owner_passkeys": device.enroll()})
    )
    patch = {
        "revision": "7",
        "action": "configure",
        "section": "stars",
        "confirmed": True,
        "change_id": str(uuid4()),
        "reason": "آزمون قیمت",
        "value": {
            "min_units": 50,
            "max_units": 100,
            "enabled": True,
            "quote_seconds": 60,
            "max_fee_toman": 1,
            "min_profit_toman": 1,
            "markup_toman": 100,
            "markup_bps": 0,
        },
    }
    intent = Change.model_validate(patch).intent()

    async def run() -> None:
        token = str((await store.begin(USER, intent))["challenge"])
        proof = Proof(challenge=token, assertion=device.assertion(token))
        other = intent
        if scenario == "expired":
            cache.entries.clear()
        elif scenario == "substitution":
            other = Change.model_validate(
                {**patch, "section": "giveaway_stars"}
            ).intent()
        else:
            await store.verify(USER, intent, proof)
        with pytest.raises(HTTPException):
            await store.verify(USER, other, proof)

    asyncio.run(run())
