"""ثبت نخست در آزمایش. API فقط پرونده دستگاه را می‌خواند."""

import hashlib
import hmac
import secrets
import time
from pathlib import Path
from typing import Annotated, Literal

from fastapi import APIRouter, HTTPException, Request
from fido2.utils import websafe_decode
from pydantic import BaseModel, ConfigDict, Field, SecretStr
from redis.asyncio import Redis

from app.auth import Session, _cached
from app.config import Settings
from app.owner_proof import Enrollment, OwnerProof, Proof, _devices, _server
from app.panel import Body, Current, _auth, _shop
from app.passwords import verify_password
from app.private_data import PrivateData
from app.service_settings import trial_owner

router = APIRouter(prefix="/api/owner")
_CONSOLE_TIMEOUT = 300
_STAGE_TIMEOUT = 90
_LIMIT = """
local tries=redis.call('INCR',KEYS[1])
if tries==1 then redis.call('EXPIRE',KEYS[1],300) end
return tries
"""
# قفل منطقی روی مرحله قبلی. لغو، تایید یا انقضا فقط یک برنده دارد.
_STEP = """
if redis.call('GET', KEYS[2]) ~= ARGV[1] then return 0 end
local old = redis.call('GET', KEYS[1]) or ''
if old ~= ARGV[2] then return 0 end
if ARGV[3]=='' then redis.call('DEL',KEYS[1])
else redis.call('SET',KEYS[1],ARGV[3],'EX',ARGV[4]) end
return 1
"""


class DeviceRecord(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True, strict=True)
    generation: str = Field(pattern="^[a-f0-9]{64}$", repr=False)
    keys: str = Field(default="", repr=False)


class DeviceStore:
    def __init__(self, settings: Settings, path: Path = Path("/run/shop-device")):
        if (
            not settings.device_store
            or settings.environment != "staging"
            or settings.production_allowed
            or not settings.accounts()
            or settings.trial_owner_id != settings.owner_id
            or settings.owner_passkeys.get_secret_value()
            or settings.owner_totp.get_secret_value()
        ):
            raise ValueError("Private enrollment unavailable")
        _server(settings.panel_origin)
        self.path = path / "owner.bin"
        self.base = settings
        self.cipher = PrivateData(settings.data_key)
        self.context = "panel-device:" + settings.panel_origin

    def seal(self, record: DeviceRecord) -> bytes:
        return self.cipher.encrypt(
            record.model_dump_json(), purpose=self.context, user_id=self.base.owner_id
        )

    def current(self) -> Settings:
        try:
            if (
                self.path.is_symlink()
                or self.path.stat().st_mode & 0o077
                or self.path.stat().st_size > 16384
            ):
                raise ValueError
            value = self.cipher.decrypt(
                self.path.read_bytes(), purpose=self.context, user_id=self.base.owner_id
            )
            record = DeviceRecord.model_validate_json(value)
            result = self.base.model_copy(
                update={"owner_passkeys": SecretStr(record.keys)}
            )
            result._device_generation = record.generation
            if record.keys and len(_devices(result)) != 1:
                raise ValueError
            return result
        except (OSError, ValueError, TypeError, LookupError, AttributeError):
            raise HTTPException(503, "device_unavailable") from None


class Pending(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True, strict=True)
    step: Literal["register", "prove", "console", "check"]
    session: str = Field(repr=False)
    challenge: str = Field(default="", repr=False)
    handle: str = Field(default="", repr=False)
    keys: str = Field(default="", repr=False)
    code_hash: str = Field(default="", repr=False)
    until: int = 0


def _conflict() -> HTTPException:
    return HTTPException(409, "expired_or_used")


class Exchange:
    """داده موقت رمز شده به مالک، مبدا، نسل کلید و نشست جاری مقید است."""

    def __init__(self, settings: Settings, cache: Redis):
        self.settings = settings
        self.cache = cache
        self.cipher = PrivateData(settings.data_key)
        self.binding = settings.accounts()[0].binding(settings.panel_origin)
        self.prefix = "panel:device:" + self.binding
        self.pending = self.prefix + ":step"

    async def load(self) -> tuple[bytes, Pending | None]:
        value = await _cached(self.cache.get(self.pending))
        if not value:
            return b"", None
        if not isinstance(value, bytes):
            raise _conflict()
        plain = self.cipher.decrypt(
            value, purpose=self.pending, user_id=self.settings.owner_id
        )
        state = Pending.model_validate_json(plain)
        if state.until <= time.time():
            raise _conflict()
        return value, state

    async def advance(
        self, old: bytes, session: str, state: Pending | None, ttl: int = _STAGE_TIMEOUT
    ) -> None:
        encrypted = b""
        if state:
            state.until = int(time.time()) + ttl
            encrypted = self.cipher.encrypt(
                state.model_dump_json(),
                purpose=self.pending,
                user_id=self.settings.owner_id,
            )
        if (
            await _cached(
                self.cache.eval(
                    _STEP, 2, self.pending, session, self.binding, old, encrypted, ttl
                )
            )
            != 1
        ):
            raise _conflict()

    async def limit(self, name: str) -> None:
        if await _cached(self.cache.eval(_LIMIT, 1, self.prefix + ":" + name)) > 5:
            raise HTTPException(429, "slow_down")

    async def approve(self, code: str) -> str:
        """فقط کنسول. مصرف اتمی پیش از تغییر پرونده، حتی در صورت قطع فرایند."""
        old, state = await self.load()
        if (
            not state
            or state.step != "console"
            or self.settings.owner_passkeys.get_secret_value()
        ):
            raise _conflict()
        await self.limit("console")
        if not hmac.compare_digest(
            state.code_hash, hashlib.sha256(code.encode()).hexdigest()
        ):
            raise HTTPException(403, "invalid_confirmation")
        candidate = self.settings.model_copy(
            update={"owner_passkeys": SecretStr(state.keys)}
        )
        if len(_devices(candidate)) != 1:
            raise _conflict()
        await self.advance(old, state.session, None)
        return state.keys


class Simple(Body):
    action: Literal["status", "cancel", "test"]


class Start(Body):
    action: Literal["start"]
    password: SecretStr = Field(min_length=1, max_length=128, repr=False)


class Register(Body):
    action: Literal["register"]
    credential: dict[str, object] = Field(repr=False)


class AssertKey(Body):
    action: Literal["prove", "check"]
    assertion: dict[str, object] = Field(repr=False)


Command = Annotated[
    Simple | Start | Register | AssertKey, Field(discriminator="action")
]


def _intent(step: str) -> dict[str, object]:
    return {"scope": "owner-device", "operation": step}


async def _begin_assertion(
    tx: Exchange, user: Session, session: str, old: bytes, keys: str = ""
) -> dict[str, object]:
    settings = tx.settings
    if keys:
        settings = settings.model_copy(update={"owner_passkeys": SecretStr(keys)})
    stage: Literal["prove", "check"] = "prove" if keys else "check"
    options = await OwnerProof(tx.cache, settings).begin(user, _intent(stage))
    pending = Pending(
        step=stage, session=session, challenge=str(options["challenge"]), keys=keys
    )
    await tx.advance(old, session, pending)
    return {"publicKey": options["publicKey"], "expires_in": _STAGE_TIMEOUT}


async def _flow(
    tx: Exchange, user: Session, session: str, body: Command
) -> dict[str, object]:
    settings = tx.settings
    active = bool(settings.owner_passkeys.get_secret_value())
    old, state = await tx.load()
    own = state is not None and state.session == session
    if body.action == "status":
        if own and state and state.step == "console":
            return {
                "state": "pending",
                "expires_in": max(0, state.until - int(time.time())),
            }
        return {"state": "active" if active else "empty"}
    if body.action == "cancel":
        if own:
            await tx.advance(old, session, None)
        return {"state": "active" if active else "empty"}
    if body.action == "test" and active:
        return await _begin_assertion(tx, user, session, old)
    if isinstance(body, Start) and not active:
        await tx.limit("password")
        if not await verify_password(
            body.password.get_secret_value(), settings.owner_hash.get_secret_value()
        ):
            raise HTTPException(403, "forbidden")
        if (
            state
            and state.step == "console"
            and await _cached(tx.cache.get(state.session)) == tx.binding.encode()
        ):
            raise _conflict()
        enrollment = Enrollment(settings.panel_origin, user.actor_id)
        options = enrollment.options
        await tx.advance(
            old,
            session,
            Pending(
                step="register",
                session=session,
                challenge=options["challenge"],
                handle=options["user"]["id"],
            ),
        )
        return {"publicKey": options, "expires_in": _STAGE_TIMEOUT}
    if not own or state is None or state.step != body.action:
        raise _conflict()
    if isinstance(body, Register) and not active:
        registration = Enrollment(
            settings.panel_origin,
            user.actor_id,
            handle=websafe_decode(state.handle),
            challenge=websafe_decode(state.challenge),
        )
        try:
            keys = "[" + registration.finish(body.credential).get_secret_value() + "]"
        except ValueError:
            await tx.advance(old, session, None)
            raise HTTPException(403, "invalid_registration") from None
        return await _begin_assertion(tx, user, session, old, keys)
    if not isinstance(body, AssertKey) or active != (body.action == "check"):
        raise _conflict()
    if not active:
        settings = settings.model_copy(update={"owner_passkeys": SecretStr(state.keys)})
    await OwnerProof(tx.cache, settings).verify(
        user,
        _intent(state.step),
        Proof(challenge=state.challenge, assertion=body.assertion),
    )
    if active:
        await tx.advance(old, session, None)
        return {"state": "verified"}
    code = f"{secrets.randbelow(10**12):012d}"
    pending = Pending(
        step="console",
        session=session,
        keys=state.keys,
        code_hash=hashlib.sha256(code.encode()).hexdigest(),
    )
    await tx.advance(old, session, pending, _CONSOLE_TIMEOUT)
    return {"code": code, "expires_in": _CONSOLE_TIMEOUT}


@router.post("/device")
async def device(request: Request, user: Current, body: Command) -> dict[str, object]:
    store: DeviceStore | None = getattr(request.app.state, "devices", None)
    if not store:
        raise HTTPException(503, "device_unavailable")
    shop = _shop(request)
    async with shop.engine.begin() as db:
        await trial_owner(shop, db, user.actor_id)
    settings = store.current()
    if user.actor_id != settings.owner_id:
        raise PermissionError
    session = _auth(request).session_key(request)
    return await _flow(Exchange(settings, request.app.state.cache), user, session, body)
