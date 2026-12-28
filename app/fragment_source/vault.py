"""نشست اختصاصی سرور فرگمنت. هر هویت یک پوشه و یک نویسنده مجزا دارد."""

import asyncio
import json
import os
import re
import secrets
import stat
import sys
import time
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager, suppress
from hashlib import sha256
from pathlib import Path

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

COOKIE_KEYS = frozenset({"stel_ssid", "stel_dt", "stel_token", "stel_ton_token"})
# فقط نویسه‌های مقدار کوکی مجازند. جداکننده‌ها و خط جدید وارد سرآیند نمی‌شوند.
_COOKIE = re.compile(r"[\x21\x23-\x2b\x2d-\x3a\x3c-\x5b\x5d-\x7e]{1,4096}")
_FILE = "session.v1"
_PAUSE = "pause.v1"
_MAX = 20 * 1024
type Session = tuple[dict[str, str], int]


class VaultError(ValueError):
    """فقط علت عمومی و بدون مسیر، داده نشست یا خطای خام."""

    def __init__(self) -> None:
        super().__init__("نشست فرگمنت قابل استفاده نیست.")


def _credential() -> bytes:
    """فقط کلید مستقل خزانه از پرونده خصوصی systemd، بدون ورودی کلید کیف."""
    if sys.platform != "linux":
        raise VaultError
    folder = Path(os.environ.get("CREDENTIALS_DIRECTORY", ""))
    if not folder.is_absolute():
        raise VaultError
    try:
        directory = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            info = os.fstat(directory)
            if (
                info.st_uid not in (0, os.geteuid())
                or stat.S_IMODE(info.st_mode) & 0o077
            ):
                raise VaultError
            fd = os.open(
                "fragment-session.key",
                os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                dir_fd=directory,
            )
        finally:
            os.close(directory)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(fd)
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_uid not in (0, os.geteuid())
                or info.st_nlink != 1
                or stat.S_IMODE(info.st_mode) != 0o400
                or info.st_size != 32
            ):
                raise VaultError
            return stream.read(33)
    except (ValueError, OSError):
        raise VaultError from None


def _validate(cookies: dict[str, str], issued: int, expires: int) -> None:
    if (
        type(issued) is not int
        or type(expires) is not int
        or not 0 < issued < expires < 2**63
        or type(cookies) is not dict
        or cookies.keys() != COOKIE_KEYS
        or any(type(v) is not str or not _COOKIE.fullmatch(v) for v in cookies.values())
    ):
        raise VaultError


def _remove(directory: int) -> None:
    with suppress(FileNotFoundError):
        os.unlink(_FILE, dir_fd=directory)
    os.fsync(directory)


def _replace(directory: int, data: bytes, name: str = _FILE) -> None:
    if sys.platform != "linux":
        raise VaultError
    temp = secrets.token_hex(16)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
    descriptor = os.open(temp, flags, 0o600, dir_fd=directory)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, name, src_dir_fd=directory, dst_dir_fd=directory)
        os.fsync(directory)
    finally:
        with suppress(FileNotFoundError):
            os.unlink(temp, dir_fd=directory)


class Vault:
    """کلید مستقل سرویس و هویت ثابت حساب و کیف از تنظیمات خصوصی تامین می‌شوند."""

    @classmethod
    async def from_service(
        cls, folder: Path, *, telegram_id: int, address: str
    ) -> "Vault":
        if (
            type(telegram_id) is not int
            or telegram_id <= 0
            or not re.fullmatch(r"0:[a-f0-9]{64}", address)
        ):
            raise VaultError
        return cls(
            folder, await asyncio.to_thread(_credential), f"{telegram_id}:{address}"
        )

    def __init__(self, folder: Path, key: bytes, identity: str) -> None:
        if (
            not folder.is_absolute()
            or type(key) is not bytes
            or len(key) != 32
            or not any(key)
            or type(identity) is not str
            or not identity.strip()
        ):
            raise VaultError
        self._folder = folder
        self._cipher = AESGCM(key)
        self._context = b"starino:fragment.com:session:v1:" + identity.encode()
        self._lock = asyncio.Lock()

    def _run[T](self, action: Callable[[int], T]) -> T:
        if sys.platform != "linux":
            raise VaultError
        try:
            fd = os.open(self._folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                info = os.fstat(fd)
                if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o700:
                    raise VaultError
                return action(fd)
            finally:
                os.close(fd)
        except (OSError, InvalidTag, ValueError, TypeError, RecursionError):
            # خطای خام ممکن است شامل مسیر خصوصی یا بخشی از محتوای فایل باشد.
            raise VaultError from None

    async def _exclusive[T](self, action: Callable[[int], T]) -> T:
        async with self._lock:
            task = asyncio.create_task(asyncio.to_thread(self._run, action))
            try:
                return await asyncio.shield(task)
            except asyncio.CancelledError:
                # لغو فراخوانی، نوشتن روی دیسک را قطع نمی‌کند. ابطال بعدی باید آخر بماند.
                await task
                raise

    @asynccontextmanager
    async def writer(self) -> AsyncIterator[None]:
        """در کل عمر سرویس فقط یک فرایند می‌تواند از پوشه هویت استفاده کند."""
        handles: list[int] = []

        def acquire(directory: int) -> None:
            if sys.platform != "linux":
                raise VaultError
            import fcntl

            fcntl.flock(directory, fcntl.LOCK_EX | fcntl.LOCK_NB)
            handles.append(os.dup(directory))

        try:
            await self._exclusive(acquire)
            yield
        finally:
            for handle in handles:
                os.close(handle)

    def _seal(self, cookies: dict[str, str], expires: int) -> bytes:
        now = int(time.time())
        _validate(cookies, now, expires)
        raw = json.dumps([cookies, now, expires]).encode()
        nonce = secrets.token_bytes(12)
        return nonce + self._cipher.encrypt(nonce, raw, self._context)

    def _open(self, data: bytes) -> Session | None:
        if not 28 < len(data) <= _MAX:
            raise VaultError
        raw = self._cipher.decrypt(data[:12], data[12:], self._context)
        cookies, issued, expires = json.loads(raw)
        _validate(cookies, issued, expires)
        return (cookies, expires) if issued <= time.time() < expires else None

    @staticmethod
    def _read_file(directory: int, name: str) -> bytes | None:
        if sys.platform != "linux":
            raise VaultError
        try:
            flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
            descriptor = os.open(name, flags, dir_fd=directory)
        except FileNotFoundError:
            return None
        with os.fdopen(descriptor, "rb") as stream:
            info = os.fstat(descriptor)
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_uid != os.geteuid()
                or info.st_nlink != 1
                or stat.S_IMODE(info.st_mode) != 0o600
            ):
                raise VaultError
            return stream.read(_MAX + 1)

    def _read(self, directory: int) -> Session | None:
        raw = self._read_file(directory, _FILE)
        if raw is None:
            return None
        session = self._open(raw)
        if session is None:
            _remove(directory)
        return session

    async def save(self, cookies: dict[str, str], expires_at: int) -> None:
        if type(cookies) is not dict:
            raise VaultError
        snapshot = cookies.copy()
        await self._exclusive(lambda fd: _replace(fd, self._seal(snapshot, expires_at)))

    async def load(self) -> Session | None:
        """وجود نشست سالم به تنهایی مجوز ازسرگیری خرید نیست."""
        return await self._exclusive(self._read)

    def _paused(self, directory: int) -> bool:
        raw = self._read_file(directory, _PAUSE)
        if raw is None:
            return False
        if not 28 < len(raw) < 128:
            raise VaultError
        deadline = int(
            self._cipher.decrypt(raw[:12], raw[12:], self._context + b":pause")
        )
        return deadline == 0 or time.time() < deadline

    async def paused(self) -> bool:
        return await self._exclusive(self._paused)

    async def consume(self, challenge: str) -> None:
        """رزرو پایدار چالش پیش از درخواست اثبات. حتی پاسخ گم‌شده قابل تکرار نیست."""
        name = "used-" + sha256(self._context + challenge.encode()).hexdigest()

        def claim(directory: int) -> None:
            descriptor = os.open(
                name, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600, dir_fd=directory
            )
            os.close(descriptor)
            os.fsync(directory)

        await self._exclusive(claim)

    async def pause(self, until: int) -> None:
        """صفر برای منع دسترسی تا رفع دستی علت. ورود یا حذف نشست آن را رفع نمی‌کند."""
        if type(until) is not int or until < 0:
            raise VaultError
        nonce = secrets.token_bytes(12)
        raw = nonce + self._cipher.encrypt(
            nonce, str(until).encode(), self._context + b":pause"
        )
        await self._exclusive(lambda fd: _replace(fd, raw, _PAUSE))

    async def revoke(self) -> None:
        """ابطال محلی. لغو اعتبار نزد ارائه‌دهنده جداگانه انجام می‌شود."""
        await self._exclusive(_remove)
