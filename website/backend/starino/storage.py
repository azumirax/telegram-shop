"""پایگاه جدا برای یک نمونه خصوصی. هیچ تنظیمی از ربات خوانده نمی‌شود."""

import hmac
import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path

from . import auth, controls, orders, pricing
from .errors import Problem

SCHEMA = """
CREATE TABLE IF NOT EXISTS identity_key (id INTEGER PRIMARY KEY CHECK(id=1), tag BLOB NOT NULL);
CREATE TABLE IF NOT EXISTS quotes (
 id TEXT PRIMARY KEY, scope BLOB NOT NULL, owner TEXT REFERENCES auth_customers(id),
 selection TEXT NOT NULL, expires INTEGER NOT NULL,
 replacement TEXT, order_id TEXT UNIQUE
);
CREATE INDEX IF NOT EXISTS quote_scope ON quotes(scope);
CREATE TABLE IF NOT EXISTS site_display (
 version INTEGER PRIMARY KEY, actor TEXT NOT NULL, changed INTEGER NOT NULL,
 reason TEXT NOT NULL, settings TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS site_copy (
 slug TEXT PRIMARY KEY, data TEXT NOT NULL, version INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS site_history (
 id INTEGER PRIMARY KEY, slug TEXT NOT NULL, version INTEGER NOT NULL,
 actor TEXT NOT NULL, changed INTEGER NOT NULL, data TEXT NOT NULL,
 UNIQUE(slug,version)
);
"""


@contextmanager
def transaction(path: Path, *, write: bool = True) -> Iterator[sqlite3.Connection]:
    with closing(
        sqlite3.connect(path, isolation_level=None, timeout=8, check_same_thread=False)
    ) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("PRAGMA secure_delete=ON")
        db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
        try:
            yield db
        except Problem as exc:
            if exc.persist:
                db.commit()
            raise
        else:
            db.commit()


def initialize(path: Path, key: bytes, now: int) -> None:
    if len(key) != 32:
        raise ValueError("کلید جداگانه ۳۲ بایتی لازم است.")
    path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    path.touch(mode=0o600, exist_ok=True)
    with closing(sqlite3.connect(path, isolation_level=None)) as db:
        if db.execute("PRAGMA user_version").fetchone()[0] not in (0, 1, 2):
            raise RuntimeError("نسخهٔ پایگاه ناسازگار است.")
        db.executescript(
            "BEGIN IMMEDIATE;"
            + auth.SCHEMA
            + pricing.SCHEMA
            + orders.SCHEMA
            + SCHEMA
            + controls.SCHEMA
        )
        tag = hmac.digest(key, b"starino/storage/v1", "sha256")
        db.execute("INSERT OR IGNORE INTO identity_key VALUES(1,?)", (tag,))
        if not hmac.compare_digest(
            db.execute("SELECT tag FROM identity_key").fetchone()[0], tag
        ):
            raise RuntimeError("کلید با پایگاه داده مطابقت ندارد.")
        pricing.seed(db, now)
        orders.purge_expired(db, now)
        db.execute("PRAGMA user_version=2")
        db.commit()
