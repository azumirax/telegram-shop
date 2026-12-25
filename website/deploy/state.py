"""پشتیبان برخط سایت و بازیابی در مسیر تازه و ایزوله، بدون نیاز به کد سرویس."""

import argparse
import hmac
import json
import os
import re
import secrets
import sqlite3
import stat
import struct
import tempfile
import time
from contextlib import closing
from pathlib import Path
from typing import BinaryIO

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

MAGIC = b"STARINO-SITE-01"
HEADER = struct.Struct(f">{len(MAGIC)}sQ12sI")
MAX_METADATA = 1024 * 1024
CHUNK = 1024 * 1024
LIFETIME = 30 * 86400
RETENTION = 90 * 86400
DATABASE = "database/store.sqlite"
REQUIRED = {"database/identity", "private/owner", "private/reviewer"}
OPTIONAL = {"database/phone", "private/destination-key", "private/destination-current"}
VERSION = re.compile(r"private/destination-([0-9a-f]{32})")
SERVICE_UID = 10002


def _check(ok: bool) -> None:
    if not ok:
        raise ValueError("ساختار، دسترسی یا تمامیت داده معتبر نیست.")


def _directory(folder: Path, *, source: bool = False) -> None:
    info = folder.lstat()
    allowed = {os.geteuid()}
    if source and os.geteuid() == 0:
        allowed.add(SERVICE_UID)
    _check(
        folder.absolute() == folder.resolve(strict=True)
        and stat.S_ISDIR(info.st_mode)
        and stat.S_IMODE(info.st_mode) == 0o700
        and info.st_uid in allowed
    )


def _read(path: Path, *, source: bool = False) -> BinaryIO:
    stream = os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb")
    info = os.fstat(stream.fileno())
    allowed = {os.geteuid()}
    if source and os.geteuid() == 0:
        allowed.add(SERVICE_UID)
    if not (
        stat.S_ISREG(info.st_mode)
        and stat.S_IMODE(info.st_mode) == 0o600
        and info.st_nlink == 1
        and info.st_uid in allowed
    ):
        stream.close()
        raise ValueError("پروندهٔ ورودی خصوصی نیست.")
    return stream


def _new(path: Path) -> BinaryIO:
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
    return os.fdopen(os.open(path, flags, 0o600), "wb")


def _sync(folder: Path) -> None:
    fd = os.open(folder, os.O_DIRECTORY | os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _save(path: Path, data: bytes) -> None:
    with _new(path) as output:
        output.write(data)
        output.flush()
        os.fsync(output.fileno())


def keygen(key: Path) -> None:
    _directory(key.parent)
    _save(key, AESGCM.generate_key(bit_length=256))
    _sync(key.parent)


def _key(archive: Path, key: Path) -> bytes:
    _directory(archive.parent)
    _directory(key.parent)
    _check(not key.parent.resolve().is_relative_to(archive.parent.resolve()))
    _check(not archive.parent.resolve().is_relative_to(key.parent.resolve()))
    with _read(key) as stream:
        raw = stream.read(33)
    _check(len(raw) == 32)
    return raw


def _validate(files: dict[str, bytes]) -> None:
    _check(REQUIRED <= files.keys())
    _check(len(files["database/identity"]) == 32)
    _check(files["private/owner"].strip() != files["private/reviewer"].strip())
    for name in ("private/owner", "private/reviewer"):
        _check(len(files[name].strip()) >= 32 and files[name].isascii())
    versions = files.keys() - REQUIRED - OPTIONAL
    if (
        versions
        or "private/destination-current" in files
        or "private/destination-key" in files
    ):
        _check(
            {"private/destination-key", "private/destination-current"} <= files.keys()
        )
        key = files["private/destination-key"]
        current = files["private/destination-current"]
        _check(
            len(key) == 32
            and "private/destination-" + current.decode("ascii") in versions
        )
        for name in versions:
            match = VERSION.fullmatch(name)
            if not match:
                raise ValueError("نسخهٔ مقصد معتبر نیست.")
            data = files[name]
            AESGCM(key).decrypt(data[:12], data[12:], match[1].encode("ascii"))


def _settings(root: Path) -> dict[str, bytes]:
    files: dict[str, bytes] = {}
    for folder in ("database", "private"):
        _directory(root / folder, source=True)
        for item in (root / folder).iterdir():
            name = folder + "/" + item.name
            if name in {
                DATABASE,
                DATABASE + "-wal",
                DATABASE + "-shm",
                DATABASE + "-journal",
            }:
                # SQLite may create or remove a journal between listing and inspection.
                try:
                    info = item.lstat()
                except FileNotFoundError:
                    continue
                _check(stat.S_ISREG(info.st_mode) and info.st_nlink == 1)
                continue
            _check(name in REQUIRED | OPTIONAL or VERSION.fullmatch(name) is not None)
            with _read(item, source=True) as stream:
                data = stream.read(4097)
            _check(0 < len(data) <= 4096)
            files[name] = data
    _validate(files)
    return files


def _sanitize(db: sqlite3.Connection, identity: bytes, now: int) -> None:
    db.execute("PRAGMA trusted_schema=OFF")
    db.execute("PRAGMA secure_delete=ON")
    db.execute("PRAGMA foreign_keys=ON")
    _check(db.execute("PRAGMA user_version").fetchone()[0] == 2)
    row = db.execute("SELECT tag FROM identity_key WHERE id=1").fetchone()
    expected = hmac.digest(identity, b"starino/storage/v1", "sha256")
    _check(row is not None and hmac.compare_digest(row[0], expected))
    _check(db.execute("PRAGMA integrity_check").fetchall() == [("ok",)])
    _check(db.execute("PRAGMA foreign_key_check").fetchone() is None)
    # تغییر فقط در کپی. در بازیابی هم ممکن است مهلت چند تصویر دیگر گذشته باشد.
    db.execute("DELETE FROM auth_sessions")
    db.execute("DELETE FROM auth_challenges")
    db.execute("DELETE FROM quotes")
    db.execute(
        """UPDATE shop_images SET image=NULL WHERE image IS NOT NULL AND order_id IN
           (SELECT id FROM shop_orders WHERE closed<=?)""",
        (now - RETENTION,),
    )
    db.commit()
    _check(db.execute("PRAGMA journal_mode=DELETE").fetchone()[0] == "delete")
    _check(db.execute("PRAGMA integrity_check").fetchall() == [("ok",)])


def _snapshot(source: Path, target: Path, identity: bytes, now: int) -> None:
    with _read(source, source=True) as original:
        _save(target, b"")
        with (
            closing(
                sqlite3.connect(source.absolute().as_uri() + "?mode=ro", uri=True)
            ) as live,
            closing(sqlite3.connect(target)) as copy,
        ):
            live.execute("PRAGMA trusted_schema=OFF")
            live.backup(copy, pages=128)
            _check(os.path.samestat(os.fstat(original.fileno()), source.lstat()))
            _sanitize(copy, identity, now)


def _seal(
    path: Path, output: Path, key: bytes, files: dict[str, bytes], now: int
) -> None:
    metadata = json.dumps({k: v.hex() for k, v in files.items()}).encode("ascii")
    _check(len(metadata) <= MAX_METADATA)
    nonce = secrets.token_bytes(12)
    header = HEADER.pack(MAGIC, now, nonce, len(metadata))
    encrypt = Cipher(algorithms.AES(key), modes.GCM(nonce)).encryptor()
    encrypt.authenticate_additional_data(header)
    with path.open("rb") as source, _new(output) as dest:
        dest.write(header)
        dest.write(bytes(16))
        dest.write(encrypt.update(metadata))
        while chunk := source.read(CHUNK):
            dest.write(encrypt.update(chunk))
        dest.write(encrypt.finalize())
        dest.seek(len(header))
        dest.write(encrypt.tag)
        dest.flush()
        os.fsync(dest.fileno())


def _open(archive: Path, target: Path, key: bytes, now: int) -> dict[str, bytes]:
    # تا تأیید برچسب، کپی موقت هرگز بازخوانی، تفسیر یا منتشر نمی‌شود.
    with _read(archive) as source, _new(target) as output:
        header = source.read(HEADER.size)
        _check(len(header) == HEADER.size)
        magic, made, nonce, size = HEADER.unpack(header)
        _check(magic == MAGIC and 0 < size <= MAX_METADATA)
        decrypt = Cipher(
            algorithms.AES(key), modes.GCM(nonce, source.read(16))
        ).decryptor()
        decrypt.authenticate_additional_data(header)
        metadata = decrypt.update(source.read(size))
        while chunk := source.read(CHUNK):
            output.write(decrypt.update(chunk))
        output.write(decrypt.finalize())
    _check(0 <= now - made < LIFETIME)
    files = {name: bytes.fromhex(value) for name, value in json.loads(metadata).items()}
    _validate(files)
    return files


def backup(root: Path, archive: Path, key: Path, now: int) -> None:
    _directory(root, source=True)
    secret = _key(archive, key)
    _check(all(not p.resolve().is_relative_to(root.resolve()) for p in (archive, key)))
    if os.path.lexists(archive):
        raise FileExistsError
    files = _settings(root)
    _check(secret not in files.values())
    with tempfile.TemporaryDirectory(dir=archive.parent) as temp:
        target = Path(temp) / "snapshot"
        encrypted = Path(temp) / "sealed"
        _snapshot(root / DATABASE, target, files["database/identity"], now)
        _check(files == _settings(root))
        _seal(target, encrypted, secret, files, now)
        os.link(encrypted, archive)
    _sync(archive.parent)


def restore(archive: Path, dest: Path, key: Path, now: int) -> None:
    _directory(dest.parent)
    secret = _key(archive, key)
    if os.path.lexists(dest):
        raise FileExistsError
    _check(not any((folder / DATABASE).exists() for folder in dest.resolve().parents))
    _check(
        all(
            not dest.resolve().is_relative_to(p.parent.resolve())
            for p in (archive, key)
        )
    )
    with tempfile.TemporaryDirectory(dir=dest.parent) as temp:
        root = Path(temp) / "restored"
        root.mkdir(mode=0o700)
        for name in ("database", "private"):
            (root / name).mkdir(mode=0o700)
        target = root / DATABASE
        files = _open(archive, target, secret, now)
        with closing(sqlite3.connect(target)) as db:
            _sanitize(db, files["database/identity"], now)
        for name, value in files.items():
            _save(root / name, value)
        with target.open("rb") as data:
            os.fsync(data.fileno())
        for folder in root.iterdir():
            if os.geteuid() == 0:
                for path in [*folder.iterdir(), folder]:
                    os.chown(path, SERVICE_UID, SERVICE_UID)
            _sync(folder)
        _sync(root)
        if os.path.lexists(dest):
            raise FileExistsError
        root.rename(dest)
        _sync(dest.parent)


def daily(root: Path, folder: Path, key: Path, now: int) -> None:
    """یک کپی تازه، کنترل رمزگشایی و سلامت، سپس چرخش کپی‌های روزانهٔ همین کلید."""
    dest = folder / f"daily-{now}.starino"
    backup(root, dest, key, now)
    secret = _key(dest, key)
    with tempfile.TemporaryDirectory(dir=folder) as temp:
        target = Path(temp) / "check"
        settings = _open(dest, target, secret, now)
        with closing(sqlite3.connect(target)) as db:
            _sanitize(db, settings["database/identity"], now)
    for old in folder.iterdir():
        match = re.fullmatch(r"daily-([0-9]{1,12})[.]starino", old.name)
        if not match or now - int(match[1]) < LIFETIME - 86400:
            continue
        # فقط نام، تاریخ، امضا و نوع مورد انتظار. کپی دستی و فایل دیگر را کنار بگذار.
        with _read(old) as stream:
            info = os.fstat(stream.fileno())
            header = stream.read(HEADER.size)
            if len(header) != HEADER.size:
                continue
            magic, made, nonce, _ = HEADER.unpack(header)
            if magic != MAGIC or made != int(match[1]):
                continue
            tag = stream.read(16)
            if len(tag) != 16:
                continue
            decrypt = Cipher(algorithms.AES(secret), modes.GCM(nonce, tag)).decryptor()
            decrypt.authenticate_additional_data(header)
            while chunk := stream.read(CHUNK):
                decrypt.update(chunk)
            decrypt.finalize()
            _check(os.path.samestat(info, old.lstat()))
            old.unlink()
    _sync(folder)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for name, args in (
        ("keygen", ("key",)),
        ("backup", ("state", "archive", "key")),
        ("daily", ("state", "folder", "key")),
        ("restore", ("archive", "state", "key")),
    ):
        command = commands.add_parser(name)
        for arg in args:
            command.add_argument(arg, type=Path)
    options = parser.parse_args()
    os.umask(0o077)
    now = int(time.time())
    try:
        if options.command == "keygen":
            keygen(options.key)
        elif options.command == "daily":
            daily(options.state, options.folder, options.key, now)
        elif options.command == "backup":
            backup(options.state, options.archive, options.key, now)
        else:
            restore(options.archive, options.state, options.key, now)
    except FileExistsError:
        parser.exit(1, "مقصد از قبل وجود دارد. مسیر جدید انتخاب کنید.\n")
    except (
        OSError,
        ValueError,
        TypeError,
        KeyError,
        RuntimeError,
        sqlite3.Error,
        InvalidTag,
    ):
        parser.exit(
            1, "عملیات ناموفق بود. دسترسی، سازگاری و تمامیت پشتیبان را بررسی کنید.\n"
        )
    print("عملیات با موفقیت انجام شد.")


if __name__ == "__main__":
    main()
