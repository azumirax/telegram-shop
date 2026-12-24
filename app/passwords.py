import asyncio
import hashlib
import hmac
import re
import secrets


def _derive(password: str, salt: bytes) -> bytes | None:
    if type(password) is not str or not password:
        return None
    try:
        data = password.encode("utf-8")
    except UnicodeEncodeError:
        return None
    return hashlib.scrypt(
        data, salt=salt, n=2**15, r=8, p=3, maxmem=64 * 1024**2, dklen=32
    )


def hash_password(password: str) -> str:
    """برای تعیین رمز در محیط آفلاین استفاده شود."""
    salt = secrets.token_bytes(16)
    digest = _derive(password, salt)
    if digest is None:
        raise ValueError("Invalid password input")
    return f"s1:{salt.hex()}:{digest.hex()}"


async def verify_password(password: str, encoded: str) -> bool:
    """پیش از فراخوانی، نرخ درخواست را محدود کنید و برای کاربر ناشناس هش ساختگی بدهید."""
    if type(encoded) is not str:
        return False
    match = re.fullmatch(r"s1:([0-9a-f]{32}):([0-9a-f]{64})", encoded)
    if match is None:
        return False
    salt, expected = (bytes.fromhex(field) for field in match.groups())
    actual = await asyncio.to_thread(_derive, password, salt)
    return actual is not None and hmac.compare_digest(actual, expected)
