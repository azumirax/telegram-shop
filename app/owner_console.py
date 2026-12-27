"""ثبت یا لغو نخستین دستگاه فقط از ترمینال خصوصی. هیچ مقداری وارد آرگومان نمی‌شود."""

import asyncio
import fcntl
import getpass
import os
import secrets
import sys
import tempfile
import warnings
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from redis.asyncio import Redis

from app.config import Settings
from app.owner_device import DeviceRecord, DeviceStore, Exchange


@contextmanager
def _exclusive(directory: Path) -> Iterator[None]:
    fd = os.open(directory, os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW)
    try:
        info = os.fstat(fd)
        if info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise PermissionError
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
        os.fsync(fd)
    finally:
        os.close(fd)


def _write(store: DeviceStore, keys: str = "") -> None:
    record = DeviceRecord(generation=secrets.token_hex(32), keys=keys)
    with tempfile.NamedTemporaryFile(dir=store.path.parent, delete=False) as f:
        f.write(store.seal(record))
        f.flush()
        os.fsync(f.fileno())
    os.replace(f.name, store.path)
    if not secrets.compare_digest(
        store.current()._device_generation, record.generation
    ):
        raise OSError


def _hidden(prompt: str) -> str:
    if not (sys.stdin.isatty() and sys.stderr.isatty()):
        raise PermissionError
    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)
        return getpass.getpass(prompt)


async def _activate(settings: Settings, digits: str) -> str:
    if len(digits) != 12 or not digits.isdecimal():
        raise ValueError
    code = "".join(str(int(x)) for x in digits)
    async with Redis(
        host="redis",
        password=settings.redis_password.get_secret_value(),
        socket_timeout=settings.timeout,
        socket_connect_timeout=settings.timeout,
    ) as cache:
        return await Exchange(settings, cache).approve(code)


def run(store: DeviceStore, action: str) -> str:
    if action == "status":
        if store.current().owner_passkeys.get_secret_value():
            return "کلید مالک فعاله."
        return "کلید فعالی ندارین."
    with _exclusive(store.path.parent):
        if action == "init" and not any(store.path.parent.iterdir()):
            _write(store)
            return "محل ثبت خصوصی آماده شد."
        settings = store.current()
        if action == "activate" and not settings.owner_passkeys.get_secret_value():
            code = _hidden(
                "فقط کد ۱۲ رقمی روی دستگاه خودتون رو وارد کنین. ورودی نمایش داده نمی‌شه. "
            )
            keys = asyncio.run(_activate(settings, code))
            _write(store, keys)
            return "کلید ثبت شد. دوباره وارد پنل بشین و کلید رو امتحان کنین."
        if action == "revoke":
            if (
                _hidden(
                    "برای لغو کلید، نشست‌های مالک و درخواست باز، عبارت REVOKE رو وارد کنین. "
                )
                != "REVOKE"
            ):
                raise ValueError
            _write(store)
            return "کلید و نشست‌های قبلی باطل شدن. برای ثبت دوباره از دستگاه مطمئن استفاده کنین."
    raise ValueError


def main() -> None:
    try:
        if len(sys.argv) != 2:
            raise ValueError
        result = run(
            DeviceStore(Settings(), Path("/run/shop-device-admin")), sys.argv[1]
        )
    except (Exception, KeyboardInterrupt):  # noqa: BLE001 - هر خطای کنسول باید بدون داده خصوصی بسته شود.
        raise SystemExit(
            "درخواست تایید نشد. وضعیت ثبت و مهلت درخواست رو بررسی کنین."
        ) from None
    print(result)


if __name__ == "__main__":
    main()
