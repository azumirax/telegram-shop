"""بررسی اصالت پیام بزن به کارت. هیچ نتیجه‌ای مجوز شارژ کیف پول نیست."""

import hmac
import re
import time

from pydantic import SecretStr


def valid_return(payment: str, status: str, signature: str, secret: SecretStr) -> bool:
    """ورودی‌ها باید از پارامترهای یکتای بازگشت استخراج شوند."""
    key = secret.get_secret_value()
    if (
        not key.startswith("rds_")
        or len(key) <= 4
        or not re.fullmatch(r"pay_[A-Za-z0-9_-]+", payment)
        or not re.fullmatch(r"[a-z_]+", status)
        or not re.fullmatch(r"[0-9a-fA-F]{64}", signature)
    ):
        return False
    message = f"{payment}.{status}".encode()
    expected = hmac.digest(key.encode(), message, "sha256").hex()
    return hmac.compare_digest(expected, signature.lower())


def valid_webhook(body: bytes, header: str, secret: SecretStr) -> bool:
    """بدنه خام پیش از پردازش JSON و راز همان نقطه دریافت بررسی شوند."""
    key = secret.get_secret_value()
    if not key.startswith("whsec_") or len(key) <= 6 or not header.isascii():
        return False
    timestamp = ""
    signatures = []
    for part in header.split(","):
        name, sep, value = part.strip().partition("=")
        if not sep or not value:
            return False
        if name == "t":
            if timestamp or not re.fullmatch(r"[0-9]{1,12}", value):
                return False
            timestamp = value
        elif name == "v1" and re.fullmatch(r"[0-9a-f]{64}", value):
            signatures.append(value)
    if not timestamp or not signatures or abs(int(time.time()) - int(timestamp)) > 300:
        return False
    message = timestamp.encode() + b"." + body
    expected = hmac.digest(key.encode(), message, "sha256").hex()
    return any(hmac.compare_digest(expected, value) for value in signatures)
