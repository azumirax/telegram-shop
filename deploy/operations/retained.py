"""Pin a previously split staging installation. Keep its private files in place."""

import fcntl
import hashlib
import os
import pwd
import re
import stat
import subprocess
from pathlib import Path

PROJECT = "telegram-shop-staging"
SERVICES = {"postgres", "redis", "panel-proxy", "migrate"}
FORMAT = '{{.ID}}\t{{.Label "com.docker.compose.service"}}\t{{.Label "com.docker.compose.project.working_dir"}}'


def processes(project: str) -> list[str]:
    return [
        "/usr/bin/docker",
        "ps",
        "-a",
        "--no-trunc",
        "--filter",
        f"label=com.docker.compose.project={project}",
        "--format",
        FORMAT,
    ]


def fingerprints(rows: bytes, root: Path) -> dict[str, str]:
    result = {}
    for line in rows.decode().splitlines():
        ident, name, path = line.split("\t")
        if (
            name not in SERVICES
            or name in result
            or not re.fullmatch("[0-9a-f]{64}", ident)
        ):
            raise ValueError
        if (
            not re.fullmatch(r"[A-Za-z0-9_-]*shop[A-Za-z0-9_.-]*", Path(path).name)
            or Path(path).parent != root.parent
        ):
            raise PermissionError
        result[name] = hashlib.sha256(line.encode()).hexdigest()
    if set(result) != SERVICES:
        raise ValueError
    return result


def device(base: Path) -> Path:
    directory = base.parent / "shop-phase5-device"
    info = directory.lstat()
    if (
        directory.resolve(strict=True) != directory
        or not stat.S_ISDIR(info.st_mode)
        or info.st_uid != 10001
        or info.st_mode & 0o077
    ):
        raise PermissionError
    return directory


def read(base: Path, uid: int) -> bytes:
    path = base / ".env"
    if (
        not re.fullmatch(
            r"/home/[a-z_][a-z0-9_-]*/shop-phase5-ui-[0-9a-f]{7,40}", str(base)
        )
        or path.resolve(strict=True) != path
    ):
        raise PermissionError
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as source:
        info = os.fstat(fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != uid
            or info.st_nlink != 1
            or stat.S_IMODE(info.st_mode) != 0o600
            or info.st_size > 65536
        ):
            raise PermissionError
        raw = source.read(65537)
    keys = set()
    for line in raw.splitlines():
        if not line or line.startswith(b"#"):
            continue
        key, sep, _ = line.partition(b"=")
        if (
            not sep
            or not re.fullmatch(b"SHOP_[A-Z0-9_]+|POSTGRES_PASSWORD", key)
            or key in keys
        ):
            raise ValueError
        keys.add(key)
    if (
        len(raw) != info.st_size
        or b"SHOP_ENVIRONMENT=staging" not in raw.splitlines()
        or b"SHOP_PRODUCTION_ALLOWED" in keys
        and b"SHOP_PRODUCTION_ALLOWED=false" not in raw.splitlines()
    ):
        raise ValueError
    return raw


MARKET = {"market-authority", "market-broker"}


def market_settings(path: Path) -> None:
    """The separate root file cannot override the retained app or Compose settings."""
    info = path.lstat()
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_nlink != 1
        or info.st_size > 512
        or stat.S_IMODE(info.st_mode) != 0o600
    ):
        raise PermissionError
    keys = set()
    for line in path.read_text("ascii").splitlines():
        if not line:
            continue
        key, _, value = line.partition("=")
        if key in keys or not re.fullmatch(
            r"MARKET_(?:BROKER|AUTHORITY)_PASSWORD=(?:[a-f0-9]{64})?|MARKET_FEE_CAP_NANO=[0-9]{0,19}",
            line,
        ):
            raise ValueError
        if key == "MARKET_FEE_CAP_NANO" and value and not 0 < int(value) < 2**63:
            raise ValueError
        keys.add(key)


def pin(base: Path, root: Path, uid: int, *, market: bool = False) -> dict[str, object]:
    def local(*args: str) -> bytes:
        return subprocess.check_output(
            args,
            cwd=root,
            stderr=subprocess.DEVNULL,
            timeout=10,
            env={"PATH": "/usr/bin:/bin"},
        )

    commit = local("/usr/bin/git", "rev-parse", "HEAD").decode().strip()
    if not re.fullmatch("[0-9a-f]{40}", commit):
        raise ValueError
    rows = local(*processes(PROJECT)).splitlines()
    if market:
        for name in MARKET:
            found = [line for line in rows if line.split(b"\t")[1:2] == [name.encode()]]
            if found:
                if len(found) != 1 or Path(found[0].decode().split("\t")[2]) != root:
                    raise PermissionError
                rows.remove(found[0])
    for app in ("api", "bot"):
        apps = [line for line in rows if line.split(b"\t")[1:2] == [app.encode()]]
        if len(apps) != 1 or Path(apps[0].decode().split("\t")[2]) not in (root, base):
            raise PermissionError
        rows.remove(apps[0])
    return {
        "base": str(base),
        "env": hashlib.sha256(read(base, uid)).hexdigest(),
        "device": str(device(base)),
        "commit": commit,
        "services": fingerprints(b"\n".join(rows), base),
    }


def environment(
    base: Path, uid: int, digest: str, commit: str, *, market: bool = False
) -> str:
    """One read-only in-memory snapshot for the lifetime of this private process."""
    raw = read(base, uid)
    if hashlib.sha256(raw).hexdigest() != digest or not re.fullmatch(
        "[0-9a-f]{40}", commit
    ):
        raise PermissionError
    raw += f"\nSTARINO_STAGING_IMAGE=starino-phase5-check:{commit}\nSTARINO_STAGING_DEVICE={device(base)}\n".encode()
    if market:
        account = pwd.getpwnam("starino-market")
        if account.pw_uid != account.pw_gid or account.pw_uid in (0, 10001, 10151, uid):
            raise PermissionError
        raw += f"REVISION={commit}\nCONNECT_UID={account.pw_uid}\n".encode()
    fd = os.memfd_create("staging", os.MFD_CLOEXEC | os.MFD_ALLOW_SEALING)
    try:
        os.fchmod(fd, 0o400)
        if os.write(fd, raw) != len(raw):
            raise OSError
        # Linux UAPI (linux/fcntl.h). Some standalone Python builds omit these names.
        fcntl.fcntl(
            fd, getattr(fcntl, "F_ADD_SEALS", 1033), 0x000F
        )  # SEAL|SHRINK|GROW|WRITE
        return f"/proc/{os.getpid()}/fd/{fd}"
    except BaseException:
        os.close(fd)
        raise
