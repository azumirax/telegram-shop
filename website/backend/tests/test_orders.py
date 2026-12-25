import io
import json
import sqlite3
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from threading import Barrier
from typing import Any

import pytest
from PIL import Image, PngImagePlugin

from starino import orders
from starino.errors import Problem

PRICE = 154500
SELECTION: dict[str, Any] = {
    "product": "stars",
    "amount": 50,
    "recipient": "demo_user",
    "gift": True,
    "price": PRICE,
    "snapshot": {
        "version": 1,
        "product": "stars",
        "amount": 50,
        "price": PRICE,
        "profit": "3",
    },
}


def connect(path: Path) -> sqlite3.Connection:
    db = sqlite3.connect(path, isolation_level=None)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys=ON")
    return db


@pytest.fixture
def db(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    with closing(connect(tmp_path / "demo.sqlite")) as db:
        db.executescript(orders.SCHEMA)
        db.execute("BEGIN IMMEDIATE")
        yield db


def image(color: str = "teal", kind: str = "PNG", width: int = 64) -> bytes:
    stream = io.BytesIO()
    meta = PngImagePlugin.PngInfo()
    meta.add_text("comment", "private-sample")
    Image.new("RGB", (width, 32), color).save(stream, kind, pnginfo=meta)
    return stream.getvalue()


def place(db: sqlite3.Connection, quote: str = "first") -> str:
    return str(orders.place(db, "customer", quote, SELECTION, 1)["id"])


def pay(
    db: sqlite3.Connection, order_id: str, ref: str = "bank-1", **changes: Any
) -> dict[str, Any]:
    evidence: dict[str, Any] = {"amount": PRICE, "revision": 1, "reference": ref}
    return orders.review(db, "manager", order_id, "paid", 20, **(evidence | changes))


def test_quote_snapshot_and_recovery(db: sqlite3.Connection, tmp_path: Path) -> None:
    place(db)
    db.rollback()
    db.execute("BEGIN IMMEDIATE")
    assert orders.list_orders(db, "customer") == []
    order_id = place(db)
    db.commit()
    with closing(connect(tmp_path / "demo.sqlite")) as fresh:
        fresh.executescript(orders.SCHEMA)
        fresh.execute("BEGIN IMMEDIATE")
        saved = orders.place(fresh, "customer", "first", SELECTION | {"price": 42}, 20)
        assert saved == {
            "id": order_id,
            "product": "stars",
            "amount": 50,
            "recipient": "demo_user",
            "gift": True,
            "price": PRICE,
            "created": 1,
            "stage": "unpaid",
            "receipts": 0,
        }
        assert len(orders.history(fresh, order_id)) == 1
        stored = fresh.execute(
            "SELECT destination_version,snapshot FROM shop_orders"
        ).fetchone()
        assert stored["destination_version"] == "demo-masked-v1"
        assert json.loads(stored["snapshot"]) == SELECTION["snapshot"]
        assert orders.queue(fresh) == [saved | {"user_id": "customer"}]


def test_quote_must_match_private_calculation(db: sqlite3.Connection) -> None:
    for changes in (
        {"price": 99},
        {"amount": 51},
        {"product": "premium"},
        {"price": True},
    ):
        with pytest.raises(Problem):
            orders.place(db, "customer", "first", SELECTION | changes, 1)
    assert orders.queue(db) == []


def test_customer_isolation(db: sqlite3.Connection) -> None:
    order_id = place(db)
    orders.attach(db, "customer", order_id, image(), 4)
    assert not orders.list_orders(db, "other")
    with pytest.raises(Problem):
        orders.get(db, "other", order_id)
    with pytest.raises(Problem):
        orders.place(db, "other", "first", SELECTION, 2)
    with pytest.raises(Problem):
        orders.attach(db, "other", order_id, image("green"), 4)
    with pytest.raises(Problem) as denied:
        orders.receipt(db, "other", order_id)
    assert denied.value.status == 404
    assert len(orders.history(db, order_id)) == 2


def test_invalid_files_never_stored(db: sqlite3.Connection) -> None:
    order_id = place(db)
    normal = image()
    for data in (
        b"",
        b"<svg/>",
        b"MZ",
        normal[:10],
        normal + b"active",
        image(kind="GIF"),
        image(width=8193),
        image(kind="JPEG")[:-3],
        b"x" * (orders.MAX_BYTES + 1),
    ):
        with pytest.raises(Problem) as bad:
            orders.attach(db, "customer", order_id, data, 2)
        assert bad.value.status in {413, 422}
    assert orders.get(db, "customer", order_id)["stage"] == "unpaid"
    assert db.execute("SELECT count(*) FROM shop_images").fetchone()[0] == 0


def test_correct_receipt_and_delivery(db: sqlite3.Connection) -> None:
    order_id = place(db)
    assert orders.begin_upload(db, "customer", order_id, 2)["stage"] == "upload"
    first = orders.attach(db, "customer", order_id, image(), 3)
    assert first["stage"] == "review"
    assert first == orders.attach(db, "customer", order_id, image(), 4)
    with pytest.raises(Problem):
        orders.attach(db, "customer", order_id, image("lime"), 5)
    with pytest.raises(Problem):
        orders.review(db, "manager", order_id, "fix", 6, revision=1)
    fixed = orders.review(
        db, "manager", order_id, "fix", 6, revision=1, reason="ناخوانا"
    )
    assert fixed["reason"] == "ناخوانا"
    with pytest.raises(Problem):
        orders.cancel(db, "customer", order_id, 7)
    with pytest.raises(Problem):
        orders.attach(db, "customer", order_id, image(), 8)
    second = orders.attach(db, "customer", order_id, image("blue", "JPEG"), 9)
    assert second["receipts"] == 2 and "reason" not in second
    older = orders.receipt(db, "customer", order_id, 1, now=10, actor="manager")
    assert b"private-sample" not in older and older.startswith(b"\xff\xd8")
    assert orders.receipt(db, "customer", order_id, now=11) != older
    with pytest.raises(Problem):
        pay(db, order_id)
    assert pay(db, order_id, revision=2)["stage"] == "paid"
    with pytest.raises(Problem):
        orders.review(db, "manager", order_id, "complete", 21, reference="delivered")
    orders.review(db, "manager", order_id, "fulfilling", 22)
    with pytest.raises(Problem):
        orders.review(db, "manager", order_id, "complete", 23)
    delivered = orders.review(
        db, "manager", order_id, "complete", 24, reference="demo-proof"
    )
    assert delivered["stage"] == "complete" and "reference" not in delivered
    with pytest.raises(Problem):
        orders.review(db, "manager", order_id, "complete", 25, reference="another")
    history = orders.history(db, order_id)
    assert [entry["actor"] for entry in history if entry["action"] == "view"] == [
        "manager",
        "customer",
    ]
    assert history[-1]["created"] == 24 and history[-1]["reference"] == "DEMO-PROOF"


def test_duplicate_image_and_reference(db: sqlite3.Connection) -> None:
    one, two = place(db), place(db, "again")
    orders.attach(db, "customer", one, image(), 2)
    pay(db, one, "demo-۱۲")
    with pytest.raises(Problem):
        orders.attach(db, "customer", two, image(), 3)
    orders.attach(db, "customer", two, image("olive"), 4)
    with pytest.raises(Problem) as failure:
        pay(db, two, "DEMO-١٢")
    assert failure.value.persist
    assert orders.get(db, "customer", two)["stage"] == "mismatch"
    with pytest.raises(Problem):
        pay(db, two, "different-ref")
    assert pay(db, two, "different-ref", expected_stage="mismatch")["stage"] == "paid"


def test_wrong_amount_and_refund(db: sqlite3.Connection) -> None:
    order_id = place(db)
    orders.attach(db, "customer", order_id, image(), 2)
    for invalid in (
        {"ref": ""},
        {"amount": True},
        {"amount": 1.5},
        {"amount": None},
        {"revision": None},
    ):
        with pytest.raises(Problem):
            pay(db, order_id, **invalid)
    with pytest.raises(Problem) as conflict:
        pay(db, order_id, amount=PRICE - 1)
    assert conflict.value.persist
    result = orders.get(db, "customer", order_id)
    assert result["price"] == PRICE and result["stage"] == "mismatch"
    assert orders.history(db, order_id)[-1]["amount"] == PRICE - 1
    pay(db, order_id, expected_stage="mismatch")
    with pytest.raises(Problem):
        orders.review(
            db, "manager", order_id, "refunded", 21, reason="لغو", reference="bank-1"
        )
    refund = orders.review(
        db, "manager", order_id, "refunded", 22, reason="لغو", reference="return-1"
    )
    assert refund["stage"] == "refunded"
    assert orders.history(db, order_id)[-1]["amount"] == PRICE


def test_late_evidence_and_retention(db: sqlite3.Connection) -> None:
    order_id = place(db)
    cancelled = orders.cancel(db, "customer", order_id, 2)
    assert orders.cancel(db, "customer", order_id, 3) == cancelled
    late = orders.attach(db, "customer", order_id, image(), 10)
    assert late["stage"] == "mismatch"
    assert orders.purge_expired(db, orders.RETENTION + 11) == 0
    closed = orders.RETENTION + 12
    orders.review(
        db,
        "manager",
        order_id,
        "rejected",
        closed,
        revision=1,
        expected_stage="mismatch",
        reason="نامعتبر",
    )
    expiry = closed + orders.RETENTION
    assert orders.receipt(db, "customer", order_id, now=expiry - 1)
    with pytest.raises(Problem) as expired:
        orders.receipt(db, "customer", order_id, now=expiry)
    assert expired.value.status == 410
    assert orders.purge_expired(db, expiry) == 1
    assert orders.purge_expired(db, expiry) == 0
    assert orders.get(db, "customer", order_id)["reason"] == "نامعتبر"


def test_concurrent_submission_and_review(tmp_path: Path) -> None:
    path = tmp_path / "two.sqlite"
    with closing(connect(path)) as db:
        db.executescript(orders.SCHEMA)
    start = Barrier(2)

    def submit(actor: str) -> str:
        with closing(connect(path)) as db, db:
            start.wait(timeout=3)
            db.execute("BEGIN IMMEDIATE")
            order_id = place(db)
            orders.attach(db, "customer", order_id, image(), 2)
            return order_id

    with ThreadPoolExecutor(2) as pool:
        first, second = pool.map(submit, ("a", "b"))
        assert first == second

    def decide(actor: str) -> str:
        with closing(connect(path)) as db, db:
            start.wait(timeout=3)
            db.execute("BEGIN IMMEDIATE")
            try:
                result = orders.review(
                    db,
                    actor,
                    first,
                    "paid",
                    3,
                    revision=1,
                    amount=PRICE,
                    reference=actor,
                )
            except Problem as conflict:
                return conflict.code
            return str(result["stage"])

    with ThreadPoolExecutor(2) as pool:
        assert sorted(pool.map(decide, ("manager", "owner"))) == [
            "order_changed",
            "paid",
        ]
    with closing(connect(path)) as db:
        assert [event["stage"] for event in orders.history(db, first)] == [
            "unpaid",
            "review",
            "paid",
        ]
