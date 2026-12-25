import io
import secrets
from pathlib import Path

import pytest
from cryptography.exceptions import InvalidTag
from PIL import Image

from starino import archive, auth, orders, pricing, quotes
from starino.storage import initialize, transaction


def test_transfer(tmp_path: Path) -> None:
    root = tmp_path / "active"
    data = root / "demo.sqlite"
    now = 200000
    key = secrets.token_bytes(32)
    initialize(data, key, now)
    archive.write_once(root / "identity", key)
    with transaction(data) as db:
        pricing.set_manual_rate(db, "200000", "test", now)
        pricing.set_product(db, "stars", {"profit": "0"}, "test", now)
        challenge, code = auth.start(db, key, "09" + "0" * 9, "local", "sample", now)
        session = auth.verify(db, key, challenge, code, "sample", now)
        customer = auth.user(db, key, session, now)["id"]
        auth.profile(db, key, session, "آوا", "نمونه", now)
        quote = quotes.create(
            db, b"test", customer, "stars", 75, "sample_user", False, now
        )
        identifier = quotes.confirm(db, b"test", customer, quote["id"], now)["order"][
            "id"
        ]
        stream = io.BytesIO()
        Image.new("RGB", (100, 100), "cyan").save(stream, format="PNG")
        orders.attach(db, customer, identifier, stream.getvalue(), now)
        original = orders.receipt(db, customer, identifier, now=now)
        db.execute("PRAGMA user_version=1")
    backup = tmp_path / "backup"
    destination = tmp_path / "fresh"
    destination.mkdir(mode=0o700)
    vault = tmp_path / "private"
    vault.mkdir(mode=0o700)
    secret = vault / "recovery"
    archive.backup(root, backup, secret, now)
    assert b"SQLite" not in backup.read_bytes() and key not in backup.read_bytes()
    with pytest.raises(ValueError):
        archive.restore(backup, secret, destination, now + archive.LIFETIME)
    assert archive.restore(backup, secret, destination, now + 1) == key
    with pytest.raises(FileExistsError):
        archive.restore(backup, secret, destination, now + 1)
    with transaction(destination / "demo.sqlite") as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 2
        for table in ("auth_sessions", "auth_challenges", "quotes"):
            assert db.execute("SELECT COUNT(*) FROM " + table).fetchone()[0] == 0
        assert orders.receipt(db, customer, identifier, now=now + 1) == original
        assert orders.get(db, customer, identifier)["price"] == 225000
        assert pricing.settings(db)["products"]["stars"]["profit"] == "0"
        ch, otp = auth.start(db, key, "09" + "0" * 9, "local", "next", now + 5)
        token = auth.verify(db, key, ch, otp, "next", now + 5)
        assert auth.user(db, key, token, now + 5)["first"] == "آوا"
    with transaction(data) as db:
        assert auth.user(db, key, session, now)["id"] == customer
    broken = tmp_path / "broken"
    broken.write_bytes(backup.read_bytes()[:-1])
    with pytest.raises(InvalidTag):
        archive.restore(broken, secret, destination, now)
