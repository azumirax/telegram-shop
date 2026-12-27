import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import HTTPException, Request, Response
from redis.asyncio import Redis
from redis.exceptions import RedisError

from app.auth import Account, Auth
from app.passwords import hash_password

ORIGIN = "https://panel.example"


def request(
    cookie: str = "",
    csrf: str = "",
    *,
    method: str = "POST",
    origin: str = ORIGIN,
    content_type: str = "application/json",
) -> Request:
    headers = {
        "origin": origin,
        "content-type": content_type,
        "cookie": cookie,
        "x-csrf-token": csrf,
        "x-forwarded-host": "panel.example",
        "x-forwarded-proto": "https",
    }
    return Request(
        {
            "type": "http",
            "method": method,
            "headers": [(k.encode(), v.encode()) for k, v in headers.items() if v],
        }
    )


@pytest.fixture(scope="module")
def owner() -> Account:
    return Account(101, "demo", hash_password("نمونه"))


@pytest.fixture
def cache() -> MagicMock:
    data: dict[str, bytes] = {}

    def save(key: str, value: str, *, ex: int) -> None:
        assert ex == 1800
        data[key] = value.encode()

    def delete(*keys: str) -> None:
        for key in keys:
            data.pop(key, None)

    redis = MagicMock(spec=Redis)
    redis.eval = AsyncMock(return_value=0)
    redis.set = AsyncMock(side_effect=save)
    redis.delete = AsyncMock(side_effect=delete)
    redis.get = AsyncMock(side_effect=data.get)
    return redis


def test_secure_session_and_logout(cache: MagicMock, owner: Account) -> None:
    auth = Auth(cache, (owner,), ORIGIN)
    response = Response()
    session = asyncio.run(auth.login(request(), response, "demo", "نمونه"))
    header = response.headers["set-cookie"]
    assert header.startswith("__Host-")
    assert "Domain=" not in header
    for attr in ("HttpOnly", "Secure", "SameSite=strict", "Path=/", "Max-Age=1800"):
        assert attr in header
    cookie = header.split(";")[0]
    token = cookie.split("=")[1]
    assert session.actor_id == owner.actor_id
    assert token != session.csrf
    assert token not in repr(cache.set.call_args)
    assert owner.password_hash not in repr(cache.set.call_args)
    read = request(cookie, method="GET", origin="")
    assert asyncio.run(auth.session(read)) == session
    for invalid in (
        request(cookie),
        request(cookie, "wrong"),
        request(cookie, session.csrf, origin="https://other.example"),
    ):
        with pytest.raises(HTTPException) as denied:
            asyncio.run(auth.session(invalid))
        assert denied.value.status_code == 403
    write = request(cookie, session.csrf)
    assert asyncio.run(auth.session(write)) == session
    logout = Response()
    asyncio.run(auth.logout(write, logout))
    assert "Max-Age=0" in logout.headers["set-cookie"]
    with pytest.raises(HTTPException) as expired:
        asyncio.run(auth.session(read))
    assert expired.value.status_code == 401


@pytest.mark.parametrize("origin", ["http://127.0.0.1:8080", "http://localhost:5173"])
def test_local_login_rotates_session_and_credentials(
    cache: MagicMock, owner: Account, origin: str
) -> None:
    auth = Auth(cache, (owner,), origin)
    first, second = Response(), Response()
    asyncio.run(auth.login(request(origin=origin), first, "demo", "نمونه"))
    assert "Secure" not in first.headers["set-cookie"]
    old = first.headers["set-cookie"].split(";")[0]
    asyncio.run(auth.login(request(old, origin=origin), second, "demo", "نمونه"))
    new = second.headers["set-cookie"].split(";")[0]
    assert new != old
    with pytest.raises(HTTPException) as expired:
        asyncio.run(auth.session(request(old, method="GET", origin=origin)))
    assert expired.value.status_code == 401
    rotated = Account(owner.actor_id, owner.username, hash_password("تازه"))
    with pytest.raises(HTTPException) as changed:
        asyncio.run(
            Auth(cache, (rotated,), origin).session(
                request(new, method="GET", origin=origin)
            )
        )
    assert changed.value.status_code == 401


@pytest.mark.parametrize(
    "origin",
    [
        "",
        "https://*.example",
        "http://panel.example:8000",
        ORIGIN + "/",
        ORIGIN + "/admin",
        "https://:pass@panel.example",
        "http://localhost:70000",
    ],
)
def test_bad_configuration(cache: MagicMock, owner: Account, origin: str) -> None:
    with pytest.raises(HTTPException) as err:
        asyncio.run(Auth(cache, (owner,), origin).session(request(method="GET")))
    assert err.value.status_code == 503


def test_missing_or_ambiguous_accounts(cache: MagicMock, owner: Account) -> None:
    duplicate = Account(202, owner.username, owner.password_hash)
    for accounts in ((), (owner, owner), (owner, duplicate), (Account(0, "u", "x"),)):
        with pytest.raises(HTTPException) as err:
            asyncio.run(Auth(cache, accounts, ORIGIN).session(request(method="GET")))
        assert err.value.status_code == 503


def test_request_validation_before_login(cache: MagicMock, owner: Account) -> None:
    auth = Auth(cache, (owner,), ORIGIN)
    for invalid in (
        request(method="GET"),
        request(origin=""),
        request(origin="null"),
        request(origin=ORIGIN + ".other"),
        request(content_type="text/plain"),
    ):
        with pytest.raises(HTTPException) as err:
            asyncio.run(auth.login(invalid, Response(), "demo", "نمونه"))
        assert err.value.status_code == 403
    cache.eval.assert_not_awaited()


def test_invalid_credentials_are_indistinguishable(
    cache: MagicMock, owner: Account, monkeypatch: pytest.MonkeyPatch
) -> None:
    auth = Auth(cache, (owner,), ORIGIN)
    verify = AsyncMock(return_value=False)
    monkeypatch.setattr("app.auth.verify_password", verify)
    for username in ("unknown", owner.username):
        with pytest.raises(HTTPException) as err:
            asyncio.run(auth.login(request(), Response(), username, "wrong"))
        assert (err.value.status_code, err.value.detail) == (401, "unauthorized")
    assert verify.await_count == 2
    assert verify.await_args_list[0].args[1] != owner.password_hash
    assert verify.await_args_list[1].args[1] == owner.password_hash
    cache.set.assert_not_awaited()


def test_rate_limit_and_cache_failure_before_hashing(
    cache: MagicMock, owner: Account, monkeypatch: pytest.MonkeyPatch
) -> None:
    auth = Auth(cache, (owner,), ORIGIN)
    verify = AsyncMock()
    monkeypatch.setattr("app.auth.verify_password", verify)
    cache.eval.return_value = 42
    with pytest.raises(HTTPException) as limited:
        asyncio.run(auth.login(request(), Response(), "demo", "نمونه"))
    assert limited.value.status_code == 429
    assert limited.value.headers == {"Retry-After": "42"}
    cache.eval.side_effect = RedisError("private")
    with pytest.raises(HTTPException) as unavailable:
        asyncio.run(auth.login(request(), Response(), "demo", "نمونه"))
    assert unavailable.value.status_code == 503
    assert "private" not in str(unavailable.value)
    verify.assert_not_awaited()


def test_owner_session_rejected_after_factor_change(
    cache: MagicMock, owner: Account
) -> None:
    from pydantic import SecretStr

    from app.config import Settings

    settings = Settings(
        environment="test",
        db_password=SecretStr("x" * 32),
        redis_password=SecretStr("y" * 32),
        panel_origin=ORIGIN,
        owner_id=owner.actor_id,
        owner_username=owner.username,
        owner_hash=SecretStr(owner.password_hash),
        owner_passkeys=SecretStr(""),
        owner_totp=SecretStr(""),
        manager_id=202,
        manager_username="manager",
        manager_hash=SecretStr(owner.password_hash),
    )
    response = Response()
    original = Auth(cache, settings.accounts(), ORIGIN)
    session = asyncio.run(original.login(request(), response, owner.username, "نمونه"))
    read = request(response.headers["set-cookie"].split(";")[0], method="GET")
    assert (
        asyncio.run(Auth(cache, settings.accounts(), ORIGIN).session(read)) == session
    )
    for field, value in (
        ("owner_passkeys", "invalid-record"),
        ("owner_totp", "A" * 32),
    ):
        changed = settings.model_copy(update={field: SecretStr(value)})
        assert changed.accounts()[1].binding(ORIGIN) == settings.accounts()[1].binding(
            ORIGIN
        )
        with pytest.raises(HTTPException) as denied:
            asyncio.run(Auth(cache, changed.accounts(), ORIGIN).session(read))
        assert denied.value.status_code == 401
        assert value not in repr(cache.set.call_args)
