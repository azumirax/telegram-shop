"""ثبت مستقل و آفلاین کیف خرید در لینوکس. بدون امکان استخراج، امضا یا ارسال."""

import errno
import fcntl
import os
import re
import resource
import stat
import struct
import sys
import termios
from collections.abc import Iterator
from contextlib import contextmanager
from enum import StrEnum
from pathlib import Path

from nacl.secret import Aead
from nacl.signing import SigningKey
from ton_core import (
    CONTRACT_CODES,
    ContractVersion,
    NetworkGlobalID,
    PublicKey,
    StateInit,
    WalletV5Data,
    WalletV5SubwalletID,
    mnemonic_to_private_key,
    to_cell,
    ton_mnemonic_is_valid,
)

from . import _CODE, Stop

_STATE = Path("/var/lib/starino-fragment-signer")
_FILE = "purchase.v1"
_REVOKED = "revoked.v1"
_LENGTH = 32 + Aead.NONCE_SIZE + Aead.MACBYTES


class _Reason(StrEnum):
    TERMINAL = "terminal"
    FORMAT = "input_format"
    COUNT = "word_count"
    INVALID = "ton_phrase"
    MISMATCH = "wallet_mismatch"
    STORAGE = "storage"
    VERIFY = "verify_saved"


class _EnrollmentStop(Stop):
    def __init__(self, reason: _Reason) -> None:
        self.reason = reason
        super().__init__("vault_rejected")


def _require(condition: bool) -> None:
    if not condition:
        raise Stop("vault_rejected")


def _service_acl(fd: int, info: os.stat_result, *, directory: bool) -> bool:
    # در برخی نسخه‌های systemd بیت گروه فقط ماسک ACL است. فقط یک UID مجاز است.
    perm = 5 if directory else 4
    mode = 0o550 if directory else 0o440
    if info.st_uid != 0 or stat.S_IMODE(info.st_mode) != mode:
        return False
    try:
        acl = os.getxattr(fd, "system.posix_acl_access")
    except OSError as exc:
        if exc.errno in (errno.ENODATA, errno.ENOTSUP):
            return False
        raise
    undefined = 0xFFFFFFFF
    expected = (
        (0x01, perm, undefined),  # مالک
        (0x02, perm, os.geteuid()),  # کاربر سرویس
        (0x04, 0, undefined),  # گروه
        (0x10, perm, undefined),  # ماسک
        (0x20, 0, undefined),  # دیگران
    )
    return acl[:4] == struct.pack("<I", 2) and acl[4:] == b"".join(
        struct.pack("<HHI", *entry) for entry in expected
    )


@contextmanager
def _open_dir(path: Path, *, credentials: bool = False) -> Iterator[int]:
    _require(path.is_absolute())
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        info = os.fstat(fd)
        mode = stat.S_IMODE(info.st_mode)
        if credentials:
            _require(
                (info.st_uid in (0, os.geteuid()) and mode in (0o500, 0o700))
                or _service_acl(fd, info, directory=True)
            )
        else:
            _require(info.st_uid == os.geteuid() and mode == 0o700)
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield fd
    finally:
        os.close(fd)


def _read(fd: int, name: str, length: int) -> bytes:
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    with os.fdopen(os.open(name, flags, dir_fd=fd), "rb") as file:
        info = os.fstat(file.fileno())
        _require(
            stat.S_ISREG(info.st_mode)
            and info.st_uid in (0, os.geteuid())
            and info.st_nlink == 1
            and (
                stat.S_IMODE(info.st_mode) == 0o400
                or (
                    name != _FILE and _service_acl(file.fileno(), info, directory=False)
                )
            )
            and info.st_size == length
        )
        payload = file.read(length + 1)
        _require(len(payload) == length)
        return payload


def _publish(fd: int, name: str, payload: bytes) -> None:
    # قطع حین نوشتن به حالت بسته می‌انجامد. هیچ فایل موجودی جایگزین نمی‌شود.
    pending = name + ".pending"
    flags = os.O_WRONLY | os.O_NOFOLLOW | os.O_CREAT | os.O_EXCL
    with os.fdopen(os.open(pending, flags, 0o400, dir_fd=fd), "wb") as file:
        file.write(payload)
        file.flush()
        os.fsync(file.fileno())
    os.link(pending, name, src_dir_fd=fd, dst_dir_fd=fd, follow_symlinks=False)
    os.unlink(pending, dir_fd=fd)
    os.fsync(fd)


def _prompt() -> list[str]:
    # از ورودی جایگزین با نمایش متن یا دریافت اطلاعات از لوله استفاده نمی‌شود.
    old = termios.tcgetattr(0)
    hidden = old.copy()
    hidden[3] |= termios.ICANON
    hidden[3] &= ~(termios.ECHO | termios.ECHONL)
    try:
        termios.tcsetattr(0, termios.TCSAFLUSH, hidden)
        _require(not termios.tcgetattr(0)[3] & termios.ECHO)
        print("Enter the purchase wallet's 24 TON words on one hidden line", flush=True)
        line = os.read(0, 512)
        if not line.endswith(b"\n") or len(line) >= 512 or not line.isascii():
            raise _EnrollmentStop(_Reason.FORMAT)
        return line.decode("ascii").split()
    finally:
        termios.tcsetattr(0, termios.TCSAFLUSH, old)


def _match(seed: bytes, approved: bytes) -> None:
    # تنها کلید عمومی برای بازسازی حالت اولیه کیف به مدل قرارداد داده می‌شود.
    _require(len(seed) == 32)
    public = PublicKey(bytes(SigningKey(seed).verify_key))
    code = to_cell(CONTRACT_CODES[ContractVersion.WalletV5R1])
    _require(code.hash.hex() == _CODE)
    subwallet = WalletV5SubwalletID(network=NetworkGlobalID.MAINNET)
    initial = StateInit(code=code, data=WalletV5Data(public, subwallet).serialize())
    if initial.serialize().hash != approved:
        raise _EnrollmentStop(_Reason.MISMATCH)


def _file_words(payload: bytes) -> list[str]:
    """فقط یکدست‌سازی قالب. شماره‌ها باید از قبل به ترتیب باشند."""
    if not 0 < len(payload) <= 4096:
        raise _EnrollmentStop(_Reason.FORMAT)
    try:
        text = payload.decode("utf-8-sig")
    except UnicodeError:
        raise _EnrollmentStop(_Reason.FORMAT) from None
    text = re.sub(r"[\s,،;؛\u200e\u200f]+", " ", text).strip()
    words: list[str] = []
    position = 0
    numbered = bool(re.match(r"\d", text))
    for entry in re.finditer(r"(?:(\d{1,2})(?:[.):\-] *| +))?([a-zA-Z]+)(?: |$)", text):
        if entry.start() != position:
            raise _EnrollmentStop(_Reason.FORMAT)
        index, word = entry.groups()
        if (index is not None) != numbered or (index and int(index) != len(words) + 1):
            raise _EnrollmentStop(_Reason.FORMAT)
        words.append(word.lower())
        position = entry.end()
    if position != len(text):
        raise _EnrollmentStop(_Reason.FORMAT)
    return words


def _enroll(
    fd: int,
    cipher: Aead,
    context: bytes,
    approved: bytes,
    *,
    source: Path | None = None,
) -> None:
    _require(not os.listdir(fd))
    if source is None:
        try:
            words = _prompt()
        except (OSError, termios.error, ValueError):
            raise _EnrollmentStop(_Reason.TERMINAL) from None
    else:
        with _open_dir(source, credentials=True) as creds:
            size = os.stat(
                "purchase.words", dir_fd=creds, follow_symlinks=False
            ).st_size
            _require(0 < size <= 4096)
            words = _file_words(_read(creds, "purchase.words", size))
    if len(words) != 24:
        raise _EnrollmentStop(_Reason.COUNT)
    if any(not re.fullmatch("[a-z]+", word) for word in words):
        raise _EnrollmentStop(_Reason.FORMAT)
    if not ton_mnemonic_is_valid(words):
        raise _EnrollmentStop(_Reason.INVALID)
    seed = mnemonic_to_private_key(words)[1][:32]
    _match(seed, approved)
    try:
        _publish(fd, _FILE, bytes(cipher.encrypt(seed, aad=context)))
    except OSError:
        raise _EnrollmentStop(_Reason.STORAGE) from None


def _credentials(credentials: Path) -> tuple[Aead, bytes, bytes]:
    with _open_dir(credentials, credentials=True) as creds:
        key = _read(creds, "purchase.key", Aead.KEY_SIZE)
        address = _read(creds, "purchase.address", 66)
    _require(any(key) and bool(re.fullmatch(rb"0:[a-f0-9]{64}", address)))
    approved = bytes.fromhex(address[2:].decode("ascii"))
    _require(any(approved))
    return Aead(key), b"starino:fragment:purchase:v1:v5r1:-239:" + address, approved


def _run(action: str, state: Path, credentials: Path) -> None:
    with _open_dir(state) as fd:
        files = set(os.listdir(fd))
        if action == "revoke":
            # ابطال حتی هنگام خرابی کلید یا مخزن ممکن است. نشانگر حذف نمی‌شود.
            if _REVOKED not in files:
                _publish(fd, _REVOKED, b"")
            return
        enrolling = action in ("enroll", "enroll-file")
        _require((enrolling or action == "check") and files <= {_FILE})
        cipher, context, approved = _credentials(credentials)
        if enrolling:
            _enroll(
                fd,
                cipher,
                context,
                approved,
                source=credentials if action == "enroll-file" else None,
            )
        try:
            _match(cipher.decrypt(_read(fd, _FILE, _LENGTH), aad=context), approved)
        except Exception:
            if enrolling:
                raise _EnrollmentStop(_Reason.VERIFY) from None
            raise


def _private_console() -> None:
    _require(os.geteuid() != 0 and sys.platform == "linux")
    _require(all(os.isatty(fd) for fd in (0, 1, 2)))
    _require(len({os.fstat(fd).st_rdev for fd in (0, 1, 2)}) == 1)
    _require(os.tcgetpgrp(0) == os.getpgrp())
    os.umask(0o077)
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))


def _systemd_state(state: Path) -> Path:
    # فقط پیوند مدیریت‌شده DynamicUser در والد مدیریتی پذیرفته می‌شود.
    if not state.is_symlink():
        return state
    private = Path("/var/lib/private") / state.name
    _require(state.parent == Path("/var/lib") and state.lstat().st_uid == 0)
    _require(os.readlink(state) in {str(private), f"private/{state.name}"})
    for parent in (state.parent, private.parent):
        info = parent.lstat()
        _require(
            stat.S_ISDIR(info.st_mode) and info.st_uid == 0 and not info.st_mode & 0o022
        )
    return private


def main() -> int:
    try:
        _require(len(sys.argv) == 2)
        _private_console()
        action = sys.argv[1]
        state = Path(os.environ.get("STATE_DIRECTORY", str(_STATE)))
        _require(
            state == _STATE
            or bool(
                re.fullmatch(r"/var/lib/starino-rehearsal-[a-f0-9]{12}", str(state))
            )
        )
        _run(
            action,
            _systemd_state(state),
            Path(os.environ.get("CREDENTIALS_DIRECTORY", "")),
        )
    except _EnrollmentStop as exc:
        # تنها کدهای ثابت روی پایانهٔ خصوصی، بدون نمایش محتوا یا شمار کلمات واردشده
        print("vault_rejected", exc.reason.value)
        return 1
    except (Exception, KeyboardInterrupt):  # noqa: BLE001
        # متن استثنا، حتی هنگام خطای کتابخانه یا ورودی نامعتبر، محرمانه است.
        print("vault_rejected")
        return 1
    print("vault_revoked" if action == "revoke" else "wallet_match")
    return 0


if __name__ == "__main__":
    sys.exit(main())
