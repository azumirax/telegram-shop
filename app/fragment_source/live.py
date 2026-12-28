"""تطبیق صفحه تازه با هویت تاییدشده و نشست محدود به همان حساب."""

import json
import re
from hashlib import sha256

from app.fragment_source import account_id, decode_response
from app.fragment_source.oauth import OAuthError
from app.fragment_source.session import Identity
from app.fragment_source.transport import Wire


def _wallet(html: bytes) -> dict[str, object]:
    text = html.decode("utf-8")
    marker = "Wallet.init("
    if text.count(marker) != 1 or re.search(r"state\.unAuth\s*=\s*true\b", text):
        raise ValueError
    raw = text.partition(marker)[2].lstrip()
    _, end = json.JSONDecoder().raw_decode(raw)
    if not raw[end:].lstrip().startswith(")"):
        raise ValueError
    return decode_response(raw[:end].encode())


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
            address = wallet.get("address")
            if (
                wallet.get("logged_in") is not True
                or wallet.get("version") != 2
                or not isinstance(address, str)
                or account_id(address) != account_id(self.identity.payer.address)
            ):
                raise ValueError
            ids = [wallet[k] for k in ("telegram_id", "user_id") if k in wallet]
            ids.extend(
                int(s)
                for s in re.findall(
                    rb"\bstate\.(?:telegramId|userId)\s*=\s*([0-9]+)\s*;", html
                )
            )
            if any(type(i) is not int or i != self.identity.telegram_id for i in ids):
                raise ValueError
            current = sha256(
                self.wire.cookies["stel_token"].encode("ascii")
            ).hexdigest()
            # در صفحه بدون شناسه، فقط همان توکن تاییدشده با حساب عددی قابل قبول است.
            if self.binding:
                if current != self.binding:
                    raise OAuthError("fragment_binding")
            elif not (ids or self.oauth_verified):
                raise OAuthError("fragment_binding")
            self.binding = current
            return self.identity.telegram_id, self.identity.payer.address
        except OAuthError:
            raise
        except (ValueError, KeyError, RecursionError, TypeError):
            raise OAuthError("fragment_identity") from None
