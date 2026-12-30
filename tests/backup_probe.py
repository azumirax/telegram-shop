"""تمرین روی دو پایگاه ساختگی هم‌نسخه، کلیدهای موقتی، بدون Docker و تلگرام."""

import json
import os
import re
import shutil
import sys
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

import pytest

from deploy.operations import backup
from deploy.operations import backup_archive as archive
from deploy.operations.host import Host
from deploy.operations.secure import locked


def _local(name: str, *args: str) -> None:
    if not re.fullmatch(r"lab_bkp_[a-z0-9]+", name):
        raise PermissionError
    executable, *flags = args
    if executable == "exec":
        assert flags[:4] == ["-T", "-u", "postgres", "postgres"]
        executable, *flags = flags[4:]
    if executable not in ("pg_dump", "pg_restore", "psql"):
        raise PermissionError
    database = flags.index("-d") + 1
    assert flags[database] == "shop"
    flags[database] = name
    os.execvp(executable, [executable, *flags])


def exercise(source: str, target: str) -> None:
    if source == target:
        raise PermissionError
    client = [sys.executable, __file__, "--local"]
    original, restored = [*client, source], [*client, target]
    counts = """
        SELECT count(*)::text||'/'||sum(amount)::text FROM shop.journal
        UNION ALL SELECT count(*)::text FROM shop.orders
        UNION ALL SELECT count(*)::text FROM shop.order_events
    """
    before = archive._query(original, counts)
    pending = int(archive._query(original, archive._RECONCILE))
    assert before.split("/")[0] != "0" and pending > 0

    @contextmanager
    def isolated() -> Iterator[list[str]]:
        yield restored

    with tempfile.TemporaryDirectory() as temporary:
        base = Path(temporary)
        root = base / "code"
        archive.command(["git", "clone", "--no-local", "-q", ".", str(root)])
        (root / ".env").write_text(
            "SHOP_ENVIRONMENT=test\nSHOP_BOT_TOKEN=DO-NOT-BACK-UP\n"
        )
        state = base / "fresh"
        state.mkdir(mode=0o700)
        staging = state / "recovery"
        staging.mkdir(mode=0o700)
        identity = staging / "age.key"
        archive.command(["age-keygen", "-o", str(identity)])
        recipient = (
            archive.command(["age-keygen", "-y", str(identity)]).decode().strip()
        )
        directory = backup._directory(base)
        key = backup._signer(directory, initialize=True)
        (staging / "signing.pub").write_bytes(key.public_key().public_bytes_raw())
        old = directory / ("1" * 19 + "-" + "e" * 16 + ".stb")
        old.write_bytes(b"expired")
        backup._save(
            directory, backup.Schedule(recipient=recipient, minutes=5, due=1, keep=1)
        )
        with (
            patch("deploy.operations.host.run", return_value=bytes(root)),
            locked(base),
        ):
            backup.tick(root, "isolated", original, base)
            backup.tick(root, "isolated", original, base)
        assert not old.exists()
        assert backup._load(directory).result == "local"
        assert not backup._load(directory).sent
        [path] = backup._existing(directory)
        shutil.copyfile(path, staging / "input.stb")
        with patch.object(archive, "_isolated", isolated):
            assert archive.recover(staging, export=True) == pending
        result = staging / "verified"
        assert not (result / "store.dump").exists()
        assert (result / "quarantined.dump").stat().st_size > 0
        assert (result / "issued.sha256").read_text().strip() == archive._query(
            original, archive._ISSUED
        )
        assert json.loads((result / "settings.json").read_bytes()) == {
            "SHOP_ENVIRONMENT": "test"
        }
        assert archive._query(restored, counts) == before
        assert (
            archive._query(
                restored,
                """
            SELECT quarantine AND mode='stopped' AND manager_id IS NULL
               AND audience='{}' AND to_regclass('shop.fragment_owner_scope') IS NULL
            FROM shop.sales_control
        """,
            )
            == "t"
        )
        assert (
            archive._query(original, "SELECT NOT quarantine FROM shop.sales_control")
            == "t"
        )
        assert archive._query(restored, archive._RECONCILE) == str(pending)
        revision = int(
            archive._query(restored, "SELECT revision FROM shop.sales_control")
        )
        host = Host(root, state, "fresh", True, False, False)
        with (
            patch.object(Host, "compose", restored),
            patch.object(
                Host, "processes", return_value={"postgres": ("running", "healthy")}
            ) as running,
            patch("deploy.operations.backup.hidden", return_value="تطبیق شد"),
            patch("deploy.operations.secure.confirm", return_value=True),
            patch("builtins.input", return_value="2"),
        ):
            with pytest.raises(PermissionError):
                backup.finish_restore(host, revision + 1)
            running.return_value["bot"] = ("running", "")
            with pytest.raises(PermissionError):
                backup.finish_restore(host, revision)
            del running.return_value["bot"]
            with (
                patch.object(archive, "_financial_digest", return_value="tampered"),
                pytest.raises(ValueError),
            ):
                backup.finish_restore(host, revision)
            assert (
                archive._query(restored, "SELECT quarantine FROM shop.sales_control")
                == "t"
            )
            backup.finish_restore(host, revision)
            assert (
                archive._query(
                    restored,
                    "SELECT NOT quarantine AND mode='stopped' AND manager_id IS NULL AND audience='{}' FROM shop.sales_control",
                )
                == "t"
            )
            with pytest.raises(ValueError):
                backup.finish_restore(host, revision)
        assert (
            archive._query(restored, counts)
            == archive._query(original, counts)
            == before
        )
    print("تطبیق دفتر، قرنطینه و رفع یک‌باره با توقف فروش موفق بود.")


if __name__ == "__main__":
    if os.environ.get("SHOP_ENVIRONMENT") != "test" or not os.environ.get(
        "PGHOST", ""
    ).startswith("/"):
        raise PermissionError
    if sys.argv[1] == "--local":
        _local(*sys.argv[2:])
    else:
        exercise(*sys.argv[1:])
