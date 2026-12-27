"""چرخه ثبت و لغو روی Redis یک‌بارمصرف، با دستگاه موقت و بدون اعتبارنامه بیرونی."""

import asyncio
import os
import secrets
import subprocess
import time
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from pydantic import SecretStr
from redis import Redis as SyncRedis
from redis.asyncio import Redis
from redis.exceptions import ConnectionError as RedisConnectionError
from test_owner_proof import ACTOR, DEMO_PASSWORD, ORIGIN, Device

from app import owner_console
from app.access import Role
from app.auth import _csrf, _session_key
from app.config import Settings
from app.owner_device import DeviceStore, Exchange, router
from app.passwords import hash_password

URL = "/api/owner/device"


@pytest.fixture(scope="module")
def port() -> Iterator[int]:
    if os.environ.get("SHOP_DEVICE_TEST_PORT"):
        yield int(os.environ["SHOP_DEVICE_TEST_PORT"])
        return
    if os.environ.get("CI") != "true":
        pytest.skip("Requires an isolated Redis fixture")
    image = next(
        l.split("image: ")[1]
        for l in Path("compose.yaml").read_text().splitlines()
        if "image: redis:" in l
    )
    ident = subprocess.check_output(
        [
            "docker",
            "run",
            "-d",
            "--rm",
            "-p",
            "127.0.0.1::6379",
            image,
            "redis-server",
            "--appendonly",
            "no",
            "--save",
            "",
        ],
        text=True,
    ).strip()
    try:
        target = subprocess.check_output(["docker", "port", ident, "6379"], text=True)
        number = int(target.rsplit(":", 1)[-1])
        for _ in range(30):
            try:
                if SyncRedis(host="127.0.0.1", port=number).ping():
                    break
            except RedisConnectionError:
                time.sleep(0.1)
        yield number
    finally:
        subprocess.run(["docker", "stop", ident], check=True)


@pytest.fixture
def store(tmp_path: Path) -> DeviceStore:
    tmp_path.chmod(0o700)
    s = Settings(
        environment="staging",
        owner_id=ACTOR,
        trial_owner_id=ACTOR,
        owner_username="demo",
        owner_hash=SecretStr(hash_password(DEMO_PASSWORD)),
        panel_origin=ORIGIN,
        device_store=True,
        data_key=SecretStr(secrets.token_hex(32)),
        db_password=SecretStr(secrets.token_hex(32)),
        redis_password=SecretStr(secrets.token_hex(32)),
    )
    result = DeviceStore(s, tmp_path)
    owner_console.run(result, "init")
    return result


def test_private_record_guard(store: DeviceStore) -> None:
    assert store.path.stat().st_mode & 0o077 == 0
    with pytest.raises(ValueError):
        owner_console.run(store, "init")
    for values in (
        {"environment": "production"},
        {"trial_owner_id": 0},
        {"owner_totp": SecretStr("invalid")},
        {"panel_origin": "http://localhost:8080"},
    ):
        with pytest.raises(ValueError):
            DeviceStore(store.base.model_copy(update=values))
    store.path.write_bytes(secrets.token_bytes(32))
    with pytest.raises(HTTPException) as rejected:
        store.current()
    assert rejected.value.status_code == 503


@pytest.fixture
def client(store: DeviceStore, port: int) -> Iterator[TestClient]:
    app = FastAPI()
    app.state.devices = store
    app.state.cache = Redis(host="127.0.0.1", port=port)
    shop = app.state.shop = MagicMock()
    shop.trial_owner_id = ACTOR
    shop.lock_policy = AsyncMock(return_value=MagicMock())
    shop.lock_policy.return_value.role_for.return_value = Role.OWNER
    app.include_router(router)
    with TestClient(app, base_url=ORIGIN, headers={"Origin": ORIGIN}) as c:
        yield c
        assert c.portal
        c.portal.call(app.state.cache.aclose)


def login(client: TestClient, store: DeviceStore, port: int) -> str:
    token = secrets.token_hex(32)
    key = _session_key(token)
    SyncRedis(host="127.0.0.1", port=port).set(
        key, store.current().accounts()[0].binding(ORIGIN), ex=300
    )
    client.cookies.set("__Host-shop", token)
    client.headers["X-CSRF-Token"] = _csrf(token)
    return key


def enroll(client: TestClient, device: Device) -> str:
    r = client.post(URL, json={"action": "start", "password": DEMO_PASSWORD})
    assert r.status_code == 200
    options = r.json()["publicKey"]
    device.handle = options["user"]["id"]
    device.enrollment.options["challenge"] = options["challenge"]
    result = client.post(
        URL, json={"action": "register", "credential": device.registration()}
    )
    assert result.status_code == 200
    proof = {
        "action": "prove",
        "assertion": device.assertion(result.json()["publicKey"]["challenge"]),
    }
    response = client.post(URL, json=proof)
    assert response.status_code == 200
    assert client.post(URL, json=proof).status_code == 409
    code: str = response.json()["code"]
    assert len(code) == 12 and code.isdecimal()
    return code


def test_console_activation_test_and_revoke(
    client: TestClient,
    store: DeviceStore,
    port: int,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    assert client.post(URL, json={"action": "status"}).status_code == 401
    login(client, store, port)
    assert (
        client.post(URL, json={"action": "start", "password": "wrong"}).status_code
        == 403
    )
    assert (
        client.post(
            URL,
            json={"action": "status"},
            headers={"Origin": "https://invalid.example"},
        ).status_code
        == 403
    )
    assert (
        client.post(
            URL,
            json={"action": "start", "password": DEMO_PASSWORD},
            headers={"X-CSRF-Token": "wrong"},
        ).status_code
        == 403
    )
    assert client.post(URL, json={"action": "activate"}).status_code == 422
    d = Device()
    code = enroll(client, d)
    assert not store.current().owner_passkeys.get_secret_value()
    assert client.post(URL, json={"action": "test"}).status_code == 409
    assert (
        client.post(
            URL, json={"action": "start", "password": DEMO_PASSWORD}
        ).status_code
        == 409
    )
    pending = client.post(URL, json={"action": "status"}).json()
    assert pending["state"] == "pending" and "code" not in pending

    def fixture_cache(**kwargs: object) -> Redis:
        return Redis(host="127.0.0.1", port=port)

    monkeypatch.setattr(owner_console, "Redis", fixture_cache)
    monkeypatch.setattr(
        owner_console, "_hidden", lambda _: str((int(code) + 1) % 10**12).zfill(12)
    )
    with pytest.raises(HTTPException):
        owner_console.run(store, "activate")
    monkeypatch.setattr(owner_console, "_hidden", lambda _: code)
    owner_console.run(store, "activate")
    with pytest.raises(ValueError):
        owner_console.run(store, "activate")
    assert client.post(URL, json={"action": "status"}).status_code == 401
    login(client, store, port)
    assert client.post(URL, json={"action": "status"}).json() == {"state": "active"}
    assert (
        client.post(
            URL, json={"action": "start", "password": DEMO_PASSWORD}
        ).status_code
        == 409
    )
    verify = client.post(URL, json={"action": "test"}).json()["publicKey"]
    check = {"action": "check", "assertion": d.assertion(verify["challenge"])}
    assert client.post(URL, json=check).json() == {"state": "verified"}
    assert client.post(URL, json=check).status_code == 409
    assert code not in caplog.text and DEMO_PASSWORD not in caplog.text
    assert d.id not in store.path.read_bytes()
    monkeypatch.setattr(owner_console, "_hidden", lambda _: "REVOKE")
    owner_console.run(store, "revoke")
    assert client.post(URL, json={"action": "status"}).status_code == 401
    login(client, store, port)
    assert client.post(URL, json={"action": "status"}).json() == {"state": "empty"}
    assert client.post(URL, json=check).status_code == 409


@pytest.mark.parametrize("case", ["logout", "expire", "cancel", "race"])
def test_console_once(
    client: TestClient, store: DeviceStore, port: int, case: str
) -> None:
    session_key = login(client, store, port)
    code = enroll(client, Device())
    if case == "cancel":
        assert client.post(URL, json={"action": "cancel"}).json() == {"state": "empty"}

    async def run() -> None:
        async with Redis(host="127.0.0.1", port=port) as cache:
            tx = Exchange(store.current(), cache)
            if case == "logout":
                await cache.delete(session_key)
            elif case == "expire":
                await cache.pexpire(tx.pending, 1)
                await asyncio.sleep(0.02)
            results = await asyncio.gather(
                tx.approve(code), tx.approve(code), return_exceptions=True
            )
            assert sum(isinstance(result, str) for result in results) == int(
                case == "race"
            )
            assert all(isinstance(result, (str, HTTPException)) for result in results)

    asyncio.run(run())


def test_registration_invalid_and_password_limit(
    client: TestClient, store: DeviceStore, port: int
) -> None:
    login(client, store, port)
    assert (
        client.post(
            URL, json={"action": "start", "password": DEMO_PASSWORD}
        ).status_code
        == 200
    )
    assert (
        client.post(
            URL, json={"action": "register", "credential": Device().registration()}
        ).status_code
        == 403
    )
    for _ in range(4):
        assert (
            client.post(URL, json={"action": "start", "password": "bad"}).status_code
            == 403
        )
    assert (
        client.post(
            URL, json={"action": "start", "password": DEMO_PASSWORD}
        ).status_code
        == 429
    )
