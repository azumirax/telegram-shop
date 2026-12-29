"""تمرین مسیر کامل فقط با کیف موقت بی‌ارزش و سرویس جدا روی میزبان آزمون."""

import os
import pty
import resource
import secrets
import select
import shutil
import signal
import stat
import sys
import time
from pathlib import Path
from tempfile import TemporaryDirectory

from ton_core import NetworkGlobalID, ton_mnemonic_new
from tonutils.contracts.wallet import WalletV5R1

from .check_device import host_exercise
from .vault_admin import command, configure


class PublicNetwork:
    network = NetworkGlobalID.MAINNET


def attempt(args: list[str], expected: bytes, words: bytes | None = None) -> None:
    pid, fd = pty.fork()
    if not pid:
        os.execv(args[0], args)
    output = b""
    end = time.monotonic() + 40
    sent = False
    try:
        while time.monotonic() < end:
            if not select.select([fd], [], [], 1)[0]:
                continue
            try:
                block = os.read(fd, 1024)
            except OSError:
                break
            if not block:
                break
            output += block
            if words and not sent and b"one hidden line" in output:
                os.write(fd, words + b"\n")
                sent = True
        else:
            os.kill(pid, signal.SIGKILL)
    finally:
        os.close(fd)
        _, status = os.waitpid(pid, 0)
    if expected not in output or (status == 0) == expected.startswith(
        b"vault_rejected"
    ):
        raise RuntimeError
    if words and (not sent or words in output):
        raise PermissionError


def exercise() -> None:
    os.umask(0o077)
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    if os.geteuid() != 0 or not sys.flags.isolated:
        raise PermissionError
    state = "starino-rehearsal-" + secrets.token_hex(6)
    link = Path("/var/lib") / state
    target = Path("/var/lib/private") / state
    if os.path.lexists(link) or os.path.lexists(target):
        raise PermissionError
    words = ton_mnemonic_new()
    wallet = WalletV5R1.from_mnemonic(PublicNetwork(), words)[0]
    address = wallet.address.to_str(is_user_friendly=False).encode()
    with TemporaryDirectory(dir="/run") as tmp:
        config = Path(tmp) / "secrets"
        configure(config, address)
        phase = "incomplete"
        try:
            attempt(
                command("enroll", config, state),
                b"vault_rejected word_count",
                " ".join(words[:-1]).encode(),
            )
            phase = "enroll"
            attempt(
                command("enroll", config, state),
                b"wallet_match",
                " ".join(words).encode(),
            )
            phase = "check"
            attempt(command("check", config, state), b"wallet_match")
            phase = "device"
            host_exercise(config, state, words)
            phase = "overwrite"
            attempt(command("enroll", config, state), b"vault_rejected")
            phase = "revoke"
            attempt(command("revoke", config, state), b"vault_revoked")
            phase = "revoked"
            attempt(command("check", config, state), b"vault_rejected")
        except Exception:
            print("failed_stage", phase)
            raise
        finally:
            if (
                link.is_symlink()
                and link.resolve() == target
                and stat.S_ISDIR(target.lstat().st_mode)
                and set(os.listdir(target))
                <= {
                    "purchase.v1",
                    "revoked.v1",
                    "purchase.v1.pending",
                    "revoked.v1.pending",
                }
            ):
                link.unlink()
                shutil.rmtree(target)
        if os.path.lexists(link) or os.path.lexists(target):
            raise RuntimeError
    print(
        "isolated_vault_pty_ok encrypted_credentials reopen private_pipe_sdk rejection no_overwrite revoke no_echo cleaned"
    )


if __name__ == "__main__":
    try:
        exercise()
    except Exception:  # noqa: BLE001 - متن استثنا ممکن است شامل داده آزمون باشد
        print("rehearsal_failed")
        sys.exit(1)
