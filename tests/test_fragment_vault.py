"""آزمون نشست ساختگی سرویس بدون مرورگر، کیف یا درخواست شبکه."""

import asyncio
import os
import secrets
import stat
import sys
import threading
from pathlib import Path
from unittest.mock import patch

import pytest
from cryptography.exceptions import InvalidTag

from app.fragment_source import vault
from app.fragment_source.vault import COOKIE_KEYS, Vault, VaultError

_NOW = 2_000_000_000
_KEY = secrets.token_bytes(32)
_IDENTITY = "test-account-and-wallet"
_COOKIES = {k: "synthetic-only" for k in COOKIE_KEYS}
_LINUX = pytest.mark.skipif(sys.platform != "linux", reason="Linux permissions")


@_LINUX
def test_service_key_and_writer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = tmp_path / "state"
    credentials = tmp_path / "credentials"
    folder.mkdir(mode=0o700)
    credentials.mkdir(mode=0o700)
    key = credentials / "fragment-session.key"
    key.write_bytes(_KEY)
    key.chmod(0o400)
    monkeypatch.setenv("CREDENTIALS_DIRECTORY", str(credentials))

    async def opened(user: int = 100) -> Vault:
        return await Vault.from_service(
            folder, telegram_id=user, address="0:" + "ab" * 32
        )

    async def run() -> None:
        first = await opened()
        async with first.writer():
            await first.save(_COOKIES, _NOW)
            with pytest.raises(VaultError):
                async with (await opened()).writer():
                    raise AssertionError
        async with (await opened()).writer():
            assert await (await opened()).load() == (_COOKIES, _NOW)
            with pytest.raises(VaultError):
                await (await opened(200)).load()

    asyncio.run(run())
    key.chmod(0o644)
    with pytest.raises(VaultError):
        asyncio.run(opened())
    key.unlink()
    key.symlink_to(folder / "session.v1")
    with pytest.raises(VaultError):
        asyncio.run(opened())


@_LINUX
def test_durable_rate_limit_and_single_use(tmp_path: Path) -> None:
    tmp_path.chmod(0o700)

    async def run() -> None:
        store = Vault(tmp_path, _KEY, _IDENTITY)
        assert not await store.paused()
        await store.save(_COOKIES, _NOW + 600)
        assert not await store.paused()
        await store.pause(_NOW + 240)
        assert await store.load() == (_COOKIES, _NOW + 600)
        assert await store.paused()
        await store.consume("test-challenge")
        await store.revoke()
        reopened = Vault(tmp_path, _KEY, _IDENTITY)
        with pytest.raises(VaultError):
            await reopened.consume("test-challenge")
        assert await reopened.paused()
        with patch("app.fragment_source.vault.time.time", return_value=_NOW + 240):
            assert not await reopened.paused()
            await store.pause(0)
            assert await reopened.paused()

    with patch("app.fragment_source.vault.time.time", return_value=_NOW):
        asyncio.run(run())


def test_session_authenticated_encryption(tmp_path: Path) -> None:
    store = Vault(tmp_path, _KEY, _IDENTITY)
    with patch("app.fragment_source.vault.time.time", return_value=_NOW):
        blob = store._seal(_COOKIES, _NOW + 60)
        assert b"synthetic-only" not in blob and b"stel_token" not in blob
        assert store._seal(_COOKIES, _NOW + 60) != blob
        assert store._open(blob) == (_COOKIES, _NOW + 60)
        with pytest.raises(InvalidTag):
            Vault(tmp_path, _KEY, "different")._open(blob)
        with pytest.raises(InvalidTag):
            Vault(tmp_path, secrets.token_bytes(32), _IDENTITY)._open(blob)
        with pytest.raises(InvalidTag):
            store._open(blob[:-1] + bytes([blob[-1] ^ 1]))
    for now in (_NOW + 60, _NOW - 1):
        with patch("app.fragment_source.vault.time.time", return_value=now):
            assert store._open(blob) is None


def test_rejects_bad_key_account_or_credential(tmp_path: Path) -> None:
    for key, identity in ((_KEY[:16], _IDENTITY), (bytes(32), _IDENTITY), (_KEY, "")):
        with pytest.raises(VaultError):
            Vault(tmp_path, key, identity)
    store = Vault(tmp_path, _KEY, _IDENTITY)
    with patch("app.fragment_source.vault.time.time", return_value=_NOW):
        cases = [
            ({k: v for k, v in _COOKIES.items() if k != "stel_token"}, _NOW + 1),
            ({**_COOKIES, "oauth": "synthetic-only"}, _NOW + 1),
            ({**_COOKIES, "stel_token": "synthetic-only\r\n"}, _NOW + 1),
            ({**_COOKIES, "stel_ssid": ""}, _NOW + 1),
            ({**_COOKIES, "stel_dt": "a" * 4097}, _NOW + 1),
            (_COOKIES, _NOW),
            (_COOKIES, True),
        ]
        for cookies, expiry in cases:
            with pytest.raises(VaultError) as error:
                store._seal(cookies, expiry)
            assert "synthetic-only" not in str(error.value)


@_LINUX
def test_restart_refresh_expire_and_revoke(tmp_path: Path) -> None:
    with (
        asyncio.Runner() as runner,
        patch("app.fragment_source.vault.time.time", return_value=_NOW),
    ):
        tmp_path.chmod(0o700)
        store = Vault(tmp_path, _KEY, _IDENTITY)
        assert runner.run(store.load()) is None
        runner.run(store.save(_COOKIES, _NOW + 30))
        (path,) = tmp_path.iterdir()
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        assert b"synthetic-only" not in path.read_bytes()
        restarted = Vault(tmp_path, _KEY, _IDENTITY)
        assert runner.run(restarted.load()) == (_COOKIES, _NOW + 30)
        renewed = {**_COOKIES, "stel_ton_token": "new-credential"}
        runner.run(restarted.save(renewed, _NOW + 60))
        assert runner.run(store.load()) == (renewed, _NOW + 60)
        with patch("app.fragment_source.vault.time.time", return_value=_NOW + 60):
            assert runner.run(store.load()) is None
        assert runner.run(restarted.load()) is None
        runner.run(store.save(_COOKIES, _NOW + 60))
        runner.run(store.revoke())
        runner.run(store.revoke())
        assert runner.run(Vault(tmp_path, _KEY, _IDENTITY).load()) is None


@_LINUX
def test_permissions_tamper_and_failed_atomic_write(tmp_path: Path) -> None:
    with (
        asyncio.Runner() as runner,
        patch("app.fragment_source.vault.time.time", return_value=_NOW - 30),
    ):
        folder = tmp_path / "private"
        folder.mkdir(mode=0o700)
        store = Vault(folder, _KEY, _IDENTITY)
        runner.run(store.save(_COOKIES, _NOW))
        (path,) = folder.iterdir()
        with patch.object(os, "replace", side_effect=OSError("synthetic-only")):
            with pytest.raises(VaultError) as failure:
                runner.run(store.save({**_COOKIES, "stel_dt": "-180"}, _NOW + 1))
            assert "synthetic-only" not in str(failure.value)
        assert list(folder.iterdir()) == [path]
        assert runner.run(store.load()) == (_COOKIES, _NOW)
        folder.chmod(0o750)
        with pytest.raises(VaultError):
            runner.run(store.load())
        folder.chmod(0o700)
        path.chmod(0o644)
        with pytest.raises(VaultError):
            runner.run(store.load())
        path.chmod(0o600)
        path.write_bytes(path.read_bytes()[:-1])
        with pytest.raises(VaultError):
            runner.run(store.load())
        target = tmp_path / "other"
        path.rename(target)
        path.symlink_to(target)
        with pytest.raises(VaultError):
            runner.run(store.load())
        runner.run(store.revoke())
        assert target.is_file()
        path.hardlink_to(target)
        with pytest.raises(VaultError):
            runner.run(store.load())


@_LINUX
def test_cancelled_write_cannot_undo_revocation(tmp_path: Path) -> None:
    tmp_path.chmod(0o700)
    entered, finish = threading.Event(), threading.Event()
    replace = vault._replace

    def blocked(directory: int, data: bytes) -> None:
        entered.set()
        assert finish.wait(5)
        replace(directory, data)

    async def run() -> None:
        store = Vault(tmp_path, _KEY, _IDENTITY)
        with patch.object(vault, "_replace", blocked):
            save = asyncio.create_task(store.save(_COOKIES, _NOW))
            assert await asyncio.to_thread(entered.wait, 5)
            save.cancel()
            revoke = asyncio.create_task(store.revoke())
            await asyncio.sleep(0)
            assert not revoke.done()
            finish.set()
            with pytest.raises(asyncio.CancelledError):
                await save
            await revoke
        assert await store.load() is None

    with patch("app.fragment_source.vault.time.time", return_value=_NOW - 30):
        asyncio.run(run())
