"""W10–W12 با ساعت ساختگی، پایگاه موقت و پاسخ‌های محلی."""

import json
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, closing, contextmanager
from pathlib import Path

import httpx
import pytest

from starino import market, pricing
from starino.errors import Problem

type Connect = Callable[[], AbstractContextManager[sqlite3.Connection]]


@pytest.fixture
def connect(tmp_path: Path) -> Connect:
    path = tmp_path / "prices.sqlite"
    with closing(sqlite3.connect(path)) as db:
        db.executescript(pricing.SCHEMA)

    @contextmanager
    def transaction() -> Iterator[sqlite3.Connection]:
        with closing(sqlite3.connect(path, timeout=0)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN IMMEDIATE")
            pricing.seed(db, 0)
            yield db

    return transaction


def test_choices_and_reference_prices(connect: Connect) -> None:
    assert len(pricing.PACKAGES) == len(set(pricing.PACKAGES)) == 22
    assert pricing.parse_amount("stars", " ۰۵۰ ") == 50
    assert pricing.parse_amount("stars", "١٢٣٤٥٦٧") == 1234567
    assert pricing.parse_amount("premium", "۱۲") == 12
    with connect() as db:
        assert pricing.settings(db)["packages"] == list(pricing.PACKAGES)
        with pytest.raises(Problem, match="قیمت معتبر"):
            pricing.price(db, "stars", 100, 0)
        pricing.set_manual_rate(db, "200000", "editor", 0)
        for amount in (*pricing.PACKAGES, 51, 1234567):
            quote = pricing.price(db, "stars", amount, 10)
            assert quote["price"] == 3090 * amount
            assert quote["profit"] == "3"
        assert pricing.price(db, "stars", 75, 10)["base"] == "1.125"
        for months, expected in {3: 2469940, 6: 3293940, 12: 5971940}.items():
            assert pricing.price(db, "premium", months, 0)["price"] == expected


@pytest.mark.parametrize(
    ("product", "raw"),
    [
        ("stars", 49),
        ("stars", 10_000_001),
        ("stars", "50.0"),
        ("stars", "۵۰٫۱"),
        ("stars", "5e2"),
        ("stars", "-100"),
        ("stars", "+100"),
        ("stars", True),
        ("stars", ""),
        ("stars", "9" * 5000),
        ("premium", "1"),
        ("premium", 9),
        ("premium", "۳.۰"),
        ("gift", 100),
        ("boost", 3),
        ("reaction", 12),
        ("", 50),
    ],
)
def test_invalid_selection(product: str, raw: str | int) -> None:
    with pytest.raises(Problem) as error:
        pricing.parse_amount(product, raw)
    assert error.value.status == 422


def test_profit_fee_overrides_restart_and_history(connect: Connect) -> None:
    with connect() as db:
        pricing.set_manual_rate(db, "200000", "owner", 1)
        initial = pricing.price(db, "stars", 100, 1)
        pricing.set_product(db, "stars", {"profit": "0", "fee": 500}, "owner", 2)
        pricing.set_product(
            db, "stars", {"profit": "2.5", "base": "1.25"}, "editor", 3, 75
        )
        pricing.set_product(db, "premium", {"fee": 1000}, "owner", 4)
        pricing.set_product(
            db, "premium", {"base": "12", "profit": 0, "fee": 0}, "owner", 5, 3
        )
    with connect() as db:
        assert initial["price"] == 309000
        new = pricing.price(db, "stars", 100, 5)
        assert new["price"] == 300500 and new["profit"] == "0"
        assert new["version"] > initial["version"]
        assert json.loads(json.dumps(new)) == new
        assert pricing.price(db, "stars", 75, 5)["price"] == 256763
        assert pricing.price(db, "premium", 3, 5)["price"] == 2400000
        assert pricing.price(db, "premium", 6, 5)["price"] == 3294970
        pricing.set_product(
            db, "stars", {"profit": None, "base": None}, "editor", 6, 75
        )
        assert pricing.price(db, "stars", 75, 6)["price"] == 225500
        events = pricing.history(db)
        assert len(events) == 7 and events[-1]["action"] == "seed"
        assert events[0]["actor"] == "editor" and events[0]["at"] == 6
        assert events[0]["details"]["amount"] == 75


def test_final_rounding_only(connect: Connect) -> None:
    with connect() as db:
        pricing.set_manual_rate(db, "200001", "editor", 1)
        pricing.set_product(db, "stars", {"profit": "0"}, "owner", 1)
        assert pricing.price(db, "stars", 100, 1)["price"] == 300002
        pricing.set_product(db, "stars", {"rounding": "down"}, "owner", 1)
        assert pricing.price(db, "stars", 100, 1)["price"] == 300001
        pricing.set_product(db, "stars", {"rounding": "up"}, "owner", 2)
        assert pricing.price(db, "stars", 75, 2)["price"] == 225002
        pricing.set_manual_rate(db, "200000.00000001", "editor", 3)
        assert pricing.price(db, "stars", 51, 3)["price"] == 153001


def test_custom_limits_and_availability(connect: Connect) -> None:
    with connect() as db:
        pricing.set_manual_rate(db, "200000", "owner", 1)
        pricing.configure(
            db, {"minimum": 75, "maximum": 101, "packages": [75, 80, 100]}, "owner", 1
        )
        pricing.set_product(db, "stars", {"enabled": False}, "owner", 1, 80)
        for amount in (74, 80, 102):
            with pytest.raises(Problem):
                pricing.price(db, "stars", amount, 1)
        assert pricing.price(db, "stars", 101, 1)["price"] == 312090
        pricing.set_product(db, "premium", {"enabled": True}, "owner", 2, 3)
        pricing.set_product(db, "premium", {"enabled": False}, "owner", 3)
        with pytest.raises(Problem, match="قابل خرید"):
            pricing.price(db, "premium", 3, 3)


def test_invalid_updates_preserve_settings(connect: Connect) -> None:
    with connect() as db:
        before = pricing.settings(db)
        invalid_options: list[dict[str, object]] = [
            {"automatic": 0},
            {"maximum": 49},
            {"packages": [50, 50]},
            {"packages": [100, 75]},
            {"interval": 0},
            {"ttl": -1},
            {"max_age": True},
            {"rate": "1"},
            {"minimum": 80, "maximum": 70},
        ]
        for changes in invalid_options:
            with pytest.raises(Problem):
                pricing.configure(db, changes, "owner", 1)
        invalid_rules: list[dict[str, object]] = [
            {"profit": -1},
            {"profit": None},
            {"fee": 1.5},
            {"enabled": 1},
            {"rounding": "bad"},
            {"base": "0"},
            {"cost": 12},
        ]
        for change in invalid_rules:
            with pytest.raises(Problem):
                pricing.set_product(db, "stars", change, "owner", 1)
        for invalid in ("", "1e7", "NaN", "-1", "0", "Infinity", "10000000000"):
            with pytest.raises(Problem):
                pricing.set_manual_rate(db, invalid, "owner", 1)
        assert pricing.settings(db) == before
        assert len(pricing.history(db)) == 1


def _response(rate: object) -> httpx.Response:
    return httpx.Response(
        200, json={"status": "OK", "result": {"USDT/IRT": rate, "USDT/IRR": "7"}}
    )


def test_cycle_and_expiry_are_independent(connect: Connect) -> None:
    now = 0
    calls = []

    def fetch(url: str) -> httpx.Response:
        assert url == "https://swapwallet.app/api/v1/market/prices"
        calls.append(now)
        # معاملهٔ دیگری می‌تواند در زمان انتظار شبکه آغاز شود.
        with connect() as db:
            assert pricing.claim_refresh(db, now) is None
        return _response("200000" if now == 0 else "200001.25")

    assert market.poll(connect, fetch, lambda: now)
    now = 299
    assert not market.poll(connect, fetch, lambda: now)
    now = 300
    assert market.poll(connect, fetch, lambda: now)
    with connect() as db:
        assert pricing.price(db, "stars", 100, now)["price"] == 309002
        pricing.configure(db, {"interval": 60, "ttl": 15, "max_age": 45}, "owner", now)
        assert pricing.price(db, "stars", 100, 344)["ttl"] == 15
        with pytest.raises(Problem):
            pricing.price(db, "stars", 100, 345)
    now = 359
    assert not market.poll(connect, fetch, lambda: now)
    now = 360
    assert market.poll(connect, fetch, lambda: now)
    assert calls == [0, 300, 360]


def test_failure_preserves_last_valid_rate(connect: Connect) -> None:
    def disconnected(url: str) -> httpx.Response:
        raise httpx.ReadTimeout("timeout")

    assert market.poll(connect, lambda _: _response("200000"), lambda: 0)
    with connect() as db:
        pricing.configure(db, {"interval": 1, "max_age": 60}, "owner", 0)
    assert not market.poll(connect, disconnected, lambda: 1)
    bad_responses = [
        httpx.Response(500, json={"status": "OK", "result": {"USDT/IRT": "5"}}),
        httpx.Response(200, text="malformed"),
        httpx.Response(200, json={"status": "FAILED", "result": {"USDT/IRT": "5"}}),
        httpx.Response(200, json={"status": "OK", "result": {"USDT/IRR": "1000"}}),
        *(
            _response(value)
            for value in [0, "0.0", "NaN", "-1", "1e99", True, None, [], {}, 10**20]
        ),
    ]

    def rejected(now: int, response: httpx.Response) -> bool:
        return not market.poll(connect, lambda _: response, lambda: now)

    for now, response in enumerate(bad_responses, start=2):
        assert rejected(now, response)
    with connect() as db:
        assert pricing.settings(db)["connection"] == "error"
        quote = pricing.price(db, "stars", 100, 59)
        assert quote["rate_at"] == 0 and quote["price"] == 309000
        with pytest.raises(Problem):
            pricing.price(db, "stars", 100, 60)
    assert market.poll(connect, lambda _: _response("250000"), lambda: 61)
    with connect() as db:
        assert pricing.price(db, "stars", 100, 61)["price"] == 386250


def test_late_response_cannot_replace_manual_or_newer_rate(connect: Connect) -> None:
    def delayed(url: str) -> httpx.Response:
        with connect() as db:
            pricing.set_manual_rate(db, "200000", "editor", 1)
        return _response("700000")

    assert not market.poll(connect, delayed, lambda: 1)
    assert not market.poll(connect, lambda _: pytest.fail("manual"), lambda: 301)
    with connect() as db:
        assert pricing.settings(db)["source"] == "manual"
        pricing.configure(db, {"automatic": True}, "owner", 302)
        assert pricing.price(db, "stars", 100, 302)["rate"] == "200000"
        old = pricing.claim_refresh(db, 302)
        new = pricing.claim_refresh(db, 602)
        assert new is not None and old is not None
        assert pricing.finish_refresh(db, new, "210000", 602)
        assert not pricing.finish_refresh(db, old, "990000", 602)
        assert pricing.price(db, "stars", 100, 603)["price"] == 324450
        assert [row["action"] for row in pricing.history(db, 3)] == [
            "market",
            "configure",
            "manual",
        ]
