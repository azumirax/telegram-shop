"""پشتیبان رمزگذاری‌شدهٔ نمونه محلی و بازیابی فقط در پایگاه تازه."""

import argparse
import os
import secrets
import sqlite3
import time
from contextlib import closing
from pathlib import Path

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from . import orders
from .storage import initialize, transaction

MAGIC = b"starino-demo-v1"
LIMIT = 64 * 1024 * 1024
LIFETIME = 30 * 86400


def private(path: Path) -> bytes:
    if (
        path.is_symlink()
        or path.stat().st_uid != os.getuid()
        or path.stat().st_mode & 0o077
    ):
        raise ValueError("پروندهٔ کلید باید خصوصی و متعلق به کاربر جاری باشد.")
    key = path.read_bytes()
    if len(key) != 32:
        raise ValueError("کلید معتبر نیست.")
    return key


def write_once(path: Path, data: bytes) -> None:
    with os.fdopen(
        os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb"
    ) as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())


def check(db: sqlite3.Connection) -> None:
    if (
        db.execute("PRAGMA integrity_check").fetchone()[0] != "ok"
        or db.execute("PRAGMA foreign_key_check").fetchone()
    ):
        raise ValueError("نتیجهٔ اعتبارسنجی پایگاه ناموفق بود.")


def backup(root: Path, destination: Path, recovery: Path, now: int) -> None:
    identity = private(root / "identity")
    if (root / "demo.sqlite").stat().st_size > LIMIT:
        raise ValueError("پایگاه از محدودهٔ تمرین محلی بزرگ‌تر است.")
    with (
        closing(
            sqlite3.connect(
                (root / "demo.sqlite").resolve().as_uri() + "?mode=ro", uri=True
            )
        ) as src,
        closing(sqlite3.connect(":memory:")) as tmp,
    ):
        src.backup(tmp)
        check(tmp)
        tmp.execute("PRAGMA secure_delete=ON")
        # No session or pending sign-in may survive a restore.
        tmp.execute("DELETE FROM auth_sessions")
        tmp.execute("DELETE FROM auth_challenges")
        tmp.execute("DELETE FROM quotes")
        orders.purge_expired(tmp, now)
        tmp.commit()
        raw = tmp.serialize()
    if len(raw) > LIMIT:
        raise ValueError("پشتیبان از محدودهٔ تمرین محلی بزرگ‌تر است.")
    secret = AESGCM.generate_key(bit_length=256)
    nonce = secrets.token_bytes(12)
    header = MAGIC + now.to_bytes(8)
    sealed = AESGCM(secret).encrypt(nonce, identity + raw, header)
    if (
        destination.exists()
        or destination.resolve().is_relative_to(root.resolve())
        or recovery.resolve().is_relative_to(root.resolve())
        or destination.resolve().parent == recovery.resolve().parent
    ):
        raise ValueError(
            "برای پشتیبان و کلید، دو مسیر مستقل خارج از محل اجرا انتخاب کنید."
        )
    write_once(recovery, secret)
    write_once(destination, header + nonce + sealed)


def restore(archive: Path, recovery: Path, root: Path, now: int) -> bytes:
    if archive.stat().st_size > LIMIT + 256:
        raise ValueError("اندازهٔ پشتیبان معتبر نیست.")
    data = archive.read_bytes()
    offset = len(MAGIC) + 8
    if not data.startswith(MAGIC) or len(data) < offset + 60:
        raise ValueError("نوع پشتیبان معتبر نیست.")
    opened = AESGCM(private(recovery)).decrypt(
        data[offset : offset + 12], data[offset + 12 :], data[:offset]
    )
    made = int.from_bytes(data[len(MAGIC) : offset])
    if not 0 <= now - made < LIFETIME:
        raise ValueError("زمان پشتیبان معتبر نیست یا مهلت نگهداری پایان یافته است.")
    identity, raw = opened[:32], opened[32:]
    with closing(sqlite3.connect(":memory:")) as db:
        db.deserialize(raw)
        check(db)
    if any(root.iterdir()):
        raise FileExistsError("بازیابی تنها در پوشهٔ خالی ممکن است.")
    path = root / "demo.sqlite"
    write_once(path, raw)
    initialize(path, identity, now)
    with transaction(path) as restored:
        restored.execute("DELETE FROM auth_sessions")
        restored.execute("DELETE FROM auth_challenges")
        check(restored)
    return identity


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("root", type=Path)
    parser.add_argument("destination", type=Path)
    parser.add_argument("key", type=Path)
    options = parser.parse_args()
    backup(options.root, options.destination, options.key, int(time.time()))
    print("پشتیبان خصوصی تهیه شد. کلید را جدا از فایل و خارج از مخزن نگهدارید.")
