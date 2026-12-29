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
from .vault_admin import _input_path, command, configure, prepare_file


class PublicNetwork:
    network = NetworkGlobalID.MAINNET


def attempt(
    args: list[str],
    expected: bytes,
    words: bytes | None = None,
    *,
    multiline: bool = False,
) -> None:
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
            marker = b"Ctrl+C cancels." if multiline else b"one hidden line"
            if words and not sent and marker in output:
                os.write(fd, words + (b"\n\x04" if multiline else b"\n"))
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
    if multiline and b"input_file_removed" not in output:
        raise RuntimeError
    if words and (
        not sent or words in output or (multiline and words.splitlines()[0] in output)
    ):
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
            phase = "file"
            prepare_file(state)
            path = _input_path(state)
            if path.stat().st_size or stat.S_IMODE(path.stat().st_mode) != 0o600:
                raise PermissionError
            launcher = [
                sys.executable,
                "-I",
                "-B",
                "-c",
                "from pathlib import Path; import sys; from deploy.fragment_signer.vault_admin import import_file; raise SystemExit(import_file(Path(sys.argv[1]),sys.argv[2]))",
                str(config),
                state,
            ]
            attempt(
                launcher, b"vault_rejected word_count", b"1. incomplete", multiline=True
            )
            if os.path.lexists(path.parent):
                raise PermissionError
            phase = "prefilled"
            prepare_file(state)
            path.write_bytes(b"2. incorrect\n1. order\n")
            attempt(launcher, b"vault_rejected input_format", multiline=True)
            if os.path.lexists(path.parent):
                raise PermissionError
            phase = "file_enroll"
            attempt(
                launcher,
                b"wallet_match",
                "\n".join(
                    f"{i}. {word.upper()}" for i, word in enumerate(words, 1)
                ).encode(),
                multiline=True,
            )
            if os.path.lexists(path.parent):
                raise PermissionError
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
        "isolated_vault_pty_ok file_retry numbered_multiline auto_cleanup reopen private_pipe_sdk rejection no_overwrite revoke no_echo cleaned"
    )


if __name__ == "__main__":
    try:
        exercise()
    except Exception:  # noqa: BLE001 - متن استثنا ممکن است شامل داده آزمون باشد
        print("rehearsal_failed")
        sys.exit(1)
