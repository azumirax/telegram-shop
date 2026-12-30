"""ساخت جریانی نسخه و بازیابی جدا. هیچ عملیات روی پایگاه فروشگاه جز خواندن نیست."""

import fcntl
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import tarfile
import tempfile
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from threading import Timer
from typing import IO, cast
from zipfile import ZIP_STORED, ZipFile

from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)
from dotenv import dotenv_values

_SCHEMA = "0022"
_DB_IMAGE = "postgres:16-alpine@sha256:e7642ac3e515e24afb33f63eb6a21f3326e4c0ae6110129f5ef206ee48502c93"
_CHUNK = 1024 * 1024
_TAG = b"starino-backup-v1\0"
_CONFIG = {
    "SHOP_ENVIRONMENT": "development|test|staging|production",
    "SHOP_PANEL_PORT": r"[0-9]{1,5}",
    "SHOP_TIMEOUT": r"[0-9]{1,4}",
    "SHOP_PANEL_ORIGIN": r"https://[a-z0-9.-]+|http://127\.0\.0\.1:[0-9]{1,5}",
    "SHOP_BOT_USERNAME": r"[A-Za-z0-9_]{5,32}",
    "SHOP_OWNER_ID": r"[0-9]{1,16}",
    "SHOP_MANAGER_ID": r"[0-9]{1,16}",
}

# بررسی هم پیش از تهیه و هم بعد از بازسازی. پایگاه یک‌بارهٔ مالک جزو فروشگاه نیست.
_CHECK = """
SELECT (SELECT version_num FROM public.alembic_version)
 WHERE to_regclass('shop.fragment_owner_scope') IS NULL
   AND NOT EXISTS (SELECT FROM shop.orders WHERE service='fragment_owner_50')
   AND EXISTS (SELECT FROM shop.sales_control WHERE singleton)
"""
_QUARANTINE = """
UPDATE shop.sales_control
SET mode='stopped', quarantine=true, revision=revision+1, manager_id=NULL, audience='{}'
WHERE singleton RETURNING quarantine AND mode='stopped'
"""
# مانده در هر دفتر، منبع هر سطر و طرف دیگر رابطه را جداگانه تطبیق بده.
_RECONCILE = """
WITH balances AS (
    SELECT *,sum(amount) OVER (PARTITION BY sandbox,user_id ORDER BY id) AS running
    FROM shop.journal
), bad_entry AS (
    SELECT FROM balances j
    LEFT JOIN shop.orders o ON o.id=coalesce(j.order_id,j.refund_order_id)
    LEFT JOIN shop.deposits d ON d.id=j.deposit_id
    LEFT JOIN shop.ton_invoices i ON i.id=j.ton_invoice_id
    WHERE j.running<>j.balance_after OR j.running<0 OR
      (CASE
        WHEN j.deposit_id IS NOT NULL THEN
          (d.sandbox,d.user_id,d.amount,d.state)=(j.sandbox,j.user_id,j.amount,'settled')
        WHEN j.ton_invoice_id IS NOT NULL THEN
          (i.sandbox,i.user_id,i.amount)=(j.sandbox,j.user_id,j.amount) AND
          EXISTS (SELECT FROM shop.ton_incoming WHERE invoice_id=i.id AND outcome='credited')
        ELSE
          (o.sandbox,o.user_id,o.total)=(j.sandbox,j.user_id,abs(j.amount)) AND
          (j.refund_order_id IS NULL OR o.state='failed')
      END) IS NOT TRUE
), bad_order AS (
    SELECT FROM shop.orders o
    LEFT JOIN shop.order_results r ON r.order_id=o.id
    LEFT JOIN shop.journal j ON j.order_id=o.id
    LEFT JOIN shop.journal b ON b.refund_order_id=o.id
    WHERE NOT EXISTS (SELECT FROM shop.order_events WHERE order_id=o.id AND state=o.state)
       OR (r.order_id IS NOT NULL)<>(o.state IN ('delivered','failed'))
       OR (b.id IS NOT NULL)<>(o.state='failed' AND j.id IS NOT NULL)
       OR (j.id IS NOT NULL)<>(o.state='delivered' OR EXISTS (
            SELECT FROM shop.order_events WHERE order_id=o.id AND state='reserved'
              AND detail->>'prepaid'='toman'))
       OR (o.state='delivered' AND (r.receipt IS NULL OR r.profit<>o.total-r.cost-r.fee))
       OR (o.state='failed' AND (r.cost<>0 OR r.profit<>-r.fee))
)
SELECT count(*) FROM shop.orders WHERE state IN ('quoted','reserved','unknown')
HAVING NOT EXISTS (SELECT FROM bad_entry) AND NOT EXISTS (SELECT FROM bad_order)
   AND NOT EXISTS (SELECT FROM shop.deposits d WHERE state='settled'
                   AND NOT EXISTS (SELECT FROM shop.journal WHERE deposit_id=d.id))
   AND NOT EXISTS (SELECT FROM shop.ton_incoming t WHERE outcome='credited'
                   AND NOT EXISTS (SELECT FROM shop.journal WHERE ton_invoice_id=t.invoice_id))
"""


# پیش از فراخوانی دستگاه، Authority رویداد امضا را commit می‌کند. وقفه در همین
# فاصله نیز باید مصرف محسوب شود. دسترسی به پوشهٔ خصوصی دستگاه لازم نیست.
_ISSUED = """
SELECT encode(sha256(convert_to('starino:customer:consumed:v1:', 'UTF8')
              || uuid_send(o.payment_id)), 'hex') AS marker
FROM shop.orders o
WHERE NOT o.sandbox AND EXISTS (
    SELECT FROM shop.fragment_audit a WHERE a.order_id=o.id
      AND a.reason IN ('customer_sign','customer_submit','customer_broadcast'))
ORDER BY marker
"""


def command(args: list[str], data: bytes | None = None, timeout: int = 60) -> bytes:
    return subprocess.run(
        args,
        input=data or b"",
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        timeout=timeout,
        check=True,
    ).stdout


def _query(prefix: list[str], sql: str) -> str:
    answer = command(
        [*prefix, "psql", "-XqAt", "-U", "shop", "-d", "shop", "-v", "ON_ERROR_STOP=1"],
        sql.encode(),
        timeout=300,
    )
    return answer.decode().strip()


def _dump(prefix: list[str]) -> list[str]:
    return [
        *prefix,
        "pg_dump",
        "-Fc",
        "-U",
        "shop",
        "-d",
        "shop",
        "--no-acl",
        "--no-owner",
        "--lock-wait-timeout=5s",
        "--exclude-table=shop.fragment_owner_scope",
    ]


def _pump(
    source: IO[bytes], destination: IO[bytes] | None = None, limit: int | None = None
) -> str:
    digest = hashlib.sha256()
    while limit is None or limit > 0:
        chunk = source.read(_CHUNK if limit is None else min(_CHUNK, limit))
        if not chunk:
            if limit:
                raise ValueError
            break
        if limit is not None:
            limit -= len(chunk)
        digest.update(chunk)
        if destination is not None:
            destination.write(chunk)
    return digest.hexdigest()


def _stream(args: list[str], output: IO[bytes]) -> str:
    with subprocess.Popen(
        args,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    ) as process:
        assert process.stdout is not None
        timeout = Timer(1800, process.kill)
        timeout.start()
        try:
            digest = _pump(process.stdout, output)
            if process.wait(30):
                raise RuntimeError
            return digest
        finally:
            timeout.cancel()
            if process.poll() is None:
                process.kill()


def _settings(root: Path, env: Path | None = None) -> bytes:
    # خواندن بدون بسط متغیرها و بدون کپی فایل یا مجوزهای انتشار
    values = dotenv_values(env or root / ".env", interpolate=False)
    selected = {
        k: v
        for k, pattern in _CONFIG.items()
        if (v := values.get(k)) and re.fullmatch(pattern, v)
    }
    if "SHOP_ENVIRONMENT" not in selected:
        raise ValueError
    return json.dumps(selected, sort_keys=True).encode()


def _device(root: Path, location: Path | None = None) -> bytes:
    # همان قفل app.owner_console. نه symlink و نه فایل دیگری در پوشه خوانده نمی‌شود.
    directory = os.open(
        location or root.parent / "shop-phase5-device",
        os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW,
    )
    try:
        fcntl.flock(directory, fcntl.LOCK_SH | fcntl.LOCK_NB)
        parent = os.fstat(directory)
        if parent.st_uid != 10001 or parent.st_mode & 0o077:
            raise PermissionError
        fd = os.open(
            "owner.bin", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory
        )
        with os.fdopen(fd, "rb") as source:
            info = os.fstat(fd)
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_uid != parent.st_uid
                or info.st_mode & 0o077
                or info.st_nlink != 1
                or not 28 < info.st_size <= 16384
            ):
                raise ValueError
            blob = source.read(16385)
            if len(blob) != info.st_size:
                raise ValueError
            return blob
    finally:
        os.close(directory)


def _pack(stream: IO[bytes], root: Path, project: str, compose: list[str]) -> None:
    git = ["git", "--no-optional-locks", "-C", str(root)]
    commit = command([*git, "rev-parse", "HEAD"]).decode().strip()
    if not re.fullmatch("[a-f0-9]{40}", commit) or command(
        [*git, "status", "--porcelain", "--untracked-files=no"]
    ):
        raise ValueError
    front = [*compose, "exec", "-T", "-u", "postgres", "postgres"]
    if _query(front, _CHECK) != _SCHEMA:
        raise ValueError
    if not _query(front, _RECONCILE).isdecimal():
        raise ValueError
    files = command([*git, "ls-tree", "-r", "-z", "--name-only", commit]).split(b"\x00")
    if any(
        re.search(rb"(^|/)\.env($|\.)|\.(key|stb|pem|session|dump)$", name)
        for name in files
    ):
        raise ValueError
    location = env = None
    if "deploy/retained.yaml" in compose:
        env = Path(compose[compose.index("--env-file") + 1])
        location = Path(
            dotenv_values(env, interpolate=False)["STARINO_STAGING_DEVICE"] or ""
        )
        if not location.is_absolute() or location.resolve(strict=True) != location:
            raise PermissionError
    settings = _settings(root, env)
    parts = {"settings.json": hashlib.sha256(settings).hexdigest()}
    with ZipFile(stream, "w") as archive:
        archive.writestr("settings.json", settings)
        if any(Path(x).name == "device.yaml" for x in compose):
            blob = _device(root, location)
            archive.writestr("owner.bin", blob)
            parts["owner.bin"] = hashlib.sha256(blob).hexdigest()
        for name, args in (
            ("source.tar.gz", [*git, "archive", "--format=tar.gz", commit]),
            ("store.dump", _dump(front)),
        ):
            with archive.open(name, "w", force_zip64=True) as member:
                parts[name] = _stream(args, member)
        archive.writestr(
            "manifest.json",
            json.dumps(
                {
                    "format": 1,
                    "created": int(time.time()),
                    "project": project,
                    "commit": commit,
                    "schema": _SCHEMA,
                    "postgres": _DB_IMAGE,
                    "profiles": [Path(x).name for x in compose if x.endswith(".yaml")],
                    "sha256": parts,
                },
                sort_keys=True,
            ),
        )


def verify(file: IO[bytes], public: bytes) -> int:
    """احراز قبل از هر پردازش. کلید اعتبارسنجی از منبع مستقلی می‌آید."""
    length = file.seek(0, os.SEEK_END) - 64
    file.seek(0)
    if length < 200 or file.read(22) != b"age-encryption.org/v1\n":
        raise ValueError
    file.seek(0)
    digest = _pump(file, limit=length)
    Ed25519PublicKey.from_public_bytes(public).verify(
        file.read(64), _TAG + bytes.fromhex(digest)
    )
    file.seek(0)
    return length


def create(
    root: Path,
    project: str,
    compose: list[str],
    directory: Path,
    recipient: str,
    signing: Ed25519PrivateKey,
) -> Path:
    if not re.fullmatch(r"age1[a-z0-9]{58}", recipient):
        raise ValueError
    if shutil.disk_usage(directory).free < 128 * _CHUNK:
        raise OSError
    with tempfile.NamedTemporaryFile(
        dir=directory, prefix=".partial-", delete_on_close=False
    ) as file:
        with subprocess.Popen(
            ["age", "-r", recipient],
            stdin=subprocess.PIPE,
            stdout=file,
            stderr=subprocess.DEVNULL,
        ) as age:
            assert age.stdin is not None
            try:
                _pack(age.stdin, root, project, compose)
                age.stdin.close()
                if age.wait(60):
                    raise RuntimeError
            finally:
                if age.poll() is None:
                    age.kill()
        file.seek(0)
        digest = _pump(cast(IO[bytes], file))
        file.write(signing.sign(_TAG + bytes.fromhex(digest)))
        file.flush()
        os.fsync(file.fileno())
        verify(cast(IO[bytes], file), signing.public_key().public_bytes_raw())
        dest = directory / f"{time.time_ns()}-{digest[:16]}.stb"
        os.link(file.name, dest)
    return dest


def _unpack(file: IO[bytes], destination: Path) -> None:
    with ZipFile(file) as archive:
        names = {"source.tar.gz", "settings.json", "store.dump", "manifest.json"}
        if "owner.bin" in archive.namelist():
            names.add("owner.bin")
        if (
            set(archive.namelist()) != names
            or len(archive.namelist()) != len(names)
            or any(i.compress_type != ZIP_STORED for i in archive.infolist())
            or archive.getinfo("manifest.json").file_size > 8192
        ):
            raise ValueError
        manifest = json.loads(archive.read("manifest.json"))
        if (
            manifest["format"] != 1
            or manifest["schema"] != _SCHEMA
            or manifest["postgres"] != _DB_IMAGE
            or not re.fullmatch("[a-f0-9]{40}", manifest["commit"])
            or set(manifest["sha256"]) != names - {"manifest.json"}
        ):
            raise ValueError
        for name in names:
            with archive.open(name) as entry, (destination / name).open("xb") as output:
                os.fchmod(output.fileno(), 0o600)
                checksum = _pump(entry, output)
                if name != "manifest.json" and checksum != manifest["sha256"][name]:
                    raise ValueError
    # کد ورودی نه اجرا و نه از حالت فشرده خارج می‌شود.
    with tarfile.open(destination / "source.tar.gz", "r:gz") as source:
        for required in (
            "uv.lock",
            "Dockerfile",
            "compose.yaml",
            "app/bot/__main__.py",
        ):
            if not source.getmember(required).isfile():
                raise ValueError


def decrypt(
    bundle: IO[bytes], public: bytes, identity: Path, destination: Path
) -> None:
    length = verify(bundle, public)
    if (
        identity.is_symlink()
        or not identity.is_file()
        or identity.stat().st_mode & 0o077
    ):
        raise ValueError
    with tempfile.TemporaryFile(dir=destination) as clear:
        with subprocess.Popen(
            ["age", "-d", "-i", str(identity)],
            stdin=subprocess.PIPE,
            stdout=clear,
            stderr=subprocess.DEVNULL,
        ) as age:
            assert age.stdin is not None
            try:
                _pump(bundle, age.stdin, length)
                age.stdin.close()
                if age.wait(60):
                    raise ValueError
            finally:
                if age.poll() is None:
                    age.kill()
        clear.seek(0)
        _unpack(clear, destination)


@contextmanager
def _isolated() -> Iterator[list[str]]:
    """پایگاه موقت بدون شبکه یا bind mount. شناسه فقط از docker run گرفته می‌شود."""
    docker = ["/usr/bin/docker"]
    identifier = (
        command(
            [
                *docker,
                "run",
                "--pull=never",
                "--network=none",
                "--log-driver=none",
                "--memory=768m",
                "--cpus=1",
                "--rm",
                "-d",
                "-e",
                "POSTGRES_DB=shop",
                "-e",
                "POSTGRES_HOST_AUTH_METHOD=trust",
                _DB_IMAGE,
            ]
        )
        .decode()
        .strip()
    )
    if not re.fullmatch("[0-9a-f]{64}", identifier):
        raise RuntimeError
    prefix = [*docker, "exec", "-i", "-u", "postgres", identifier]
    try:
        for _ in range(60):
            try:
                # منتظر نمونهٔ نهایی باش. در مرحلهٔ init فقط سوکت محلی باز است.
                command(
                    [
                        *prefix,
                        "pg_isready",
                        "-U",
                        "postgres",
                        "-d",
                        "shop",
                        "-h",
                        "127.0.0.1",
                    ]
                )
                break
            except subprocess.CalledProcessError:
                time.sleep(1)
        else:
            raise TimeoutError
        command(
            [
                *prefix,
                "psql",
                "-Xq",
                "-v",
                "ON_ERROR_STOP=1",
                "-U",
                "postgres",
                "-d",
                "shop",
            ],
            b"CREATE ROLE shop LOGIN; ALTER DATABASE shop OWNER TO shop;",
        )
        yield prefix
    finally:
        command([*docker, "rm", "-f", "-v", identifier])


def _financial_digest(prefix: list[str]) -> str:
    """اثر مرتب ردیف‌های مقصد با همان طرح و زمان UTC، بدون خروج مقادیر شخصی."""
    tables = (
        "sales_control",
        "journal",
        "deposits",
        "payments",
        "orders",
        "order_results",
        "order_events",
        "fragment_sales",
        "fragment_intents",
        "fragment_audit",
        "ton_stock",
        "ton_incoming",
    )
    parts = " UNION ALL ".join(
        f"SELECT '{name}' AS kind, sha256(convert_to(to_jsonb(t)::text, 'UTF8')) AS h FROM shop.{name} t"
        for name in tables
    )
    with open(os.devnull, "wb") as sink:
        return _stream(
            [
                *prefix,
                "psql",
                "-XqAt",
                "-U",
                "shop",
                "-d",
                "shop",
                "-v",
                "ON_ERROR_STOP=1",
                "-c",
                "SET TIME ZONE 'UTC'; SELECT kind, encode(h,'hex') FROM ("
                + parts
                + ') x ORDER BY kind COLLATE "C", h',
            ],
            sink,
        )


def _rebuild(directory: Path, prefix: list[str], export: bool) -> int:
    raw = directory / "store.dump"
    if _query(prefix, "SELECT to_regnamespace('shop') IS NULL") != "t":
        raise ValueError
    with raw.open("rb") as src:
        subprocess.run(
            [
                *prefix,
                "pg_restore",
                "--single-transaction",
                "--no-owner",
                "--no-acl",
                "-U",
                "shop",
                "-d",
                "shop",
            ],
            stdin=src,
            check=True,
            timeout=1800,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    raw.unlink()
    if _query(prefix, _CHECK) != _SCHEMA or _query(prefix, _QUARANTINE) != "t":
        raise ValueError
    pending = int(_query(prefix, _RECONCILE))
    if export:
        with (directory / "ledger.sha256").open("x") as record:
            record.write(_financial_digest(prefix))
        with (directory / "issued.sha256").open("xb") as marks:
            os.fchmod(marks.fileno(), 0o600)
            _stream(
                [
                    *prefix,
                    "psql",
                    "-XqAt",
                    "-U",
                    "shop",
                    "-d",
                    "shop",
                    "-v",
                    "ON_ERROR_STOP=1",
                    "-c",
                    _ISSUED,
                ],
                marks,
            )
        with (directory / "quarantined.dump").open("xb") as out:
            os.fchmod(out.fileno(), 0o600)
            _stream(_dump(prefix), out)
    return pending


@contextmanager
def _source(staging: Path) -> Iterator[IO[bytes]]:
    single, parts = staging / "input.stb", staging / "parts"
    if single.is_file() and not single.is_symlink() and not parts.exists():
        with single.open("rb") as file:
            yield file
        return
    if single.exists() or parts.is_symlink() or not parts.is_dir():
        raise ValueError
    paths = sorted(parts.iterdir())
    if not paths:
        raise ValueError
    bundle = paths[0].name.split(".stb.")[0]
    if not re.fullmatch("[0-9]{19}-[a-f0-9]{16}", bundle):
        raise ValueError
    with tempfile.TemporaryFile(dir=staging) as assembled:
        for index, path in enumerate(paths, start=1):
            prefix = f"{bundle}.stb.{index:06d}-of-{len(paths):06d}."
            if (
                path.is_symlink()
                or not path.is_file()
                or not path.name.startswith(prefix)
                or not 0 < path.stat().st_size <= 19_000_000
            ):
                raise ValueError
            with path.open("rb") as part:
                if path.name != prefix + _pump(part, assembled):
                    raise ValueError
        assembled.seek(0)
        yield assembled


def recover(staging: Path, *, export: bool = False) -> int:
    """فقط روی میزبان جدا. بازسازی به صورت پیش‌فرض تمرین بدون خروجی ماندگار است."""
    if (
        staging.is_symlink()
        or staging.stat().st_mode & 0o077
        or staging.stat().st_uid != os.geteuid()
    ):
        raise PermissionError
    anchor = staging / "signing.pub"
    if anchor.is_symlink() or not anchor.is_file() or anchor.stat().st_size != 32:
        raise ValueError
    public = anchor.read_bytes()
    with tempfile.TemporaryDirectory(dir=staging) as tmp:
        directory = Path(tmp)
        with _source(staging) as file:
            decrypt(file, public, staging / "age.key", directory)
        with _isolated() as db:
            pending = _rebuild(directory, db, export)
        if export:
            target = staging / "verified"
            if target.exists():
                raise FileExistsError
            directory.rename(target)
    return pending
