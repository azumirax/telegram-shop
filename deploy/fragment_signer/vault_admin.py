"""راه‌انداز محلی خزانه با اعتبارنامه رمز‌شده و پایانه اختصاصی systemd."""

import getpass
import os
import re
import resource
import secrets
import stat
import subprocess
import sys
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


def command(action: str, config: Path, state: str) -> list[str]:
    if action not in ("check", "enroll", "revoke"):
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
