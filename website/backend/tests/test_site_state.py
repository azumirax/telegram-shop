import importlib.util
import secrets
import sqlite3
import stat
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import pytest
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from starino.storage import initialize

SCRIPT = Path(__file__).resolve().parents[2] / "deploy" / "state.py"
spec = importlib.util.spec_from_file_location("site_state", SCRIPT)
assert spec is not None and spec.loader is not None
state = importlib.util.module_from_spec(spec)
spec.loader.exec_module(state)
NOW = 20000000
DB = "database/store.sqlite"


@pytest.fixture
def paths(tmp_path: Path) -> tuple[Path, Path, Path, Path]:
    root = tmp_path / "live"
    archive = tmp_path / "offline" / "site"
    key = tmp_path / "vault" / "restore"
    for folder in (
        root,
        root / "private",
        root / "database",
        archive.parent,
        key.parent,
    ):
        folder.mkdir(mode=0o700)
    identity = secrets.token_bytes(32)
    initialize(root / DB, identity, NOW)
    state._save(root / "database/identity", identity)
    for role in ("owner", "reviewer"):
        state._save(root / "private" / role, secrets.token_urlsafe(40).encode())
    state.keygen(key)
    return root, archive, key, tmp_path / "restored"


def test_online_backup_and_restore(paths: tuple[Path, Path, Path, Path]) -> None:
    root, archive, key, dest = paths
    version = secrets.token_hex(16)
    secret, nonce = secrets.token_bytes(32), secrets.token_bytes(12)
    protected = nonce + AESGCM(secret).encrypt(nonce, b"demo", version.encode())
    for name, value in {
        "private/destination-key": secret,
        "private/destination-current": version.encode(),
        "private/destination-" + version: protected,
        "database/phone": b"sample",
    }.items():
        state._save(root / name, value)
    with closing(sqlite3.connect(root / DB)) as live:
        live.execute("PRAGMA journal_mode=WAL")
        live.execute("INSERT INTO auth_customers VALUES ('demo',x'01',x'01',0)")
        live.execute("INSERT INTO auth_sessions VALUES(x'01',x'02','demo',1)")
        live.execute(
            "INSERT INTO auth_challenges VALUES('otp',x'01',x'02',x'03',NULL,NULL,1,1)"
        )
        live.execute("INSERT INTO quotes VALUES('draft',x'02','demo','{}',1,NULL,NULL)")
        for n, closed in enumerate(
            (NOW - state.RETENTION, NOW - state.RETENTION + 5, None)
        ):
            live.execute(
                """INSERT INTO shop_orders
                    (id,quote_id,user_id,product,amount,recipient,gift,price,snapshot,
                     destination_version,created,closed)
                    VALUES(?,?,'demo','stars',50,'demo_user',0,123,'{}','sample',1,?)""",
                (str(n), str(n), closed),
            )
            live.execute(
                "INSERT INTO shop_images VALUES(?,1,?,?,1)",
                (str(n), bytes([n]), b"x" * (1 << 20)),
            )
        live.commit()
        live.execute("UPDATE shop_orders SET price=321")
        state.backup(root, archive, key, NOW)
        live.rollback()
        for table in ("auth_sessions", "auth_challenges", "quotes"):
            assert live.execute("SELECT COUNT(*) FROM " + table).fetchone()[0] == 1
        assert live.execute("SELECT count(image) FROM shop_images").fetchone()[0] == 3
    assert (
        stat.S_IMODE(archive.stat().st_mode)
        == stat.S_IMODE(key.stat().st_mode)
        == 0o600
    )
    sealed = archive.read_bytes()
    assert b"SQLite format" not in sealed and secret not in sealed
    assert (root / "private/owner").read_bytes() not in sealed
    state.restore(archive, dest, key, NOW + 10)
    for restored in dest.rglob("*"):
        assert stat.S_IMODE(restored.stat().st_mode) == (
            0o700 if restored.is_dir() else 0o600
        )
        if restored.is_file() and restored != dest / DB:
            assert (
                restored.read_bytes()
                == (root / restored.relative_to(dest)).read_bytes()
            )
    with closing(sqlite3.connect(dest / DB)) as db:
        assert db.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
        assert db.execute("SELECT DISTINCT price FROM shop_orders").fetchall() == [
            (123,)
        ]
        assert db.execute(
            "SELECT order_id FROM shop_images WHERE image IS NOT NULL"
        ).fetchall() == [("2",)]
        for table in ("auth_sessions", "auth_challenges", "quotes"):
            assert db.execute("SELECT COUNT(*) FROM " + table).fetchone()[0] == 0


def test_reject_tampering_and_wrong_key(paths: tuple[Path, Path, Path, Path]) -> None:
    root, archive, key, dest = paths
    state.backup(root, archive, key, NOW)
    wrong = key.with_name("wrong")
    state.keygen(wrong)
    with pytest.raises(InvalidTag):
        state.restore(archive, dest, wrong, NOW)
    original = archive.read_bytes()
    for changed in (
        original[:-1],
        original[:70],
        original + b"extra",
        original[:20] + b"broken" + original[26:],
    ):
        archive.write_bytes(changed)
        with pytest.raises((InvalidTag, ValueError)):
            state.restore(archive, dest, key, NOW)
        assert not dest.exists()
    archive.write_bytes(original)
    for when in (NOW - 1, NOW + state.LIFETIME):
        with pytest.raises(ValueError):
            state.restore(archive, dest, key, when)
    assert not dest.exists()


def test_exclusive_targets_and_private_inputs(
    paths: tuple[Path, Path, Path, Path],
) -> None:
    root, archive, key, dest = paths
    with pytest.raises(FileExistsError):
        state.keygen(key)
    for bad_path in (key.with_name("backup"), root / "private" / "backup"):
        with pytest.raises(ValueError):
            state.backup(root, bad_path, key, NOW)
    key.chmod(0o644)
    with pytest.raises(ValueError):
        state.backup(root, archive, key, NOW)
    key.chmod(0o600)
    state.backup(root, archive, key, NOW)
    with pytest.raises(FileExistsError):
        state.backup(root, archive, key, NOW)
    dest.mkdir(mode=0o700)
    with pytest.raises(FileExistsError):
        state.restore(archive, dest, key, NOW)
    with pytest.raises(ValueError):
        state.restore(archive, root / "nested", key, NOW)
    assert not list(dest.iterdir())


def test_settings_and_identity_are_checked(
    paths: tuple[Path, Path, Path, Path],
) -> None:
    root, archive, key, _ = paths
    link = root / "database/phone"
    link.symlink_to(key)
    with pytest.raises(OSError):
        state.backup(root, archive, key, NOW)
    link.unlink()
    (root / "database/identity").write_bytes(secrets.token_bytes(32))
    with pytest.raises(ValueError):
        state.backup(root, archive, key, NOW)
    assert not archive.exists()


def test_disallow_incomplete_configuration_and_related_roots(
    paths: tuple[Path, Path, Path, Path],
) -> None:
    root, archive, key, _ = paths
    state.backup(root, archive, key, NOW)
    for folder in (archive.parent, key.parent):
        with pytest.raises(ValueError):
            state.restore(archive, folder / "nested", key, NOW)
    state._save(root / "private/destination-key", secrets.token_bytes(32))
    with pytest.raises(ValueError):
        state.backup(root, archive.with_name("incomplete"), key, NOW)


def test_cli_is_standalone(paths: tuple[Path, Path, Path, Path]) -> None:
    root, archive, _, dest = paths
    key = paths[2].with_name("another")

    def cli(*args: str | Path) -> subprocess.CompletedProcess[bytes]:
        return subprocess.run(
            [sys.executable, "-I", SCRIPT, *args],
            check=False,
            capture_output=True,
            timeout=10,
        )

    assert cli("keygen", key).returncode == 0
    assert cli("backup", root, archive, key).returncode == 0
    assert cli("restore", archive, dest, key).returncode == 0
    assert (dest / DB).is_file()
    failure = cli("restore", archive, dest, key)
    assert failure.returncode != 0
    assert not failure.stdout and str(dest).encode() not in failure.stderr


def test_daily_rotates_only_authenticated_snapshots(
    paths: tuple[Path, Path, Path, Path],
) -> None:
    root, archive, key, dest = paths
    folder = archive.parent
    state.backup(root, archive, key, NOW)
    state.daily(root, folder, key, NOW)
    day = 86400
    first = folder / f"daily-{NOW}.starino"
    state.daily(root, folder, key, NOW + 28 * day)
    assert first.is_file()
    unrelated = folder / "daily-1000.starino"
    unrelated.write_bytes(b"other")
    unrelated.chmod(0o600)
    state.daily(root, folder, key, NOW + 29 * day)
    assert not first.exists()
    assert archive.is_file() and unrelated.is_file()
    state.restore(folder / f"daily-{NOW + 29 * day}.starino", dest, key, NOW + 29 * day)
    assert (dest / DB).is_file()
