import base64
import json
import time
from unittest.mock import Mock

import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from app.fragment_source.client import Payer
from app.fragment_source.connection import Unavailable
from app.fragment_source.live import LiveIdentity
from app.fragment_source.oauth import OAuthError, _result
from app.fragment_source.prices import display_price, quantity_price
from app.fragment_source.session import Identity
from app.fragment_source.transport import Wire


@pytest.mark.parametrize("months", [3, 6, 12])
def test_exact_price_of_selected_product(months: int) -> None:
    row = f'<label class="tm-form-radio-item"><input name="months" type="radio" value="{months}"><div class="icon-ton">12<span class="mini-frac">.051</span></div></label>'.encode()
    stars = b'<label class="tm-form-radio-item"><input name="stars" type="radio" value="50"><div class="icon-usd">0.75</div><div class="icon-ton">1.25</div></label>'
    assert display_price(row + stars, "stars", 50) == 1250000000
    assert display_price(row + stars, "premium", months) == 12051000000
    for wrong in (
        row + row,
        stars,
        row.replace(b'radio"', b'radio" disabled'),
        row.replace(b"icon-ton", b"other"),
        row.replace(b".051", b".0000000001"),
    ):
        with pytest.raises(Unavailable):
            display_price(wrong, "premium", months)


def test_quantity_price() -> None:
    html = '<span class="icon-ton">5<span class="mini-frac">.125</span></span>'
    assert quantity_price({"cur_price": html}, 250) == 5125000000
    invalid: tuple[dict[str, object], ...] = (
        {"quantity": 251, "cur_price": html},
        {"cur_price": html + html},
        {"cur_price": html[:-7]},
        {"cur_price": html.replace("ton", "usd")},
    )
    for value in invalid:
        with pytest.raises(Unavailable):
            quantity_price(value, 250)


def _encode(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).decode().rstrip("=")


def test_telegram_issuer_and_signature() -> None:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pub = key.public_key().public_numbers()
    jwks = json.dumps(
        {
            "keys": [
                {
                    "kid": "test",
                    "alg": "RS256",
                    "kty": "RSA",
                    "e": _encode(pub.e.to_bytes(3)),
                    "n": _encode(pub.n.to_bytes(256)),
                }
            ]
        }
    ).encode()
    now = int(time.time())
    header = _encode(b'{"kid":"test","alg":"RS256"}')

    def result(**overrides: object) -> bytes:
        claims = {
            "aud": "5444323279",
            "iss": "https://oauth.telegram.org",
            "iat": now,
            "exp": now + 60,
            "id": 123,
            **overrides,
        }
        body = header + "." + _encode(json.dumps(claims).encode())
        sig = key.sign(body.encode(), padding.PKCS1v15(), hashes.SHA256())
        return (
            b"tgAuthResult="
            + _encode(
                json.dumps({"id_token": body + "." + _encode(sig)}).encode()
            ).encode()
        )

    good = result()
    assert _result(good, jwks, 123, now)
    for body in (
        result(id=124),
        result(aud="other"),
        result(iss="elsewhere"),
        result(exp=now),
        good + good,
        result(iat=now - 60),
    ):
        with pytest.raises(Unavailable, match="session"):
            _result(body, jwks, 123, now)
    with pytest.raises(Unavailable):
        _result(good, jwks.replace(b"AQAB", b"AQAD"), 123, now)


def test_fresh_page_and_oauth_bound_cookie() -> None:
    payer = Payer("0:" + "ab" * 32, "fe" * 32, "YQ==")
    wire = Mock(spec=Wire)
    wire.cookies = {"stel_token": "demo"}
    live = LiveIdentity(Identity(123, payer), wire)
    wallet = {"logged_in": True, "address": payer.address, "version": 2}

    def page(**changed: object) -> bytes:
        return ("Wallet.init(" + json.dumps({**wallet, **changed}) + ")").encode()

    with pytest.raises(Unavailable):
        live(page())
    live.oauth_verified = True
    assert live(page()) == (123, payer.address)
    restored = LiveIdentity(live.identity, wire, live.binding)
    assert restored(page()) == (123, payer.address)
    for html in (
        page() + page(),
        page(logged_in=False),
        page(user_id=321),
        page(address="0:" + "ac" * 32),
        b"state.unAuth = true;" + page(),
    ):
        with pytest.raises(Unavailable):
            restored(html)
    assert restored(
        b'Aj.state.userId = "123";' + page(telegram_id="123", user_id=123)
    ) == (123, payer.address)
    for text, code in [
        (page(user_id="0123"), "fragment_page_account"),
        (page(telegram_id="123", user_id="124"), "fragment_page_account"),
        (b"Aj.state.telegramId = '124';" + page(), "fragment_page_account"),
        (b"Aj.state.userId = false;" + page(), "fragment_page_account"),
        (b"Aj.state.userId = 124;" + page(user_id=123), "fragment_page_account"),
        (page(user_id=True), "fragment_page_account"),
        (page(address=False), "fragment_page_wallet"),
        (page(version=1), "fragment_page_wallet"),
        (page(logged_in=False), "fragment_logged_out"),
        (page() + page(), "fragment_page_format"),
    ]:
        with pytest.raises(OAuthError) as exc:
            restored(text)
        assert exc.value.code == code
    wire.cookies["stel_token"] = "other"
    with pytest.raises(Unavailable):
        restored(page())
