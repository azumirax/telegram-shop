"""پیش‌فاکتور قابل بازیابی و رضایت مستقل برای هر تغییر مبلغ یا انقضا."""

import json
import re
import secrets
import sqlite3
from typing import Any

from . import orders, pricing
from .errors import Problem

Data = dict[str, Any]


def catalog(db: sqlite3.Connection, now: int) -> Data:
    state = pricing.settings(db)
    result: Data = {"minimum": state["minimum"], "maximum": state["maximum"]}
    for product, options in (
        ("stars", state["packages"]),
        ("premium", state["periods"]),
    ):
        result[product] = {}
        for amount in options:
            try:
                result[product][str(amount)] = pricing.price(db, product, amount, now)[
                    "price"
                ]
            except Problem as exc:
                if exc.code not in (
                    "unavailable",
                    "amount",
                    "rate_unavailable",
                    "price_unavailable",
                ):
                    raise
    return result


def view(identifier: str, selection: Data, expires: int) -> Data:
    return {
        "id": identifier,
        "expires": expires,
        "quotedAt": selection["snapshot"]["quoted_at"] * 1000,
        **{
            name: selection[name]
            for name in ("product", "recipient", "gift", "price", "amount")
        },
    }


def save(
    db: sqlite3.Connection,
    scope: bytes,
    owner: str | None,
    snapshot: Data,
    recipient: str,
    gift: bool,
) -> Data:
    identifier = secrets.token_urlsafe(24)
    expires = snapshot["quoted_at"] + snapshot["ttl"]
    data = {
        "snapshot": snapshot,
        "product": snapshot["product"],
        "amount": snapshot["amount"],
        "price": snapshot["price"],
        "recipient": recipient,
        "gift": gift,
    }
    db.execute(
        "INSERT INTO quotes(id,scope,owner,selection,expires) VALUES (?,?,?,?,?)",
        (identifier, scope, owner, json.dumps(data), expires),
    )
    return view(identifier, data, expires)


def create(
    db: sqlite3.Connection,
    scope: bytes,
    owner: str | None,
    product: str,
    amount: str | int,
    recipient: str,
    gift: bool,
    now: int,
) -> Data:
    count = pricing.parse_amount(product, amount)
    username = recipient.strip().removeprefix("@")
    if not re.fullmatch(r"[a-zA-Z][a-zA-Z0-9_]{3,30}[a-zA-Z0-9]", username):
        raise Problem(422, "recipient", "نام کاربری گیرنده معتبر نیست.")
    snapshot = pricing.price(db, product, count, now)
    # Only the last unfinished choice can become an order in this browser.
    db.execute(
        "DELETE FROM quotes WHERE order_id IS NULL AND (scope=? OR expires<?)",
        (scope, now - 86400),
    )
    return save(db, scope, owner, snapshot, username, gift)


def pending(db: sqlite3.Connection, scope: bytes, owner: str | None) -> Data | None:
    row = db.execute(
        """SELECT * FROM quotes WHERE scope=? AND owner IS ?
                     AND replacement IS NULL AND order_id IS NULL""",
        (scope, owner),
    ).fetchone()
    return (
        view(row["id"], json.loads(row["selection"]), row["expires"]) if row else None
    )


def confirm(
    db: sqlite3.Connection, scope: bytes, owner: str, identifier: str, now: int
) -> Data:
    row = db.execute(
        "SELECT * FROM quotes WHERE id=? AND scope=? AND owner=?",
        (identifier, scope, owner),
    ).fetchone()
    if not row:
        raise Problem(404, "quote", "پیش‌فاکتور پیدا نشد. محصول را دوباره انتخاب کنید.")
    if row["order_id"]:
        return {"order": orders.get(db, owner, row["order_id"])}
    if row["replacement"]:
        fresh = pending(db, scope, owner)
        if fresh is None:
            raise Problem(409, "replaced", "این پیش‌فاکتور قبلاً جایگزین شده است.")
        return {"needs_confirmation": fresh}
    previous = json.loads(row["selection"])
    snap = pricing.price(db, previous["product"], previous["amount"], now)
    if row["expires"] <= now or snap["price"] != previous["price"]:
        quote = save(db, scope, owner, snap, previous["recipient"], previous["gift"])
        db.execute(
            "UPDATE quotes SET replacement=? WHERE id=?", (quote["id"], identifier)
        )
        return {"needs_confirmation": quote}
    snap["confirmed_at"] = now
    previous["snapshot"] = snap
    order = orders.place(db, owner, identifier, previous, now)
    db.execute("UPDATE quotes SET order_id=? WHERE id=?", (order["id"], identifier))
    return {"order": order}
