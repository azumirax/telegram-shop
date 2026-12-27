import hashlib
import hmac
import re
import secrets
from collections.abc import Awaitable
from dataclasses import dataclass

from fastapi import HTTPException, Request, Response
from pydantic import HttpUrl
from redis.asyncio import Redis
from redis.exceptions import RedisError

from app.passwords import verify_password

_SESSION_SECONDS = 30 * 60
_DUMMY_HASH = f"s1:{'00' * 16}:{'00' * 32}"

# افزایش شمارنده و تعیین مهلت برای همه پردازه‌ها یک عمل اتمی است.
_LIMIT_LOGIN = """
local function retry(key, limit, window)
    local count = redis.call('INCR', key)
    if count == 1 then redis.call('EXPIRE', key, window) end
    if count > limit then return math.max(1, redis.call('TTL', key)) end
    return 0
end
local delay = retry(KEYS[1], 12, 60)
if delay > 0 then return delay end
return retry(KEYS[2], 5, 300)
"""


@dataclass(frozen=True, slots=True, repr=False)
class Account:
    actor_id: int
    username: str
    password_hash: str
    factor_digest: str = ""

    def binding(self, origin: str) -> str:
        """با تغییر حساب، رمز، عامل تایید یا مبدا، نشست قبلی از اعتبار می‌افتد."""
        data = f"{self.actor_id}:{self.username}:{self.password_hash}:{origin}"
        if self.factor_digest:
            data += ":" + self.factor_digest
        return hashlib.sha256(data.encode()).hexdigest()


@dataclass(frozen=True, slots=True, repr=False)
class Session:
    actor_id: int
    csrf: str


def _valid_origin(origin: str) -> bool:
    try:
        url = HttpUrl(origin)
    except ValueError:
        return False
    if (
        str(url) != origin + "/"
        or url.username
        or url.password
        or not url.host
        or "*" in url.host
    ):
        return False
    if url.scheme == "https":
        return url.port != 0
    return url.host in {"localhost", "127.0.0.1"} and url.port not in {0, 80}


async def _cached[T](command: Awaitable[T]) -> T:
    try:
        return await command
    except (RedisError, TimeoutError):
        raise HTTPException(503, "unavailable") from None


def _session_key(token: str) -> str:
    return "panel:session:" + hashlib.sha256(token.encode()).hexdigest()


def _csrf(token: str) -> str:
    return hmac.digest(token.encode(), b"csrf", "sha256").hex()


class Auth:
    def __init__(self, cache: Redis, accounts: tuple[Account, ...], origin: str):
        self._cache = cache
        self._origin = origin
        self._secure = origin.startswith("https://")
        self._cookie = "__Host-shop" if self._secure else "shop_session"
        self._accounts: dict[str, Account] = {}
        if not _valid_origin(origin) or not 1 <= len(accounts) <= 2:
            return
        if len({a.actor_id for a in accounts}) != len(accounts):
            return
        if len({a.username for a in accounts}) != len(accounts):
            return
        for a in accounts:
            if type(a.actor_id) is not int or not 0 < a.actor_id < 2**52:
                return
            if not a.username.strip() or not re.fullmatch(
                r"s1:[0-9a-f]{32}:[0-9a-f]{64}", a.password_hash
            ):
                return
        self._accounts = {a.username: a for a in accounts}

    def _check_request(self, request: Request, *, write: bool) -> None:
        if not self._accounts:
            raise HTTPException(503, "unavailable")
        headers = request.headers
        if (write or "origin" in headers) and headers.getlist("origin") != [
            self._origin
        ]:
            raise HTTPException(403, "forbidden")
        if write:
            types = headers.getlist("content-type")
            if (
                request.method != "POST"
                or len(types) != 1
                or types[0].partition(";")[0].strip().lower() != "application/json"
            ):
                raise HTTPException(403, "forbidden")

    def _token(self, request: Request) -> str:
        token = request.cookies.get(self._cookie, "")
        return token if re.fullmatch("[0-9a-f]{64}", token) else ""

    def session_key(self, request: Request) -> str:
        return _session_key(self._checked_token(request, write=True))

    def _checked_token(self, request: Request, *, write: bool) -> str:
        self._check_request(request, write=write)
        token = self._token(request)
        if not token:
            raise HTTPException(401, "unauthorized")
        if write:
            values = request.headers.getlist("x-csrf-token")
            if len(values) != 1 or not hmac.compare_digest(
                values[0].encode(), _csrf(token).encode()
            ):
                raise HTTPException(403, "forbidden")
        return token

    async def login(
        self, request: Request, response: Response, username: str, password: str
    ) -> Session:
        self._check_request(request, write=True)
        attempts = (
            "panel:attempts:"
            + hashlib.sha256(username.encode(errors="replace")).hexdigest()
        )
        delay = await _cached(
            self._cache.eval(_LIMIT_LOGIN, 2, "panel:attempts", attempts)
        )
        if delay:
            raise HTTPException(429, "slow_down", headers={"Retry-After": str(delay)})

        account = self._accounts.get(username)
        encoded = account.password_hash if account else _DUMMY_HASH
        if not await verify_password(password, encoded) or account is None:
            raise HTTPException(401, "unauthorized")

        old_token = self._token(request)
        keys = [attempts]
        if old_token:
            keys.append(_session_key(old_token))
        await _cached(self._cache.delete(*keys))
        token = secrets.token_hex(32)
        await _cached(
            self._cache.set(
                _session_key(token), account.binding(self._origin), ex=_SESSION_SECONDS
            )
        )
        response.set_cookie(
            self._cookie,
            token,
            max_age=_SESSION_SECONDS,
            secure=self._secure,
            httponly=True,
            samesite="strict",
        )
        return Session(account.actor_id, _csrf(token))

    async def session(self, request: Request) -> Session:
        token = self._checked_token(request, write=request.method != "GET")
        binding = await _cached(self._cache.get(_session_key(token)))
        if isinstance(binding, bytes):
            binding = binding.decode("ascii", errors="replace")
        for account in self._accounts.values():
            if account.binding(self._origin) == binding:
                return Session(account.actor_id, _csrf(token))
        raise HTTPException(401, "unauthorized")

    async def logout(self, request: Request, response: Response) -> None:
        token = self._checked_token(request, write=True)
        await _cached(self._cache.delete(_session_key(token)))
        response.delete_cookie(
            self._cookie, secure=self._secure, httponly=True, samesite="strict"
        )
