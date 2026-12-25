"""سفارش‌های آزمایشی. فراخواننده مجوز مدیر و تراکنش BEGIN IMMEDIATE را مدیریت می‌کند."""

import hashlib
import io
import json
import re
import secrets
import sqlite3
import time
from typing import Any

from PIL import Image, ImageOps

from .errors import Problem

MAX_BYTES = 5 * 1024 * 1024
RETENTION = 90 * 86400
_DESTINATION = "demo-masked-v1"
_DECISIONS = {"paid", "fix", "rejected", "mismatch"}
_PROOF_REQUIRED = {"paid", "complete", "refunded"}
_ALLOWED = {
    "review": _DECISIONS,
    "mismatch": {"paid", "fix", "rejected"},
    "paid": {"fulfilling", "refunded"},
    "fulfilling": {"complete"},
}
_CLOSED = {"complete", "rejected", "cancelled", "refunded"}
_DIGITS = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")

SCHEMA = """
CREATE TABLE IF NOT EXISTS shop_orders (
    id TEXT PRIMARY KEY NOT NULL,
    quote_id TEXT NOT NULL UNIQUE,
    user_id TEXT NOT NULL,
    product TEXT NOT NULL CHECK(product IN ('stars','premium')),
    amount INTEGER NOT NULL CHECK(amount > 0),
    recipient TEXT NOT NULL,
    gift INTEGER NOT NULL CHECK(gift IN (0,1)),
    price INTEGER NOT NULL CHECK(price > 0),
    snapshot TEXT NOT NULL,
    destination_version TEXT NOT NULL,
    created INTEGER NOT NULL,
    closed INTEGER,
    stage TEXT NOT NULL DEFAULT 'unpaid',
    receipts INTEGER NOT NULL DEFAULT 0,
    reason TEXT NOT NULL DEFAULT ''
) STRICT;
CREATE INDEX IF NOT EXISTS shop_by_user ON shop_orders(user_id, created);
CREATE TABLE IF NOT EXISTS shop_images (
    order_id TEXT NOT NULL REFERENCES shop_orders(id),
    revision INTEGER NOT NULL,
    digest BLOB NOT NULL UNIQUE,
    image BLOB,
    created INTEGER NOT NULL,
    PRIMARY KEY (order_id, revision)
) STRICT;
CREATE TABLE IF NOT EXISTS shop_events (
    id INTEGER PRIMARY KEY,
    order_id TEXT NOT NULL REFERENCES shop_orders(id),
    actor TEXT NOT NULL,
    created INTEGER NOT NULL,
    stage TEXT NOT NULL,
    revision INTEGER NOT NULL,
    action TEXT NOT NULL DEFAULT 'transition',
    amount INTEGER,
    reference TEXT,
    reason TEXT NOT NULL DEFAULT ''
) STRICT;
CREATE INDEX IF NOT EXISTS shop_by_order ON shop_events(order_id,id);
CREATE UNIQUE INDEX IF NOT EXISTS shop_used_reference ON shop_events(reference)
    WHERE stage IN ('paid','complete','refunded') AND reference IS NOT NULL;
"""


def _order(db: sqlite3.Connection, order_id: str) -> sqlite3.Row:
    row: sqlite3.Row | None = db.execute(
        "SELECT * FROM shop_orders WHERE id=?", (order_id,)
    ).fetchone()
    if row is None:
        raise Problem(404, "unknown_order", "سفارش پیدا نشد.")
    return row


def _owned(db: sqlite3.Connection, order_id: str, user_id: str) -> sqlite3.Row:
    row = _order(db, order_id)
    if row["user_id"] != user_id:
        raise Problem(404, "unknown_order", "سفارش پیدا نشد.")
    return row


def _public(row: sqlite3.Row) -> dict[str, Any]:
    result = {
        key: row[key]
        for key in (
            "id",
            "stage",
            "created",
            "receipts",
            "product",
            "amount",
            "recipient",
            "price",
        )
    }
    result["gift"] = bool(row["gift"])
    if row["stage"] in {"fix", "rejected", "mismatch"}:
        result["reason"] = row["reason"]
    return result


def get(db: sqlite3.Connection, user_id: str, order_id: str) -> dict[str, Any]:
    return _public(_owned(db, order_id, user_id))


def list_orders(db: sqlite3.Connection, user_id: str) -> list[dict[str, Any]]:
    rows = db.execute(
        "SELECT * FROM shop_orders WHERE user_id=? ORDER BY created DESC, rowid DESC",
        (user_id,),
    )
    return [_public(row) for row in rows]


def queue(db: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = db.execute("SELECT * FROM shop_orders ORDER BY created DESC, rowid DESC")
    return [dict(_public(row), user_id=row["user_id"]) for row in rows]


def history(db: sqlite3.Connection, order_id: str) -> list[dict[str, Any]]:
    _order(db, order_id)
    rows = db.execute(
        "SELECT * FROM shop_events WHERE order_id=? ORDER BY id", (order_id,)
    )
    return [dict(row) for row in rows]


def place(
    db: sqlite3.Connection,
    user_id: str,
    quote_id: str,
    selection: dict[str, Any],
    now: int,
) -> dict[str, Any]:
    """selection فقط از محاسبه و تأیید سمت سرور خوانده می‌شود."""
    existing = db.execute(
        "SELECT id FROM shop_orders WHERE quote_id=?", (quote_id,)
    ).fetchone()
    if existing is not None:
        return get(db, user_id, existing["id"])
    if any(
        type(selection[key]) is not int or not 0 < selection[key] < 2**63
        for key in ("amount", "price")
    ):
        raise Problem(422, "invalid_selection", "تعداد یا مبلغ سفارش معتبر نیست.")
    snapshot = selection["snapshot"]
    if any(
        snapshot.get(key) != selection[key] for key in ("amount", "price", "product")
    ):
        raise Problem(409, "quote_changed", "اطلاعات سفارش با پیش‌فاکتور یکسان نیست.")
    order_id = "S-" + secrets.token_hex(10).upper()
    db.execute(
        """INSERT INTO shop_orders
           (id,quote_id,user_id,product,amount,recipient,gift,price,snapshot,destination_version,created)
           VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
        (
            order_id,
            quote_id,
            user_id,
            selection["product"],
            selection["amount"],
            selection["recipient"],
            selection["gift"],
            selection["price"],
            json.dumps(snapshot, allow_nan=False, sort_keys=True),
            _DESTINATION,
            now,
        ),
    )
    db.execute(
        """INSERT INTO shop_events(order_id,actor,created,stage,revision,amount)
           VALUES(?,?,?,'unpaid',0,?)""",
        (order_id, user_id, now, selection["price"]),
    )
    return get(db, user_id, order_id)


def _conflict() -> Problem:
    return Problem(
        409, "order_changed", "وضعیت سفارش تغییر کرده است. دوباره آن را بررسی کنید."
    )


def _transition(
    db: sqlite3.Connection,
    row: sqlite3.Row,
    actor: str,
    stage: str,
    now: int,
    *,
    reason: str = "",
    reference: str | None = None,
    amount: int | None = None,
    uploaded: bool = False,
) -> dict[str, Any]:
    revision = row["receipts"] + int(uploaded)
    changed = db.execute(
        """UPDATE shop_orders SET stage=?, reason=?, receipts=?, closed=?
           WHERE id=? AND stage=? AND receipts=?""",
        (
            stage,
            reason,
            revision,
            now if stage in _CLOSED else None,
            row["id"],
            row["stage"],
            row["receipts"],
        ),
    )
    if changed.rowcount != 1:
        raise _conflict()
    db.execute(
        """INSERT INTO shop_events(order_id,actor,created,stage,revision,amount,reference,reason)
           VALUES(?,?,?,?,?,?,?,?)""",
        (row["id"], actor, now, stage, revision, amount, reference, reason),
    )
    return get(db, row["user_id"], row["id"])


def begin_upload(
    db: sqlite3.Connection, user_id: str, order_id: str, now: int
) -> dict[str, Any]:
    row = _owned(db, order_id, user_id)
    if row["stage"] in {"upload", "fix"}:
        return _public(row)
    if row["stage"] != "unpaid":
        raise _conflict()
    return _transition(db, row, user_id, "upload", now)


def cancel(
    db: sqlite3.Connection, user_id: str, order_id: str, now: int
) -> dict[str, Any]:
    row = _owned(db, order_id, user_id)
    if row["stage"] == "cancelled":
        return _public(row)
    if row["stage"] not in {"unpaid", "upload"} or row["receipts"]:
        raise _conflict()
    return _transition(db, row, user_id, "cancelled", now)


def _clean_image(data: bytes) -> bytes:
    if len(data) > MAX_BYTES:
        raise Problem(413, "large_image", "حجم تصویر نباید از ۵ مگابایت بیشتر باشد.")
    try:
        with Image.open(io.BytesIO(data), formats=("PNG", "JPEG")) as img:
            if max(img.size) > 8192 or img.width * img.height > 12_000_000:
                raise ValueError
            end = b"IEND\xaeB\x60\x82" if img.format == "PNG" else b"\xff\xd9"
            if not data.endswith(end) or getattr(img, "is_animated", False):
                raise ValueError
            img.verify()
        # رمزگشایی کامل و بازنویسی پیکسل‌ها بدون نام، پیوست و فراداده ورودی
        with Image.open(io.BytesIO(data), formats=("PNG", "JPEG")) as img:
            ImageOps.exif_transpose(img, in_place=True)
            if img.has_transparency_data:
                pixels = img.convert("RGBA")
                clean = Image.new("RGB", pixels.size, "white")
                clean.paste(pixels, mask=pixels.getchannel("A"))
            else:
                clean = img.convert("RGB")
                clean.info.clear()
            output = io.BytesIO()
            clean.save(output, "JPEG", quality=90)
            if output.tell() > MAX_BYTES:
                raise ValueError
            return output.getvalue()
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError):
        raise Problem(
            422, "invalid_image", "یک تصویر سالم و ثابت JPG یا PNG انتخاب کنید."
        ) from None


def attach(
    db: sqlite3.Connection, user_id: str, order_id: str, data: bytes, now: int
) -> dict[str, Any]:
    row = _owned(db, order_id, user_id)
    if row["stage"] not in {"unpaid", "upload", "fix", "review", "cancelled"}:
        raise _conflict()
    image = _clean_image(data)
    digest = hashlib.sha256(image).digest()
    prior = db.execute(
        "SELECT order_id,revision FROM shop_images WHERE digest=?", (digest,)
    ).fetchone()
    if prior is not None:
        if (
            prior["order_id"] == order_id
            and prior["revision"] == row["receipts"]
            and row["stage"] == "review"
        ):
            return _public(row)
        raise Problem(409, "duplicate_image", "این تصویر قبلاً ثبت شده است.")
    if row["stage"] == "review":
        raise _conflict()
    db.execute(
        "INSERT INTO shop_images(order_id,revision,digest,image,created) VALUES(?,?,?,?,?)",
        (order_id, row["receipts"] + 1, digest, image, now),
    )
    if row["stage"] == "cancelled":
        return _transition(
            db,
            row,
            user_id,
            "mismatch",
            now,
            uploaded=True,
            reason="رسید پس از لغو سفارش ثبت شد و باید جداگانه بررسی شود.",
        )
    return _transition(db, row, user_id, "review", now, uploaded=True)


def receipt(
    db: sqlite3.Connection,
    user_id: str,
    order_id: str,
    revision: int | None = None,
    *,
    now: int | None = None,
    actor: str | None = None,
) -> bytes:
    row = _owned(db, order_id, user_id)
    current = int(time.time()) if now is None else now
    if row["closed"] is not None and row["closed"] + RETENTION <= current:
        raise Problem(410, "expired_image", "مهلت نگهداری این تصویر پایان یافته است.")
    if revision is None:
        revision = row["receipts"]
    item = db.execute(
        "SELECT image FROM shop_images WHERE order_id=? AND revision=?",
        (order_id, revision),
    ).fetchone()
    if item is None or item["image"] is None:
        raise Problem(404, "unknown_image", "تصویر رسید پیدا نشد.")
    db.execute(
        """INSERT INTO shop_events(order_id,actor,created,stage,revision,action)
           VALUES(?,?,?,?,?,'view')""",
        (order_id, actor or user_id, current, row["stage"], revision),
    )
    return bytes(item["image"])


def purge_expired(db: sqlite3.Connection, now: int) -> int:
    return db.execute(
        """UPDATE shop_images SET image=NULL WHERE image IS NOT NULL AND order_id IN
           (SELECT id FROM shop_orders WHERE closed<=?)""",
        (now - RETENTION,),
    ).rowcount


def _reference(value: str) -> str:
    text = value.strip().translate(_DIGITS)
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}", text):
        raise Problem(422, "invalid_reference", "مرجع معتبر ثبت کنید.")
    return text.upper()


def _check_stage(
    row: sqlite3.Row, stage: str, expected_stage: str | None, revision: int | None
) -> None:
    if stage not in _ALLOWED.get(row["stage"], set()):
        raise _conflict()
    if (
        expected_stage is not None or row["stage"] == "mismatch"
    ) and expected_stage != row["stage"]:
        raise _conflict()
    if stage in _DECISIONS and (
        type(revision) is not int or row["receipts"] != revision
    ):
        raise _conflict()


def _review_amount(stage: str, price: int, amount: int | None) -> int | None:
    if amount is not None and (type(amount) is not int or not 0 < amount < 2**63):
        raise Problem(
            422, "invalid_amount", "مبلغ را به تومان و به‌صورت عدد صحیح وارد کنید."
        )
    if stage == "paid" and amount is None:
        raise Problem(422, "missing_amount", "مبلغ تطبیق‌یافته را وارد کنید.")
    if stage == "refunded":
        if amount is not None and amount != price:
            raise Problem(422, "invalid_amount", "مبلغ استرداد با سفارش برابر نیست.")
        amount = price
    return amount


def _evidence_conflict(
    db: sqlite3.Connection, stage: str, ref: str | None, amount: int | None, price: int
) -> str:
    if (
        ref
        and stage in _PROOF_REQUIRED
        and db.execute(
            """SELECT 1 FROM shop_events WHERE reference=? AND stage IN ('paid','complete','refunded')""",
            (ref,),
        ).fetchone()
    ):
        return "این مرجع قبلاً استفاده شده است."
    if stage == "paid" and amount != price:
        return "مبلغ با مبلغ سفارش برابر نیست."
    return ""


def review(
    db: sqlite3.Connection,
    actor: str,
    order_id: str,
    stage: str,
    now: int,
    *,
    reference: str = "",
    amount: int | None = None,
    reason: str = "",
    revision: int | None = None,
    expected_stage: str | None = None,
) -> dict[str, Any]:
    """تصمیم دستی مدیر در نمونه، بدون تعامل با بانک یا تأمین‌کننده."""
    row = _order(db, order_id)
    _check_stage(row, stage, expected_stage, revision)
    reason = reason.strip()
    if len(reason) > 300 or (
        stage in {"fix", "rejected", "mismatch", "refunded"} and not reason
    ):
        raise Problem(
            422, "invalid_reason", "دلیل را کوتاه و بدون اطلاعات خصوصی بنویسید."
        )
    amount = _review_amount(stage, row["price"], amount)
    ref = _reference(reference) if reference or stage in _PROOF_REQUIRED else None
    conflict = _evidence_conflict(db, stage, ref, amount, row["price"])
    if conflict:
        if stage == "paid":
            _transition(
                db,
                row,
                actor,
                "mismatch",
                now,
                reason=conflict,
                reference=ref,
                amount=amount,
            )
        raise Problem(409, "evidence_conflict", conflict, persist=stage == "paid")
    return _transition(
        db, row, actor, stage, now, reason=reason, reference=ref, amount=amount
    )
