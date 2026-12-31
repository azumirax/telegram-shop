"""Exercise the installed entry points without sudo, host services or real accounts."""

import argparse
import fcntl
import importlib.util
import json
import os
import pty
import shutil
import stat
import subprocess
import sys
import termios
from pathlib import Path
from types import ModuleType
from unittest.mock import patch

import pytest

ROOT = Path(__file__).resolve().parents[1]


def _executable(path: Path, body: str) -> None:
    path.write_text("#!/bin/sh\nset -eu\n" + body + "\n")
    path.chmod(0o755)


@pytest.fixture
def installer(tmp_path: Path) -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        "installer", ROOT / "scripts/install-operations.py"
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    vars(module).update(
        CONFIG=tmp_path / "etc",
        STATE=tmp_path / "state",
        LOCAL=tmp_path / "sbin",
        UNITS=tmp_path / "units",
        PUBLIC=tmp_path / "bin/starino",
        ID=tmp_path / "id",
        SUDO=tmp_path / "sudo",
    )
    module.UNITS.mkdir()
    _executable(module.ID, 'test "$1" = -u && echo 11')
    release = tmp_path / "release"
    (release / "deploy").mkdir(parents=True)
    (release / ".venv").symlink_to(sys.prefix)
    (release / "app").symlink_to(ROOT / "app")
    (release / "deploy/operations").symlink_to(ROOT / "deploy/operations")
    # Only root ownership and the OS interface are substituted. Use the real
    # Host.installed, actor, TTY checks and terminal with Docker unavailable.
    (release / "deploy/__init__.py").write_text(
        f"""
from pathlib import Path
from deploy.operations import host
assert 'USER_INPUT' not in host.os.environ
assert 'PYTHONPATH' not in host.os.environ
host.os.geteuid = lambda: 0
host.protect = lambda *args, **kw: None
host.INPUT = Path({str(module.CONFIG / "install.json")!r})
host.STATE = Path({str(module.STATE)!r})
host.DOCKER = {str(tmp_path / "no-docker")!r}
"""
    )
    vars(module)["protect"] = lambda *args, **kw: None
    vars(module)["validate"] = lambda path, opts: {
        "root": str(path),
        "project": opts.project,
        "owner": 11,
        "observer": 22,
        "device": opts.device,
        "https": False,
        "market": False,
    }
    return module


def _install(module: ModuleType, device: bool = False) -> None:
    module.install(
        module.LOCAL.parent / "release",
        argparse.Namespace(project="temporary", device=device),
    )


def _session(
    module: ModuleType, cwd: Path, uid: int, *args: str, **env: str
) -> tuple[int, str]:
    _executable(
        module.SUDO,
        f'''test "$#" = 2 && test "$1" = -- && test "$2" = "{module.LOCAL / module.PROGRAM}" || exit 92
test -z "${{SUDO_UID+x}}" && test -z "${{USER_INPUT+x}}" || exit 93
exec /usr/bin/env -i SUDO_UID={uid} TERM="$TERM" "$2"''',
    )
    master, slave = pty.openpty()
    try:
        termios.tcsetwinsize(slave, (24, 80))
        os.write(master, b"0\n")
        result = subprocess.run(
            ["starino", *args],
            check=False,
            cwd=cwd,
            env={
                "PATH": str(module.PUBLIC.parent),
                "USER_INPUT": "discard",
                "PYTHONPATH": str(cwd),
                "TERM": "xterm-256color",
                "SUDO_UID": "0",
                **env,
            },
            stdin=slave,
            stdout=slave,
            stderr=slave,
            timeout=10,
        )
        # The slave remains open, so read just the buffered screen.
        os.set_blocking(master, False)
        output = os.read(master, 16384).decode()
        return result.returncode, output
    finally:
        os.close(slave)
        os.close(master)


def test_installed_command_roles_and_terminal(
    installer: ModuleType, tmp_path: Path
) -> None:
    _install(installer)
    assert stat.S_IMODE(installer.PUBLIC.stat().st_mode) == 0o755
    for name in (installer.PROGRAM, installer.TIMER):
        assert stat.S_IMODE((installer.LOCAL / name).stat().st_mode) == 0o700
    (tmp_path / "deploy.py").write_text("raise SystemExit(99)")
    status, screen = _session(installer, tmp_path, 11)
    assert status == 0 and "OWNER" in screen and "Bot & services" in screen
    assert "\x1b[" in screen and "Unknown" in screen
    status, screen = _session(installer, Path("/"), 22, NO_COLOR="")
    assert status == 0 and "OBSERVER" in screen and "Bot & services" not in screen
    assert "\x1b[" not in screen
    status, screen = _session(installer, installer.UNITS, 33)
    assert status != 0 and "OWNER" not in screen and "OBSERVER" not in screen
    _executable(installer.ID, "echo 0")
    status, screen = _session(installer, installer.STATE, 33, TERM="dumb")
    assert status == 0 and "OWNER" in screen and "\x1b[" not in screen


def test_installed_command_takes_no_arguments_and_requires_tty(
    installer: ModuleType,
) -> None:
    _install(installer)
    status, screen = _session(installer, Path("/"), 11, "timer--untrusted")
    assert status == 2 and "timer--untrusted" not in screen
    launched = subprocess.run(
        [installer.PUBLIC],
        check=False,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        timeout=5,
    )
    assert launched.returncode and b"private terminal" in launched.stderr


def test_install_refuses_collisions_and_changed_files(installer: ModuleType) -> None:
    path = installer.PUBLIC
    path.parent.mkdir()
    path.symlink_to("dangling")
    with pytest.raises(PermissionError):
        _install(installer)
    assert path.is_symlink()
    path.unlink()
    path.write_bytes(b"unrelated")
    with pytest.raises(PermissionError):
        _install(installer)
    assert path.read_bytes() == b"unrelated"
    path.unlink()
    _install(installer)
    unchanged = path.stat()
    _install(installer)
    assert path.stat().st_ino == unchanged.st_ino
    assert path.stat().st_mtime_ns == unchanged.st_mtime_ns
    path.write_bytes(b"changed")
    with pytest.raises(PermissionError):
        _install(installer, device=True)
    assert path.read_bytes() == b"changed"


def test_upgrade_legacy_and_rollback(installer: ModuleType, tmp_path: Path) -> None:
    def snapshot() -> dict[Path, bytes]:
        return {
            p: p.read_bytes()
            for d in (
                installer.CONFIG,
                installer.LOCAL,
                installer.UNITS,
                installer.PUBLIC.parent,
            )
            for p in d.iterdir()
            if p.is_file()
        }

    _install(installer)
    target = installer.CONFIG / "install.json"
    legacy = json.loads(target.read_bytes())
    del legacy["files"]
    target.write_text(json.dumps(legacy))
    private = installer.LOCAL / installer.PROGRAM
    private.write_bytes(installer.wrapper(tmp_path / "release", False, legacy=True))
    installer.PUBLIC.unlink()
    service = installer.UNITS / "starino-backup.service"
    service.write_bytes(service.read_bytes().split(b"\nMemoryHigh=")[0] + b"\n")
    before = snapshot()
    put = installer.put

    def fail_at_config(path: Path, data: bytes, mode: int) -> None:
        if path == target:
            raise OSError
        put(path, data, mode)

    with patch.object(installer, "put", fail_at_config), pytest.raises(OSError):
        _install(installer, device=True)
    assert before == snapshot()
    _install(installer, device=True)
    assert installer.PUBLIC.is_file() and b"CAP_DAC_READ_SEARCH" in service.read_bytes()
    assert "files" in json.loads(target.read_bytes())
    with (installer.STATE / "lock").open() as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        with pytest.raises(BlockingIOError):
            _install(installer)


def test_market_resources_and_private_sockets(tmp_path: Path) -> None:
    """Validate real merged Compose inputs. No daemon, host env or secrets."""
    docker = shutil.which("docker")
    if docker is None:
        pytest.skip("Requires Docker Compose v2")
    env = {
        "PATH": os.defpath,
        "HOME": str(tmp_path),
        "SHOP_ENVIRONMENT": "test",
        "SHOP_DB_PASSWORD": "a" * 64,
        "SHOP_REDIS_PASSWORD": "b" * 64,
        "POSTGRES_PASSWORD": "c" * 64,
        "SHOP_DATA_KEY": "d" * 64,
        "SHOP_OWNER_ID": "101",
        "SHOP_PANEL_ORIGIN": "https://panel.invalid",
        "MARKET_FEE_CAP_NANO": "10000000",
        "CONNECT_UID": "10201",
        "REVISION": "temporary",
    }
    args = [docker, "compose", "--env-file", os.devnull, "-p", "temporary"]
    for file in (
        "compose.yaml",
        "deploy/https.yaml",
        "deploy/device.yaml",
        "compose.market.yaml",
        "deploy/fragment_live/market.yaml",
    ):
        args.extend(["-f", file])
    args.extend(
        ["--profile", "market", "--profile", "telegram", "config", "--format", "json"]
    )
    data = subprocess.check_output(args, cwd=ROOT, env=env, timeout=10)
    services = json.loads(data)["services"]
    assert services["redis"]["environment"]["CACHE_MEMORY_LIMIT"] == "32mb"
    assert "noeviction" in services["redis"]["command"][-1]
    total = 0
    for name, service in services.items():
        assert int(service["mem_limit"]) > 0
        assert service["memswap_limit"] == service["mem_limit"]
        assert 0 < float(service["cpus"]) <= 1 and int(service["pids_limit"]) <= 64
        if name != "migrate":
            total += int(service["mem_limit"])
    for file in (
        "operations/starino-backup.service",
        "fragment_signer/starino-customer-device.service",
    ):
        unit = (ROOT / "deploy" / file).read_text().splitlines()
        assert "MemorySwapMax=0" in unit and "LimitCORE=0" in unit
        limit = next(
            line.removeprefix("MemoryMax=")
            for line in unit
            if line.startswith("MemoryMax=")
        )
        total += int(limit.removesuffix("M")) * 1024**2
    assert total <= 1680 * 1024**2
    socket = (
        (ROOT / "deploy/fragment_signer/starino-customer-device.socket")
        .read_text()
        .splitlines()
    )
    authority = services["market-authority"]
    uid = authority["user"].split(":")[0]
    assert f"SocketUser={uid}" in socket and "SocketMode=0600" in socket
    for name, service in services.items():
        mounts = {m["target"]: m for m in service.get("volumes", [])}
        assert ("/run/starino-device" in mounts) == (name == "market-authority")
        if name in ("api", "bot"):
            assert mounts["/run/starino-market"]["read_only"]
            assert "/run/session" not in mounts


def test_system_units_in_an_offline_root(tmp_path: Path) -> None:
    """Parse the deployed unit files, including system-only DynamicUser and socket settings."""
    analyze = shutil.which("systemd-analyze")
    if not analyze or not Path("/run/systemd").is_dir():
        pytest.skip("Requires a systemd runtime directory for the offline verifier")
    units = tmp_path / "usr/lib/systemd/system"
    units.mkdir(parents=True)
    files = [
        "operations/starino-backup.timer",
        "operations/starino-backup.service",
        "fragment_signer/starino-customer-device.socket",
        "fragment_signer/starino-customer-device.service",
        "fragment_live/starino-market-runtime.service",
    ]
    for unit in files:
        shutil.copyfile(ROOT / "deploy" / unit, units / Path(unit).name)
    for name in (
        "sysinit",
        "basic",
        "local-fs",
        "sockets",
        "timers",
        "shutdown",
        "network-online",
        "multi-user",
        "time-set",
        "time-sync",
    ):
        (units / (name + ".target")).write_text(
            "[Unit]\nDescription=Offline target\nDefaultDependencies=no\n"
        )
    # Only the presence and execute bit are needed. Never install or invoke a service.
    for executable in (
        "opt/starino-customer-device/env/bin/python",
        "usr/local/sbin/starino-backup",
        "usr/bin/install",
    ):
        path = tmp_path / executable
        path.parent.mkdir(parents=True, exist_ok=True)
        _executable(path, "exit 1")
    subprocess.run(
        [
            analyze,
            "--root=" + str(tmp_path),
            "--man=no",
            "--generators=no",
            "verify",
            *(Path(name).name for name in files),
        ],
        env={"PATH": os.defpath, "LC_ALL": "C"},
        timeout=15,
        check=True,
    )


def test_retained_install_leaves_existing_timer_alone(installer: ModuleType) -> None:
    opts = argparse.Namespace(project="temporary", device=True)
    normal = installer.validate

    def retained(path: Path, args: argparse.Namespace) -> dict[str, object]:
        return {
            **normal(path, args),
            "retained": {
                "base": "/home/demo/shop-phase5-ui-1234567",
                "device": "/home/demo/shop-phase5-device",
            },
        }

    vars(installer)["validate"] = retained
    existing = installer.UNITS / "starino-backup.timer"
    existing.write_bytes(b"other service")
    release = installer.LOCAL.parent / "release"
    installer.install(release, opts)
    installer.install(release, opts)
    assert existing.read_bytes() == b"other service"
    assert not (installer.LOCAL / "starino-backup").exists()
    assert (installer.LOCAL / "starino-shop-backup").is_file()
    unit = (installer.UNITS / "starino-shop-backup.service").read_text()
    assert "ExecStart=/usr/local/sbin/starino-shop-backup" in unit
    assert "ProtectHome=tmpfs" in unit and "BindReadOnlyPaths=" in unit
    assert (installer.UNITS / "starino-shop-backup.timer").is_file()
