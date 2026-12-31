"""راه‌انداز محلی خزانه با اعتبارنامه رمز‌شده و پایانه اختصاصی systemd."""

import fcntl
import getpass
import os
import re
import resource
import secrets
import stat
import subprocess
import sys
import termios
import warnings
from pathlib import Path

HOME = Path("/opt/starino-fragment-vault")
CONFIG = Path("/etc/starino-fragment-signer")
STATE = "starino-fragment-signer"
UNIT = "starino-purchase-vault"
_CREDENTIALS = ("purchase.address", "purchase.key")


def _private(directory: Path) -> None:
    info = directory.lstat()
    if (
        not stat.S_ISDIR(info.st_mode)
        or info.st_uid
        or stat.S_IMODE(info.st_mode) != 0o700
    ):
        raise PermissionError


def configure(directory: Path, address: bytes) -> None:
    if not re.fullmatch(rb"0:[a-f0-9]{64}", address) or not any(
        bytes.fromhex(address[2:].decode())
    ):
        raise ValueError
    directory.mkdir(mode=0o700, exist_ok=False)
    _private(directory)
    for name, value in zip(
        _CREDENTIALS, (address, secrets.token_bytes(32)), strict=True
    ):
        with (directory / name).open("xb") as output:
            subprocess.run(
                [
                    "/usr/bin/systemd-creds",
                    "encrypt",
                    "--with-key=host",
                    "--name=" + name,
                    "-",
                    "-",
                ],
                input=value,
                stdout=output,
                stderr=subprocess.DEVNULL,
                check=True,
                timeout=15,
            )
            output.flush()
            os.fsync(output.fileno())
            os.fchmod(output.fileno(), 0o400)
    fd = os.open(directory, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _input_path(state: str) -> Path:
    if state != STATE and not re.fullmatch("starino-rehearsal-[a-f0-9]{12}", state):
        raise PermissionError
    return Path("/run") / (state + "-input") / "words.txt"


def _system(*args: str) -> bytes:
    return subprocess.run(
        args,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        timeout=15,
        check=True,
    ).stdout


def prepare_file(state: str) -> None:
    path = _input_path(state)
    if (
        os.path.lexists(path.parent)
        or _system("/usr/bin/findmnt", "-n", "-o", "FSTYPE", "-T", "/run").strip()
        != b"tmpfs"
    ):
        raise PermissionError
    # systemd خود پوشه را در پایان مهلت یا توقف خدمت پاک می‌کند.
    _system(
        "/usr/bin/systemd-run",
        "--quiet",
        "--collect",
        "--service-type=exec",
        "--unit=" + path.parent.name,
        "--property=RuntimeDirectory=" + path.parent.name,
        "--property=RuntimeDirectoryMode=0700",
        "--property=RuntimeDirectoryPreserve=no",
        "--property=NoNewPrivileges=yes",
        "--property=PrivateNetwork=yes",
        "--property=LimitCORE=0",
        "--property=StandardOutput=null",
        "--property=StandardError=null",
        "/usr/bin/sleep",
        "1800",
    )
    _private(path.parent)
    os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_WRONLY, 0o600))


def _fill(fd: int) -> None:
    old = termios.tcgetattr(0)
    hidden = old.copy()
    hidden[3] |= termios.ICANON
    hidden[3] &= ~(termios.ECHO | termios.ECHONL)
    try:
        termios.tcsetattr(0, termios.TCSAFLUSH, hidden)
        if termios.tcgetattr(0)[3] & (termios.ECHO | termios.ECHONL):
            raise PermissionError
        print("Private words.txt | Hidden input | One or more lines", flush=True)
        print(
            "Finish with Enter then Ctrl+D on an empty line. Ctrl+C cancels.",
            flush=True,
        )
        size = 0
        while block := os.read(0, 4097):
            size += len(block)
            if size <= 4096 and os.write(fd, block) != len(block):
                raise ValueError
        if size > 4096:
            raise ValueError
    finally:
        termios.tcsetattr(0, termios.TCSAFLUSH, old)


def import_file(config: Path, state: str) -> int:
    path = _input_path(state)
    if not os.path.lexists(path.parent):
        prepare_file(state)
    _private(path.parent)
    directory = path.parent.lstat()
    _system("/usr/bin/systemctl", "is-active", "--quiet", path.parent.name + ".service")
    with os.fdopen(
        os.open(path, os.O_WRONLY | os.O_NONBLOCK | os.O_NOFOLLOW), "wb"
    ) as file:
        fd = file.fileno()
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            info = os.fstat(fd)
            if not (
                stat.S_ISREG(info.st_mode)
                and info.st_uid == 0
                and info.st_nlink == 1
                and stat.S_IMODE(info.st_mode) == 0o600
            ):
                raise PermissionError
            private = Path("/var/lib/private") / state
            if os.path.lexists(private) and os.listdir(private):
                raise PermissionError
            if not info.st_size:
                _fill(fd)
            if not 0 < os.fstat(fd).st_size <= 4096 or not os.path.samestat(
                info, path.lstat()
            ):
                raise PermissionError
            return subprocess.run(
                command("enroll-file", config, state), check=False
            ).returncode
        finally:
            if os.path.lexists(path.parent):
                if not os.path.samestat(directory, path.parent.lstat()):
                    raise PermissionError
                _system("/usr/bin/systemctl", "stop", path.parent.name + ".service")
                if os.path.lexists(path.parent):
                    raise PermissionError
            print("input_file_removed", flush=True)


def command(action: str, config: Path, state: str) -> list[str]:
    if action not in ("check", "enroll", "enroll-file", "revoke"):
        raise PermissionError
    settings = [
        "DynamicUser=yes",
        "User=" + state,
        "StateDirectory=" + state,
        "StateDirectoryMode=0700",
        "UMask=0077",
        "LimitCORE=0",
        "NoNewPrivileges=yes",
        "PrivateNetwork=yes",
        "RestrictAddressFamilies=AF_UNIX",
        "IPAddressDeny=any",
        "PrivateTmp=yes",
        "ProtectHome=yes",
        "ProtectSystem=strict",
        "PrivateDevices=yes",
        "ProtectProc=invisible",
        "CapabilityBoundingSet=",
        "RestrictSUIDSGID=yes",
        "ProtectKernelTunables=yes",
        "ProtectControlGroups=yes",
        "InaccessiblePaths=-/var/lib/starino-fragment -/run/starino-fragment -/etc/credstore.encrypted",
        "MemoryMax=192M",
        "MemorySwapMax=0",
        "CPUQuota=60%",
        "TasksMax=12",
        "RuntimeMaxSec=300",
    ]
    if action != "revoke":
        _private(config)
        for name in _CREDENTIALS:
            path = config / name
            info = path.lstat()
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_uid
                or info.st_nlink != 1
                or not info.st_size
                or stat.S_IMODE(info.st_mode) != 0o400
            ):
                raise PermissionError
            settings.append(f"LoadCredentialEncrypted={name}:{path}")
    if action == "enroll-file":
        settings.append("LoadCredential=purchase.words:" + str(_input_path(state)))
    return [
        "/usr/bin/systemd-run",
        "--quiet",
        "--pty",
        "--wait",
        "--collect",
        "--unit=" + (UNIT if state == STATE else state),
        *["--property=" + item for item in settings],
        str(HOME / "env/bin/python"),
        "-I",
        "-B",
        "-m",
        "deploy.fragment_signer.key_vault",
        action,
    ]


def main() -> None:
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    os.umask(0o077)
    if (
        os.geteuid()
        or not sys.flags.isolated
        or len(sys.argv) != 2
        or not all(os.isatty(fd) for fd in (0, 1, 2))
        or len({os.fstat(fd).st_rdev for fd in (0, 1, 2)}) != 1
        or os.tcgetpgrp(0) != os.getpgrp()
    ):
        raise PermissionError
    os.environ.clear()
    os.environ.update(PATH="/usr/bin:/bin", LANG="C.UTF-8", TERM="xterm")
    action = sys.argv[1]
    if action == "file":
        raise SystemExit(import_file(CONFIG, STATE))
    if action == "enroll-file":
        raise PermissionError
    if action == "configure":
        if os.path.lexists("/var/lib/" + STATE) or os.path.lexists(
            "/var/lib/private/" + STATE
        ):
            raise PermissionError
        warnings.simplefilter("error", getpass.GetPassWarning)
        address = getpass.getpass("Approved V5R1 purchase address (raw 0: format) > ")
        if address != getpass.getpass("Repeat the independently verified address > "):
            raise PermissionError
        configure(CONFIG, address.encode("ascii"))
        print("vault_configured")
        return
    if (
        action == "revoke"
        and input("Type REVOKE to permanently block this local vault > ") != "REVOKE"
    ):
        raise PermissionError
    args = command(action, CONFIG, STATE)
    os.execv(args[0], args)


if __name__ == "__main__":
    try:
        main()
    except (Exception, KeyboardInterrupt):  # noqa: BLE001 - اطلاعات خصوصی در خطا نیاید
        print("vault_setup_rejected")
        sys.exit(1)
