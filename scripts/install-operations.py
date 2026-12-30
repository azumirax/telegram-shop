"""Run only on the selected private host, as root from a trusted release."""

import argparse
import fcntl
import hashlib
import json
import os
import pwd
import re
import stat
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import NoReturn

STATE = Path("/var/lib/starino-ops")
CONFIG = Path("/etc/starino-ops")
LOCAL = Path("/usr/local/sbin")
PUBLIC = Path("/usr/local/bin/starino")
SUDO = Path("/usr/bin/sudo")
ID = Path("/usr/bin/id")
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
    if not opts.retain_staging:
        protect(root / ".env", private=True)
    elif os.path.lexists(root / ".env") or not (opts.device and opts.https):
        raise PermissionError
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
    config: dict[str, object] = {
        "root": str(root),
        "project": opts.project,
        "owner": owner,
        "observer": observer,
        "https": opts.https,
        "device": opts.device,
        "market": opts.market,
    }
    if opts.retain_staging:
        sys.path.insert(0, str(root))
        from deploy.operations import retained

        if opts.project != retained.PROJECT or not owner:
            raise PermissionError
        if opts.market:
            protect(CONFIG / "market.env", private=True)
            retained.market_settings(CONFIG / "market.env")
        config["retained"] = retained.pin(
            Path(opts.retain_staging), root, owner, market=opts.market
        )
    return config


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


# sudo's default env_reset preserves TERM. Use that single safe field for
# NO_COLOR across the boundary, even when the user's value is empty.
_TERMINAL = """
case "${NO_COLOR+x}:${TERM:-dumb}" in
    :xterm|:xterm-256color|:screen|:screen-256color|:tmux|:tmux-256color|:linux|:vt100|:ansi|:rxvt-unicode-256color|:xterm-kitty) ;;
    *) TERM=dumb ;;
esac
"""


def launcher() -> bytes:
    return f"""#!/bin/sh
set -eu
umask 077
if [ "$#" != 0 ]; then
    echo 'Type starino with no arguments.' >&2
    exit 2
fi
if ! [ -t 0 ] || ! [ -t 1 ] || ! [ -t 2 ]; then
    echo 'Open a private terminal and type starino.' >&2
    exit 1
fi
cd /
{_TERMINAL}
if [ "$({ID} -u)" = 0 ]; then
    exec /usr/bin/env -i TERM="$TERM" SUDO_UID="${{SUDO_UID:-0}}" {LOCAL / PROGRAM}
fi
if ! [ -x {SUDO} ]; then
    echo 'sudo is missing. Ask the server owner to check access.' >&2
    exit 1
fi
exec /usr/bin/env -i PATH=/usr/bin:/bin LANG=C.UTF-8 TERM="$TERM" {SUDO} -- {LOCAL / PROGRAM}
""".encode()


def wrapper(root: Path, timer: bool, *, legacy: bool = False) -> bytes:
    if not timer and not legacy:
        return f"""#!/bin/sh
set -eu
test "$#" -eq 0
umask 077
ulimit -c 0
{_TERMINAL}
set -- "TERM=$TERM"
if [ "$TERM" = dumb ]; then set -- "$@" NO_COLOR=1; fi
if ! cd '{root}' 2>/dev/null || ! [ -x .venv/bin/python ]; then
    echo 'Menu files are missing. Check the installation.' >&2
    exit 1
fi
exec /usr/bin/env -i PATH=/usr/sbin:/usr/bin:/sbin:/bin HOME=/root LANG=C.UTF-8 SUDO_UID="${{SUDO_UID:-0}}" "$@" \
    .venv/bin/python -I -B -c '
import sys
sys.path.insert(0, "{root}")
try:
    from deploy.operations.menu import main
    sys.exit(main(timer=False))
except (Exception, KeyboardInterrupt):
    sys.exit("Menu stopped. Check the installation and try again.")'
""".encode()
    # The original private timer is separate. The old menu is used only
    # to recognise a pre-manifest installation before the first upgrade.
    return f"""#!/bin/sh
set -eu
test "$#" -eq 0
umask 077
ulimit -c 0
cd '{root}'
exec /usr/bin/env -i PATH=/usr/sbin:/usr/bin:/sbin:/bin HOME=/root LANG=C.UTF-8 SUDO_UID="${{SUDO_UID:-0}}" \
    .venv/bin/python -I -B -c 'import sys; sys.path.insert(0, "{root}"); from deploy.operations.menu import main; sys.exit(main(timer={timer}))'
""".encode()


Files = dict[Path, tuple[bytes, int]]


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def previous_files(root: Path, project: str, target: Path, files: Files) -> Files:
    """Refuse unknown files, links and changes before replacing anything."""
    old: Files = {}
    for path in (*files, target):
        if not os.path.lexists(path):
            continue
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise PermissionError
        protect(path, private=path == target)
        old[path] = (path.read_bytes(), stat.S_IMODE(info.st_mode))
    if target not in old:
        if old:
            raise PermissionError
        return old
    previous = json.loads(old[target][0])
    if previous["project"] != project or previous["root"] != str(root):
        raise PermissionError
    if "files" in previous:
        known = previous["files"]
    else:
        # fa9f516 had no manifest. Only its exact private scripts and
        # service variants qualify. It never owned /usr/local/bin/starino.
        known = {
            PROGRAM: digest(wrapper(root, False, legacy=True)),
            TIMER: digest(wrapper(root, True)),
            TIMER
            + ".timer": "3a7b4237e65d791a79c59011234af26f704ab7c6f5de905ffa79a8e3a3f3c405",
            TIMER + ".service": (
                "675b3f4db1a0e4adb17ee4b6ceb29d3c1a9d220b8595630d3f7c6d789534ec25"
                if previous["device"]
                else "3f054745283e05e5514f49759b2d72dccbab743e0e6912bafdf2a05a26d5c133"
            ),
        }
    if not isinstance(known, dict):
        raise PermissionError
    for path in files:
        if path in old and digest(old[path][0]) != known.get(path.name):
            raise PermissionError
    return old


def publish(root: Path, opts: argparse.Namespace, config: dict[str, object]) -> None:
    timer = "starino-shop-backup" if config.get("retained") else TIMER
    files: Files = {
        LOCAL / PROGRAM: (wrapper(root, False), 0o700),
        LOCAL / timer: (wrapper(root, True), 0o700),
        PUBLIC: (launcher(), 0o755),
    }
    for ext in ("service", "timer"):
        name = timer + "." + ext
        unit = (root / "deploy/operations" / (TIMER + "." + ext)).read_bytes()
        unit = unit.replace(
            b"/usr/local/sbin/starino-backup",
            b"/usr/local/sbin/" + timer.encode("ascii"),
        )
        if opts.device and ext == "service":
            unit = unit.replace(
                b"CapabilityBoundingSet=\n",
                b"CapabilityBoundingSet=CAP_DAC_READ_SEARCH\n",
            )
        if ext == "service" and isinstance(kept := config.get("retained"), dict):
            # Keep the rest of /home hidden. Only the two original inputs are read-only.
            unit = unit.replace(
                b"ProtectHome=yes",
                (
                    f"ProtectHome=tmpfs\nBindReadOnlyPaths={kept['base']}/.env {kept['device']}"
                ).encode(),
            )
        files[UNITS / name] = (unit, 0o644)
    config["files"] = {p.name: digest(data) for p, (data, _) in files.items()}
    target = CONFIG / "install.json"
    old = previous_files(root, opts.project, target, files)
    files[target] = (json.dumps(config).encode(), 0o600)
    changed: list[Path] = []
    try:
        for path, version in files.items():
            if old.get(path) != version:
                put(path, *version)
                changed.append(path)
    except BaseException:
        for path in reversed(changed):
            if path in old:
                put(path, *old[path])
            else:
                path.unlink()
        raise


def install(root: Path, opts: argparse.Namespace) -> None:
    config = validate(root, opts)
    for path in (STATE, CONFIG):
        path.mkdir(mode=0o700, exist_ok=True)
        protect(path, private=True)
    for directory in (LOCAL, PUBLIC.parent):
        protect(directory.parent)
        if not directory.exists():
            directory.mkdir(mode=0o755)
            directory.chmod(0o755)
        protect(directory)
    protect(UNITS)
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
    lock = os.open(STATE / "lock", os.O_NOFOLLOW | os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        publish(root, opts, config)
    finally:
        os.close(lock)


class Arguments(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        self.exit(2, "Invalid options. Run install-operations.py --help.\n")


def main() -> int:
    parser = Arguments(prog="install-operations.py", allow_abbrev=False)
    parser.add_argument("--project", required=True)
    parser.add_argument("--owner", required=True)
    parser.add_argument("--observer")
    parser.add_argument("--retain-staging", metavar="PREVIOUS_ROOT")
    for option in ("https", "device", "market"):
        parser.add_argument("--" + option, action="store_true")
    opts = parser.parse_args()
    os.umask(0o077)
    try:
        install(Path(__file__).resolve().parents[1], opts)
    except BlockingIOError:
        print("Another task is running. Try again later.")
        return 1
    except (OSError, KeyError, TypeError, ValueError, subprocess.SubprocessError):
        print("Install failed. Check permissions, accounts, Python and existing files.")
        return 1
    print("Installed. Open a private terminal and type starino.")
    print("Check access and follow the backup guide before enabling the timer.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
