import asyncio
import logging
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app import main
from app.config import Settings

SECRET = "fake-test-password-for-settings"


@pytest.fixture(autouse=True)
def configure(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SHOP_ENVIRONMENT", "test")
    monkeypatch.setenv("SHOP_DB_PASSWORD", SECRET)
    monkeypatch.setenv("SHOP_REDIS_PASSWORD", SECRET)
    monkeypatch.setenv("SHOP_TIMEOUT", "0.1")


def test_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    assert SECRET not in repr(Settings())
    monkeypatch.delenv("SHOP_REDIS_PASSWORD")
    with pytest.raises(ValidationError) as error:
        Settings()
    assert SECRET not in str(error.value)


@pytest.mark.parametrize(
    "variable,value",
    [("ENVIRONMENT", "production"), ("TIMEOUT", "0"), ("DB_PASSWORD", "short")],
)
def test_invalid(monkeypatch: pytest.MonkeyPatch, variable: str, value: str) -> None:
    monkeypatch.setenv("SHOP_" + variable, value)
    with pytest.raises(ValidationError):
        Settings()


@pytest.mark.parametrize(
    "database,redis,expected",
    [(True, True, 200), (False, True, 503), (True, False, 503)],
)
def test_ready(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    database: bool,
    redis: bool,
    expected: int,
) -> None:
    def probe(ok: bool) -> AsyncMock:
        return AsyncMock(
            return_value=True, side_effect=None if ok else ConnectionError(SECRET)
        )

    monkeypatch.setattr(main, "check_database", probe(database))
    with TestClient(main.app) as client:
        monkeypatch.setattr(main.app.state.cache, "ping", probe(redis))
        assert client.get("/live").status_code == 200
        result = client.get("/ready")
        assert result.status_code == expected
        assert SECRET not in result.text + caplog.text


def test_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    async def slow() -> bool:
        await asyncio.sleep(1)
        return True

    with TestClient(main.app) as client:
        monkeypatch.setattr(main, "check_database", AsyncMock(return_value=True))
        monkeypatch.setattr(main.app.state.cache, "ping", slow)
        assert client.get("/ready").status_code == 503


def test_safe_failure(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def fail() -> None:
        raise RuntimeError(SECRET)

    with TestClient(main.app) as client, caplog.at_level(logging.ERROR):
        monkeypatch.setattr(main.app.state.cache, "ping", fail)
        result = client.get("/ready")
        assert result.status_code == 500
        assert "request_failed" in caplog.text
        assert SECRET not in result.text + caplog.text
