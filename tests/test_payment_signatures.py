import hashlib
import hmac
from unittest.mock import patch

from pydantic import SecretStr

from app.payment_signatures import valid_return, valid_webhook


def test_return_signature() -> None:
    secret = SecretStr("rds_example")
    sig = hmac.new(b"rds_example", b"pay_123.succeeded", hashlib.sha256).hexdigest()
    assert valid_return("pay_123", "succeeded", sig.upper(), secret)
    assert not valid_return("pay_124", "succeeded", sig, secret)
    assert not valid_return("pay_123", "expired", sig, secret)
    assert not valid_return("pay_123", "succeeded", "غلط", secret)
    assert not valid_return("pay_123", "succeeded", sig, SecretStr(""))


def test_webhook_signature() -> None:
    secret = SecretStr("whsec_example")
    body = b'{"a": 1}'
    sig = hmac.new(b"whsec_example", b"1793000000." + body, hashlib.sha256).hexdigest()
    header = f"t=1793000000,v1={sig}"
    with patch("app.payment_signatures.time.time", return_value=1793000000):
        assert valid_webhook(body, header, secret)
        assert not valid_webhook(b'{"a":1}', header, secret)
        assert not valid_webhook(body, header, SecretStr("whsec_other"))
        assert not valid_webhook(body, header + ",t=1793000000", secret)
        assert not valid_webhook(body, f"v1={sig}", secret)
        assert not valid_webhook(body, "t=1793000000", secret)
        assert not valid_webhook(body, header.replace(sig, sig.upper()), secret)
    for offset in (-301, -300, 300, 301):
        now = 1793000000 + offset
        with patch("app.payment_signatures.time.time", return_value=now):
            assert valid_webhook(body, header, secret) == (abs(offset) <= 300)
