"""محدودیت کاربر و وضعیت سرویس‌های نمونه با سابقه و کنترل نسخه."""

import sqlite3
from typing import Any

from .errors import Problem

SCHEMA = """
CREATE TABLE IF NOT EXISTS control_history (
 id INTEGER PRIMARY KEY, target TEXT NOT NULL, version INTEGER NOT NULL,
 enabled INTEGER NOT NULL CHECK(enabled IN (0,1)), reason TEXT NOT NULL,
 actor TEXT NOT NULL, changed INTEGER NOT NULL, UNIQUE(target,version)
);
"""
SERVICES = ("login", "ordering", "reviewer")
Data = dict[str, Any]


def current(db: sqlite3.Connection, target: str) -> Data:
    row = db.execute(
        "SELECT * FROM control_history WHERE target=? ORDER BY version DESC LIMIT 1",
        (target,),
    ).fetchone()
    return (
        dict(row, enabled=bool(row["enabled"]))
        if row
        else {"target": target, "version": 0, "enabled": True}
    )


def require(db: sqlite3.Connection, target: str) -> None:
    if not current(db, target)["enabled"]:
        raise Problem(
            403,
            "disabled",
            "این بخش موقتاً غیرفعال است. برای راهنمایی با پشتیبانی تماس بگیرید.",
        )


def change(
    db: sqlite3.Connection,
    target: str,
    version: int,
    enabled: bool,
    reason: str,
    actor: str,
    now: int,
) -> Data:
    if target not in SERVICES and (
        not target.startswith("customer/")
        or not db.execute(
            "SELECT 1 FROM auth_customers WHERE id=?", (target[9:],)
        ).fetchone()
    ):
        raise Problem(404, "target", "مورد انتخابی پیدا نشد.")
    if not reason.strip():
        raise Problem(422, "reason", "دلیل تغییر را وارد کنید.")
    if current(db, target)["version"] != version:
        raise Problem(
            409, "outdated", "تغییر هم‌زمان ثبت شده است. اطلاعات را تازه کنید."
        )
    db.execute(
        "INSERT INTO control_history(target,version,enabled,reason,actor,changed) VALUES (?,?,?,?,?,?)",
        (target, version + 1, enabled, reason.strip(), actor, now),
    )
    if target.startswith("customer/") and not enabled:
        db.execute("DELETE FROM auth_sessions WHERE customer=?", (target[9:],))
    return current(db, target)


def customers(db: sqlite3.Connection, query: str) -> list[Data]:
    return [
        dict(row, verified=True, access=current(db, "customer/" + row["id"]))
        for row in db.execute(
            """SELECT c.id,c.created,count(o.id) AS orders FROM auth_customers c
                LEFT JOIN shop_orders o ON c.id=o.user_id
                WHERE instr(c.id,?)>0 GROUP BY c.id ORDER BY c.created DESC LIMIT 100""",
            (query,),
        )
    ]


def note(
    db: sqlite3.Connection, identifier: str, actor: str, reason: str, now: int
) -> None:
    if not reason.strip():
        raise Problem(422, "note", "یادداشت نمی‌تواند خالی باشد.")
    if not db.execute(
        """INSERT INTO shop_events(order_id,actor,created,stage,revision,action,reason)
          SELECT id,?,?,stage,receipts,'note',? FROM shop_orders WHERE id=?""",
        (actor, now, reason.strip(), identifier),
    ).rowcount:
        raise Problem(404, "order", "سفارش پیدا نشد.")
