"""Exercise the installed entry points without sudo, host services or real accounts."""

import argparse
import fcntl
import importlib.util
import json
import os
import pty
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
