"""Run only on the selected private host, as root from a trusted release."""

import argparse
import json
import os
import pwd
import re
import subprocess
import sys
import tempfile
from pathlib import Path

STATE = Path("/var/lib/starino-ops")
CONFIG = Path("/etc/starino-ops")
LOCAL = Path("/usr/local/sbin")
UNITS = Path("/etc/systemd/system")
PROGRAM = "starino-ops"
TIMER = "starino-backup"


def protect(path: Path, *, private: bool = False) -> None:
    if path.resolve(strict=True) != path:
        raise PermissionError
    for parent in (path, *path.parents):
        stat = parent.stat()
        if stat.st_uid != 0 or stat.st_mode & (
            0o077 if private and parent == path else 0o022
        ):
            raise PermissionError


def check_interpreter(path: Path) -> None:
    # The timer has ProtectHome and PrivateTmp. A working interactive venv
    # can still point to an inaccessible uv-managed interpreter.
    target = path.resolve(strict=True)
    for hidden in ("/root", "/home", "/run/user", "/tmp", "/var/tmp"):
        if target.is_relative_to(hidden):
            raise PermissionError


def validate(root: Path, opts: argparse.Namespace) -> dict[str, object]:
    if os.geteuid() != 0 or not re.fullmatch(r"/opt/[a-zA-Z0-9_./-]+", str(root)):
        raise PermissionError
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,62}", opts.project):
        raise ValueError
    protect(root)
    protect(root / ".env", private=True)
    check_interpreter(root / ".venv/bin/python")
    # Never execute user-writable code (including dependencies) with elevated privileges.
    for name in ("app", "deploy", ".venv", "scripts", "compose.yaml", ".git"):
        path = root / name
        protect(path)
        for item in path.rglob("*"):
            if item.is_symlink():
                protect(item.resolve(strict=True))
            else:
                stat = item.stat()
                if stat.st_uid != 0 or stat.st_mode & 0o022:
                    raise PermissionError
    if opts.market:
        protect(root / "deploy/fragment_live/market.yaml")
        protect(root / "compose.market.yaml")
    owner = pwd.getpwnam(opts.owner).pw_uid
    observer = pwd.getpwnam(opts.observer).pw_uid if opts.observer else None
    if observer in (0, owner):
        raise ValueError
    return {
        "root": str(root),
        "project": opts.project,
        "owner": owner,
        "observer": observer,
        "https": opts.https,
        "device": opts.device,
        "market": opts.market,
    }


def put(path: Path, data: bytes, mode: int) -> None:
    protect(path.parent)
    fd, name = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            os.fchmod(stream.fileno(), mode)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


def wrapper(root: Path, timer: bool) -> bytes:
    return f"""#!/bin/sh
set -eu
test "$#" -eq 0
umask 077
ulimit -c 0
cd '{root}'
exec /usr/bin/env -i PATH=/usr/sbin:/usr/bin:/sbin:/bin HOME=/root LANG=C.UTF-8 SUDO_UID="${{SUDO_UID:-0}}" \
    .venv/bin/python -I -B -c 'import sys; sys.path.insert(0, "{root}"); from deploy.operations.menu import main; sys.exit(main(timer={timer}))'
""".encode()


def install(root: Path, opts: argparse.Namespace) -> None:
    config = validate(root, opts)
    for path in (STATE, CONFIG):
        path.mkdir(mode=0o700, exist_ok=True)
        protect(path, private=True)
    LOCAL.mkdir(mode=0o755, exist_ok=True)
    target = CONFIG / "install.json"
    if target.exists():
        previous = json.loads(target.read_bytes())
        if previous["project"] != opts.project or previous["root"] != str(root):
            raise PermissionError
    elif any((LOCAL / name).exists() for name in (PROGRAM, TIMER)) or any(
        (UNITS / f"{TIMER}.{ext}").exists() for ext in ("service", "timer")
    ):
        raise PermissionError
    subprocess.run(
        [
            str(root / ".venv/bin/python"),
            "-I",
            "-B",
            "-c",
            'import sys; assert sys.version_info[:2] == (3, 12); sys.path.insert(0, "."); import deploy.operations.menu, deploy.operations.backup',
        ],
        cwd=root,
        env={"PATH": "/usr/bin:/bin"},
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    for name, timer in ((PROGRAM, False), (TIMER, True)):
        put(LOCAL / name, wrapper(root, timer), 0o700)
    for ext in ("service", "timer"):
        name = TIMER + "." + ext
        unit = (root / "deploy/operations" / name).read_bytes()
        if opts.device and ext == "service":
            unit = unit.replace(
                b"CapabilityBoundingSet=\n",
                b"CapabilityBoundingSet=CAP_DAC_READ_SEARCH\n",
            )
        put(UNITS / name, unit, 0o644)
    put(target, json.dumps(config).encode(), 0o600)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--project", required=True)
    parser.add_argument("--owner", required=True)
    parser.add_argument("--observer")
    for option in ("https", "device", "market"):
        parser.add_argument("--" + option, action="store_true")
    opts = parser.parse_args()
    os.umask(0o077)
    try:
        install(Path(__file__).resolve().parents[1], opts)
    except (OSError, KeyError, ValueError, subprocess.CalledProcessError):
        print(
            "نصب تایید نشد. مالکیت، حساب‌ها، مسیر، محیط پایتون و فایل‌های استقرار را بررسی کنید."
        )
        return 1
    print("فرمان ورود sudo /usr/local/sbin/starino-ops")
    print("پس از بررسی مجوزها زمان‌بند را طبق راهنمای نصب فعال کنید.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
