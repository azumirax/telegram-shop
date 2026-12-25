"""آزمون کارگر واقعی با جایگزینی کامل مرز شبکه و ساعت."""

import secrets
import threading
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest

from starino import market, pricing, quotes
from starino.errors import Problem
from starino.storage import initialize, transaction

VALID = b'{"status":"OK","result":{"USDT/IRT":200000.25}}'


@pytest.fixture
def path(tmp_path: Path) -> Path:
    db_path = tmp_path / "market.sqlite"
    initialize(db_path, secrets.token_bytes(32), 0)
    return db_path


class Timer(threading.Event):
    def __init__(self, start: int, end: int) -> None:
        super().__init__()
        self.now, self.end = start, end

    def wait(self, timeout: float | None = None) -> bool:
        assert timeout is not None and 1 <= timeout <= 5
        self.now += int(timeout)
        if self.now >= self.end:
            self.set()
        return self.is_set()


def run(path: Path, start: int, end: int) -> None:
    stop = Timer(start, end)
    with patch.object(market, "_seconds", side_effect=lambda: stop.now):
        market.worker(path, stop)


def test_market_worker_restarts_and_keeps_rate_until_expiry(path: Path) -> None:
    with transaction(path) as db:
        pricing.configure(db, {"interval": 10, "max_age": 15}, "owner", 0)
        assert quotes.catalog(db, 0)["stars"] == {}
    response = httpx.Response(200, stream=httpx.ByteStream(VALID))
    with patch.object(
        httpx,
        "stream",
        side_effect=[nullcontext(response), httpx.ConnectTimeout("offline")],
    ) as fetch:
        run(path, 0, 2)
        run(path, 5, 10)
        assert fetch.call_count == 1
        assert fetch.call_args.args == (
            "GET",
            "https://swapwallet.app/api/v1/market/prices",
        )
        options = fetch.call_args.kwargs
        assert options["verify"] and not options["follow_redirects"]
        assert "Authorization" not in options["headers"]
        assert 0 < options["timeout"].read <= 5
        with transaction(path) as db:
            assert pricing.settings(db)["connection"] == "ok"
        run(path, 10, 16)
        assert fetch.call_count == 2
    with transaction(path) as db:
        state = pricing.settings(db)
        assert state["rate"] == "200000.25" and state["rate_at"] == 0
        assert state["connection"] == "error"
        assert quotes.catalog(db, 14)["stars"]["100"] == 309000
        assert quotes.catalog(db, 15) == {
            "minimum": 50,
            "maximum": 10000000,
            "stars": {},
            "premium": {},
        }
        with pytest.raises(Problem, match="قیمت معتبر"):
            quotes.create(db, b"demo", None, "stars", 100, "example", False, 15)


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(
            302, headers={"location": "https://example.invalid"}, content=VALID
        ),
        httpx.Response(
            200,
            headers={"content-length": str(1024 * 1024 + 1)},
            stream=httpx.ByteStream(VALID),
        ),
        httpx.Response(200, stream=httpx.ByteStream(VALID + b" " * (1024 * 1024))),
        httpx.Response(
            200, headers={"content-encoding": "gzip"}, stream=httpx.ByteStream(VALID)
        ),
        httpx.Response(
            200,
            stream=httpx.ByteStream(
                b'{"status":"OK","result":{"USDT/IRT":"3","USDT/IRT":"4"}}'
            ),
        ),
    ],
)
def test_worker_rejects_invalid_stream(path: Path, response: httpx.Response) -> None:
    with patch.object(httpx, "stream", return_value=nullcontext(response)) as fetch:
        run(path, 0, 10)
        assert fetch.call_count == 1
    with transaction(path) as db:
        state = pricing.settings(db)
        assert state["connection"] == "error" and state["rate"] is None


def test_manual_mode_stays_offline_and_stop_prevents_request(path: Path) -> None:
    with transaction(path) as db:
        pricing.set_manual_rate(db, "200000", "owner", 1)
    with patch.object(httpx, "stream") as fetch:
        run(path, 1, 20)
        with transaction(path) as db:
            pricing.configure(db, {"automatic": True}, "owner", 21)
        stopped = threading.Event()
        stopped.set()
        market.worker(path, stopped)
        fetch.assert_not_called()


def test_clock_recovery_and_catalog_single_read(path: Path) -> None:
    with transaction(path) as db:
        claim = pricing.claim_refresh(db, 200)
        assert claim is not None
        assert pricing.finish_refresh(db, claim, "200000", 200)
        assert quotes.catalog(db, 100)["stars"] == {}
        assert pricing.claim_refresh(db, 100) is not None
        with patch.object(pricing, "settings", wraps=pricing.settings) as read:
            assert len(quotes.catalog(db, 201)["stars"]) == 22
            read.assert_called_once_with(db)


def test_quote_cannot_commit_on_stale_rate_before_ttl(path: Path) -> None:
    with transaction(path) as db:
        db.execute(
            "INSERT INTO auth_customers(id,phone_tag,details,created) VALUES(?,?,?,0)",
            ("demo", b"sample", b"sample"),
        )
        pricing.configure(db, {"max_age": 20, "ttl": 200}, "owner", 0)
        pricing.set_manual_rate(db, "200000", "owner", 0)
        quote = quotes.create(db, b"tab", "demo", "stars", 100, "example", False, 5)
        with pytest.raises(Problem) as stale:
            quotes.confirm(db, b"tab", "demo", quote["id"], 20)
        assert stale.value.code == "rate_unavailable"
        pricing.set_manual_rate(db, "220000", "owner", 21)
        fresh = quotes.confirm(db, b"tab", "demo", quote["id"], 21)[
            "needs_confirmation"
        ]
        assert fresh["price"] == 339900 and fresh["id"] != quote["id"]
        assert db.execute("SELECT count(*) FROM shop_orders").fetchone()[0] == 0
