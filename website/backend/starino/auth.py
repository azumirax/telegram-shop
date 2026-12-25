"""هویت مستقل وب در تراکنش BEGIN IMMEDIATE فراخواننده. ارسال فقط شبیه‌سازی است."""

import hmac
import re
import secrets
import sqlite3
import unicodedata

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from .errors import Problem

OTP_TTL = 120
RESEND_AFTER = 60
MAX_ATTEMPTS = 5
HOURLY_LIMIT = 5
SESSION_TTL = 86400
_DIGITS = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")

SCHEMA = """
CREATE TABLE IF NOT EXISTS auth_customers (
    id TEXT PRIMARY KEY NOT NULL,
    phone_tag BLOB NOT NULL UNIQUE,
    details BLOB NOT NULL,
    created INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS auth_challenges (
    id TEXT PRIMARY KEY NOT NULL,
    scope_tag BLOB NOT NULL,
    origin_tag BLOB NOT NULL,
    phone_tag BLOB NOT NULL,
    mobile BLOB,
    code_tag BLOB,
    issued INTEGER NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS auth_phone_time ON auth_challenges(phone_tag, issued);
CREATE INDEX IF NOT EXISTS auth_origin_time ON auth_challenges(origin_tag, issued);
CREATE INDEX IF NOT EXISTS auth_issued ON auth_challenges(issued);
CREATE TABLE IF NOT EXISTS auth_sessions (
    token_tag BLOB PRIMARY KEY NOT NULL,
    scope_tag BLOB NOT NULL UNIQUE,
    customer TEXT NOT NULL REFERENCES auth_customers(id),
    expires INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS auth_expires ON auth_sessions(expires);
"""


def _derive(key: bytes, purpose: bytes) -> bytes:
    if len(key) != 32:
        raise ValueError("کلید هویت وب باید ۳۲ بایت باشد.")
    return hmac.digest(key, b"starino/auth/v1/" + purpose, "sha256")


def _tag(key: bytes, purpose: bytes, value: str) -> bytes:
    return hmac.digest(_derive(key, purpose), value.encode(), "sha256")


def _seal(key: bytes, context: str, data: str) -> bytes:
    nonce = secrets.token_bytes(12)
    cipher = AESGCM(_derive(key, b"encryption"))
    return nonce + cipher.encrypt(nonce, data.encode(), context.encode())


def _open(key: bytes, context: str, data: bytes) -> str:
    cipher = AESGCM(_derive(key, b"encryption"))
    try:
        return cipher.decrypt(data[:12], data[12:], context.encode()).decode()
    except (ValueError, InvalidTag):
        raise Problem(
            503, "identity_unavailable", "بررسی مشخصات فعلاً ممکن نیست."
        ) from None


def _phone(value: str) -> str:
    digits = value.strip().translate(_DIGITS)
    digits = re.sub(r"(?<=[0-9])[ -]+(?=[0-9])", "", digits)
    match = re.fullmatch(r"(?:0|(?:\+|00)?98)(9[0-9]{9})", digits)
    if not match:
        raise Problem(422, "invalid_mobile", "شماره موبایل ایران را درست وارد کنید.")
    return "+98" + match[1]


def _limit(db: sqlite3.Connection, phone: bytes, origin: bytes, now: int) -> None:
    row = db.execute(
        """SELECT count(*) FILTER(WHERE phone_tag=:phone) AS per_phone,
                  count(*) FILTER(WHERE origin_tag=:origin) AS per_origin,
                  max(issued) AS latest
           FROM auth_challenges
           WHERE issued > :since AND (phone_tag=:phone OR origin_tag=:origin)""",
        {"phone": phone, "origin": origin, "since": now - 3600},
    ).fetchone()
    if max(row["per_phone"], row["per_origin"]) >= HOURLY_LIMIT:
        raise Problem(429, "otp_limit", "تعداد درخواست‌ها زیاد است. بعداً تلاش کنید.")
    if row["latest"] is not None and row["latest"] + RESEND_AFTER > now:
        raise Problem(429, "otp_wait", "بین دو درخواست کد یک دقیقه صبر کنید.")


def start(
    db: sqlite3.Connection, key: bytes, mobile: str, origin: str, scope: str, now: int
) -> tuple[str, str]:
    """کد بازگشتی فقط برای فرستنده ساختگی است و نباید در پاسخ وب یا لاگ بیاید."""
    if not scope or not origin:
        raise Problem(400, "invalid_context", "صفحه ورود را دوباره باز کنید.")
    number = _phone(mobile)
    phone = _tag(key, b"phone", number)
    source = _tag(key, b"origin", origin)
    browser = _tag(key, b"scope", scope)
    _limit(db, phone, source, now)
    # سوابق محدودیت تا یک ساعت می‌مانند، حتی پس از ابطال یا مصرف کد.
    db.execute("DELETE FROM auth_challenges WHERE issued<=?", (now - 3600,))
    db.execute("DELETE FROM auth_sessions WHERE expires<=?", (now,))
    db.execute(
        """UPDATE auth_challenges SET code_tag=NULL, mobile=NULL
           WHERE code_tag IS NOT NULL AND (phone_tag=? OR scope_tag=? OR issued<=?)""",
        (phone, browser, now - OTP_TTL),
    )
    challenge = secrets.token_urlsafe(24)
    code = f"{secrets.randbelow(1_000_000):06d}"
    db.execute(
        """INSERT INTO auth_challenges
           (id, scope_tag, origin_tag, phone_tag, mobile, code_tag, issued)
           VALUES (?,?,?,?,?,?,?)""",
        (
            challenge,
            browser,
            source,
            phone,
            _seal(key, "challenge:" + challenge, number),
            _tag(key, b"otp", challenge + ":" + code),
            now,
        ),
    )
    return challenge, code


def _consume(
    db: sqlite3.Connection,
    key: bytes,
    challenge: str,
    code: str,
    browser: bytes,
    now: int,
) -> tuple[str, bytes]:
    row = db.execute(
        "SELECT * FROM auth_challenges WHERE id=? AND scope_tag=? AND code_tag IS NOT NULL",
        (challenge, browser),
    ).fetchone()
    if not row:
        raise Problem(400, "invalid_challenge", "این کد معتبر نیست. کد تازه بگیرید.")
    expired = now >= row["issued"] + OTP_TTL
    digits = code.strip().translate(_DIGITS)
    correct = re.fullmatch(r"[0-9]{6}", digits) and hmac.compare_digest(
        _tag(key, b"otp", challenge + ":" + digits), row["code_tag"]
    )
    attempts = row["attempts"] + int(not correct)
    if expired or correct or attempts >= MAX_ATTEMPTS:
        db.execute(
            "UPDATE auth_challenges SET code_tag=NULL, mobile=NULL WHERE id=?",
            (challenge,),
        )
    if expired:
        raise Problem(
            400, "otp_expired", "اعتبار کد تمام شد. کد تازه بگیرید.", persist=True
        )
    if not correct:
        db.execute(
            "UPDATE auth_challenges SET attempts=? WHERE id=?", (attempts, challenge)
        )
        if attempts >= MAX_ATTEMPTS:
            raise Problem(
                429,
                "otp_exhausted",
                "پنج تلاش ناموفق بود. کد تازه بگیرید.",
                persist=True,
            )
        raise Problem(400, "wrong_code", "کد شش‌رقمی درست نیست.", persist=True)

    number = _open(key, "challenge:" + challenge, row["mobile"])
    phone = _tag(key, b"phone", number)
    if not hmac.compare_digest(phone, row["phone_tag"]):
        raise Problem(503, "identity_unavailable", "بررسی شماره فعلاً ممکن نیست.")
    return number, phone


def verify(
    db: sqlite3.Connection, key: bytes, challenge: str, code: str, scope: str, now: int
) -> str:
    browser = _tag(key, b"scope", scope)
    number, phone = _consume(db, key, challenge, code, browser, now)
    existing = db.execute(
        "SELECT id, details FROM auth_customers WHERE phone_tag=?", (phone,)
    ).fetchone()
    if existing:
        customer = existing["id"]
        stored = _open(key, "customer:" + customer, existing["details"])
        if not hmac.compare_digest(stored.split("\n", 1)[0], number):
            raise Problem(503, "identity_unavailable", "بررسی شماره فعلاً ممکن نیست.")
    else:
        customer = secrets.token_urlsafe(16)
        details = _seal(key, "customer:" + customer, number + "\n\n")
        db.execute(
            "INSERT INTO auth_customers(id, phone_tag, details, created) VALUES (?,?,?,?)",
            (customer, phone, details, now),
        )
    token = secrets.token_urlsafe(32)
    db.execute("DELETE FROM auth_sessions WHERE scope_tag=?", (browser,))
    db.execute(
        "INSERT INTO auth_sessions(token_tag, scope_tag, customer, expires) VALUES (?,?,?,?)",
        (_tag(key, b"token", token), browser, customer, now + SESSION_TTL),
    )
    return token


def _identity(
    db: sqlite3.Connection, key: bytes, token: str, now: int
) -> tuple[str, str, str, str]:
    row = db.execute(
        """SELECT c.id, c.details FROM auth_sessions s
           JOIN auth_customers c ON c.id=s.customer
           WHERE s.token_tag=? AND s.expires>?""",
        (_tag(key, b"token", token), now),
    ).fetchone()
    if not row:
        raise Problem(401, "login_required", "ابتدا وارد حساب خود شوید.")
    customer: str = row["id"]
    mobile, first, last = _open(key, "customer:" + customer, row["details"]).split("\n")
    return customer, mobile, first, last


def user(db: sqlite3.Connection, key: bytes, token: str, now: int) -> dict[str, str]:
    customer, number, first, last = _identity(db, key, token, now)
    return {
        "id": customer,
        "first": first,
        "last": last,
        "mobile": "09•• ••• " + number[-4:],
    }


def _name(raw: str, maximum: int) -> str:
    name = " ".join(unicodedata.normalize("NFC", raw).split())
    if (
        not 2 <= len(name) <= maximum
        or not name[0].isalpha()
        or not name[-1].isalpha()
        or any(
            not (ch.isalpha() or unicodedata.category(ch) == "Mn" or ch in " .'-\u200c")
            for ch in name
        )
    ):
        raise Problem(422, "invalid_name", "نام و نام خانوادگی را با حروف کامل کنید.")
    return name


def profile(
    db: sqlite3.Connection, key: bytes, token: str, first: str, last: str, now: int
) -> None:
    customer, mobile, old_first, old_last = _identity(db, key, token, now)
    first, last = _name(first, 40), _name(last, 60)
    if old_first:
        if (old_first, old_last) != (first, last):
            raise Problem(409, "profile_complete", "اطلاعات حساب قبلاً تکمیل شده است.")
        return
    details = _seal(key, "customer:" + customer, f"{mobile}\n{first}\n{last}")
    db.execute("UPDATE auth_customers SET details=? WHERE id=?", (details, customer))


def logout(db: sqlite3.Connection, key: bytes, token: str) -> None:
    db.execute(
        "DELETE FROM auth_sessions WHERE token_tag=?", (_tag(key, b"token", token),)
    )
