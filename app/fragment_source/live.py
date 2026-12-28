"""تطبیق صفحه تازه با هویت تاییدشده و نشست محدود به همان حساب."""

import json
import re
from hashlib import sha256

from app.fragment_source import account_id, decode_response, telegram_user_id
from app.fragment_source.oauth import OAuthError
from app.fragment_source.session import Identity
from app.fragment_source.transport import Wire


def _wallet(html: bytes) -> dict[str, object]:
    text = html.decode("utf-8")
    marker = "Wallet.init("
    if re.search(r"state\.unAuth\s*=\s*true\b", text):
        raise OAuthError("fragment_logged_out")
    if text.count(marker) != 1:
        raise ValueError
    raw = text.partition(marker)[2].lstrip()
    _, end = json.JSONDecoder().raw_decode(raw)
    if not raw[end:].lstrip().startswith(")"):
        raise ValueError
    return decode_response(raw[:end].encode())


_STATE_ID = re.compile(rb"""(['"]?)([0-9]{1,16})\1\s*;""")


def _page_ids(html: bytes, wallet: dict[str, object]) -> list[int]:
    values = [wallet[k] for k in ("telegram_id", "user_id") if k in wallet]
    for match in re.finditer(rb"\bstate\.(?:telegramId|userId)\s*=(?!=)\s*", html):
        value = _STATE_ID.match(html, match.end())
        if value is None:
            raise OAuthError("fragment_page_account")
        values.append(value[2].decode("ascii"))
    try:
        return [telegram_user_id(v) for v in values]
    except ValueError:
        raise OAuthError("fragment_page_account") from None


class LiveIdentity:
    """ورود با OAuth امضاشده یا شناسه صریح صفحه، بازگشت فقط با همان اعتبارنامه."""

    def __init__(self, identity: Identity, wire: Wire, binding: str = "") -> None:
        self.identity = identity
        self.wire = wire
        self.binding = binding
        self.oauth_verified = False

    def __call__(self, html: bytes) -> tuple[int, str] | None:
        try:
            wallet = _wallet(html)
        except OAuthError:
            raise
        except (ValueError, RecursionError, TypeError):
            raise OAuthError("fragment_page_format") from None
        if wallet.get("logged_in") is not True:
            raise OAuthError("fragment_logged_out")
        address = wallet.get("address")
        if wallet.get("version") != 2 or not isinstance(address, str):
            raise OAuthError("fragment_page_wallet")
        try:
            same_wallet = account_id(address) == account_id(self.identity.payer.address)
        except ValueError:
            raise OAuthError("fragment_page_wallet") from None
        if not same_wallet:
            raise OAuthError("fragment_page_wallet")
        ids = _page_ids(html, wallet)
        if any(i != self.identity.telegram_id for i in ids):
            raise OAuthError("fragment_page_account")
        token = self.wire.cookies.get("stel_token")
        if not token or not token.isascii():
            raise OAuthError("fragment_login_cookie")
        current = sha256(token.encode("ascii")).hexdigest()
        # در صفحه بدون شناسه، فقط همان توکن تاییدشده با حساب عددی قابل قبول است.
        if self.binding:
            if current != self.binding:
                raise OAuthError("fragment_binding")
        elif not (ids or self.oauth_verified):
            raise OAuthError("fragment_binding")
        self.binding = current
        return self.identity.telegram_id, self.identity.payer.address
