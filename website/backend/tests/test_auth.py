import secrets
import sqlite3
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from threading import Barrier

import pytest

from starino import auth
from starino.errors import Problem

MOBILE = "09" + "0" * 9
SOURCE = "test-origin"
SCOPE = "browser-a"
KEY = secrets.token_bytes(32)
PERSIAN = str.maketrans("0123456789", "۰۱۲۳۴۵۶۷۸۹")
ARABIC = str.maketrans("0123456789", "٠١٢٣٤٥٦٧٨٩")


def connect(path: Path) -> sqlite3.Connection:
    db = sqlite3.connect(path, isolation_level=None)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys=ON")
    return db


@pytest.fixture
def db(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    with closing(connect(tmp_path / "auth.sqlite")) as connection:
        connection.executescript(auth.SCHEMA)
        connection.execute("BEGIN IMMEDIATE")
        yield connection


def login(db: sqlite3.Connection, scope: str = SCOPE, now: int = 0) -> str:
    proof = auth.start(db, KEY, MOBILE, SOURCE, scope, now)
    return auth.verify(db, KEY, *proof, scope, now)


def test_repeat_customer_and_sessions(db: sqlite3.Connection) -> None:
    token = login(db)
    initial = auth.user(db, KEY, token, 0)
    assert initial["first"] == initial["last"] == ""
    for invalid in ("  ", "x", "آوا۷", "درج\u202eنام"):
        with pytest.raises(Problem):
            auth.profile(db, KEY, token, invalid, "نمونه", 1)
    auth.profile(db, KEY, token, "  آوا ", "نمونه", 1)
    auth.profile(db, KEY, token, "آوا", "نمونه", 2)
    with pytest.raises(Problem, match="قبلاً"):
        auth.profile(db, KEY, token, "دوم", "نمونه", 3)
    canonical = "+98" + MOBILE[1:]
    proof = auth.start(db, KEY, canonical.translate(ARABIC), SOURCE, "browser-b", 60)
    other = auth.verify(db, KEY, *proof, "browser-b", 60)
    assert other != token
    info = auth.user(db, KEY, other, 60)
    assert info == {**initial, "first": "آوا", "last": "نمونه"}
    assert auth.user(db, KEY, token, 60) == info
    rotated = login(db, now=120)
    assert rotated != token
    with pytest.raises(Problem) as error:
        auth.user(db, KEY, token, 120)
    assert error.value.status == 401
    auth.logout(db, KEY, other)
    auth.logout(db, KEY, other)
    with pytest.raises(Problem):
        auth.user(db, KEY, other, 121)
    assert auth.user(db, KEY, rotated, 120 + auth.SESSION_TTL - 1) == info
    with pytest.raises(Problem):
        auth.user(db, KEY, rotated, 120 + auth.SESSION_TTL)


@pytest.mark.parametrize(
    "mobile", ["", MOBILE[1:], "021" + "0" * 8, "0" + MOBILE, MOBILE + "!", MOBILE[:-1]]
)
def test_bad_mobile(db: sqlite3.Connection, mobile: str) -> None:
    with pytest.raises(Problem) as error:
        auth.start(db, KEY, mobile, SOURCE, SCOPE, 0)
    assert error.value.code == "invalid_mobile"
    assert not db.execute("SELECT * FROM auth_challenges").fetchall()


def test_zero_prefix_and_scope(
    db: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(secrets, "randbelow", lambda bound: 7)
    mobile = "0098 " + MOBILE[1:4] + "-" + MOBILE[4:]
    proof = auth.start(db, KEY, mobile.translate(PERSIAN), SOURCE, SCOPE, 0)
    challenge, code = proof
    assert len(code) == 6 and code.startswith("0")
    with pytest.raises(Problem) as error:
        auth.verify(db, KEY, *proof, "different", 10)
    assert not error.value.persist
    auth.verify(db, KEY, challenge, code.translate(PERSIAN), SCOPE, 119)
    with pytest.raises(Problem):
        auth.verify(db, KEY, *proof, SCOPE, 119)


def test_wrong_attempts_survive_commit(db: sqlite3.Connection) -> None:
    challenge, code = auth.start(db, KEY, MOBILE, SOURCE, SCOPE, 0)
    db.commit()
    wrong = str((int(code) + 1) % 1_000_000).zfill(6)
    for i in range(5):
        db.execute("BEGIN IMMEDIATE")
        with pytest.raises(Problem) as error:
            auth.verify(db, KEY, challenge, wrong if i else "?", SCOPE, i)
        assert error.value.persist
        assert error.value.code == ("otp_exhausted" if i == 4 else "wrong_code")
        db.commit()
    db.execute("BEGIN IMMEDIATE")
    with pytest.raises(Problem):
        auth.verify(db, KEY, challenge, code, SCOPE, 5)
    row = db.execute("SELECT code_tag, mobile FROM auth_challenges").fetchone()
    assert row["code_tag"] is None and row["mobile"] is None
    assert not db.execute("SELECT * FROM auth_customers").fetchall()


def test_resend_and_expiry(db: sqlite3.Connection) -> None:
    old = auth.start(db, KEY, MOBILE, SOURCE, SCOPE, 0)
    with pytest.raises(Problem) as error:
        auth.start(db, KEY, MOBILE.translate(ARABIC), "other", SCOPE, 59)
    assert error.value.code == "otp_wait"
    with pytest.raises(Problem) as error:
        auth.start(db, KEY, MOBILE[:-1] + "1", SOURCE, "new", 59)
    assert error.value.code == "otp_wait"
    new = auth.start(db, KEY, MOBILE, SOURCE, SCOPE, 60)
    with pytest.raises(Problem):
        auth.verify(db, KEY, *old, SCOPE, 61)
    with pytest.raises(Problem) as error:
        auth.verify(db, KEY, *new, SCOPE, 180)
    assert error.value.code == "otp_expired" and error.value.persist
    changed = auth.start(db, KEY, MOBILE, SOURCE, SCOPE, 200)
    auth.start(db, KEY, MOBILE[:-1] + "1", SOURCE, SCOPE, 260)
    with pytest.raises(Problem):
        auth.verify(db, KEY, *changed, SCOPE, 260)


@pytest.mark.parametrize("same_mobile", [True, False])
def test_limits_independent(db: sqlite3.Connection, same_mobile: bool) -> None:
    def identify(i: int) -> tuple[str, str]:
        if same_mobile:
            return MOBILE, SOURCE + str(i)
        return MOBILE[:-1] + str(i), SOURCE

    for i in range(5):
        auth.start(db, KEY, *identify(i), SCOPE, 60 * i)
    with pytest.raises(Problem) as error:
        auth.start(db, KEY, *identify(5), SCOPE, 3599)
    assert error.value.code == "otp_limit"
    auth.start(db, KEY, *identify(5), SCOPE, 3600)
    assert db.execute("SELECT count(*) FROM auth_challenges").fetchone()[0] == 5


def test_sensitive_data_and_tamper(db: sqlite3.Connection) -> None:
    proof = auth.start(db, KEY, MOBILE, SOURCE, SCOPE, 0)
    row = db.execute("SELECT * FROM auth_challenges").fetchone()
    assert len(row["code_tag"]) == len(row["phone_tag"]) == 32
    assert row["code_tag"] != row["phone_tag"] and row["mobile"] != MOBILE.encode()
    token = auth.verify(db, KEY, *proof, SCOPE, 1)
    auth.profile(db, KEY, token, "آوا", "نمونه", 2)
    visible = auth.user(db, KEY, token, 2)
    assert visible["mobile"].endswith(MOBILE[-4:]) and "•" in visible["mobile"]
    assert db.in_transaction
    db.commit()
    snapshot = db.serialize()
    for secret in (MOBILE, "+98" + MOBILE[1:], SCOPE, SOURCE, token, "آوا", "نمونه"):
        assert secret.encode() not in snapshot
    db.execute("BEGIN IMMEDIATE")
    db.execute("UPDATE auth_customers SET details=zeroblob(32)")
    with pytest.raises(Problem) as error:
        auth.user(db, KEY, token, 3)
    assert error.value.code == "identity_unavailable"


def test_concurrent_consumption(db: sqlite3.Connection, tmp_path: Path) -> None:
    proof = auth.start(db, KEY, MOBILE, SOURCE, SCOPE, 0)
    db.commit()
    ready = Barrier(2, timeout=5)

    def verify_once() -> str:
        with closing(connect(tmp_path / "auth.sqlite")) as other, other:
            ready.wait()
            other.execute("BEGIN IMMEDIATE")
            try:
                auth.verify(other, KEY, *proof, SCOPE, 1)
            except Problem as exc:
                return exc.code
            return "success"

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(verify_once) for _ in range(2)]
        assert sorted(f.result() for f in futures) == ["invalid_challenge", "success"]
    assert db.execute("SELECT count(*) FROM auth_customers").fetchone()[0] == 1
    assert db.execute("SELECT count(*) FROM auth_sessions").fetchone()[0] == 1
