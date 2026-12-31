"""تایید QR تلگرام بر اساس utils/auth.py نسخه ۱۴٫۷٫۰ و Telegram Login."""

import asyncio
import base64
import json
import logging
import re
import time
from collections.abc import Awaitable, Callable
from typing import Literal
from urllib.parse import quote, unquote_to_bytes, urlencode

import httpx
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from app.fragment_source import decode_response, telegram_user_id
from app.fragment_source.client import check_http_status
from app.fragment_source.connection import Unavailable
from app.fragment_source.transport import ROOT, Wire, _backoff

_ISSUER = "https://oauth.telegram.org"
_CLIENT = "5444323279"
_QUERY = urlencode(
    {
        "client_id": _CLIENT,
        "origin": ROOT[:-1],
        "return_to": ROOT,
        "scope": "openid profile telegram:bot_access",
        "redirect_uri": ROOT,
        "response_type": "post_message",
    }
)
type Display = Callable[[str], Awaitable[None]]


type OAuthCode = Literal[
    "oauth_qr",
    "oauth_status_format",
    "oauth_status_unknown",
    "oauth_refresh",
    "oauth_declined",
    "oauth_cancelled",
    "oauth_expired",
    "oauth_unauthorized",
    "oauth_result_missing",
    "oauth_result_ambiguous",
    "oauth_result_encoding",
    "oauth_envelope_string",
    "oauth_envelope_type",
    "oauth_envelope_json",
    "oauth_push_json",
    "oauth_message_fields",
    "oauth_message_format",
    "oauth_message_origin",
    "oauth_result_error",
    "oauth_result_format",
    "oauth_token_missing",
    "oauth_token_format",
    "oauth_algorithm",
    "oauth_key_id",
    "oauth_keys_format",
    "oauth_key_unknown",
    "oauth_key_ambiguous",
    "oauth_key_invalid",
    "oauth_signature",
    "oauth_issuer",
    "oauth_audience",
    "oauth_time_format",
    "oauth_clock",
    "oauth_before_login",
    "oauth_future",
    "oauth_token_expired",
    "oauth_not_yet_valid",
    "oauth_id_missing",
    "oauth_id_format",
    "oauth_id_type",
    "oauth_id_null",
    "oauth_id_range",
    "oauth_account",
    "oauth_user_mismatch",
    "fragment_login_format",
    "fragment_login_pending",
    "fragment_login_rejected",
    "fragment_login_cookie",
    "fragment_login_ack",
    "fragment_page_format",
    "fragment_logged_out",
    "fragment_page_wallet",
    "fragment_page_account",
    "fragment_identity",
    "fragment_binding",
]


class OAuthError(Unavailable):
    """فقط کد ثابت برای کنسول، با همان سیاست توقف و ابطال نشست."""

    def __init__(self, code: OAuthCode) -> None:
        super().__init__("session")
        self.code = code


def _decode(value: str) -> bytes:
    """اجزای JWT و کلید عمومی فقط Base64url بدون padding هستند."""
    if not re.fullmatch("[A-Za-z0-9_-]{1,16384}", value):
        raise ValueError
    raw = base64.b64decode(
        value + "=" * (-len(value) % 4), altchars=b"-_", validate=True
    )
    if base64.urlsafe_b64encode(raw).decode().rstrip("=") != value:
        raise ValueError
    return raw


def _envelope(encoded: str) -> dict[str, object]:
    # خود ظرف ورود با قطعات JWT فرق دارد. علامت + در اینجا فاصله نیست.
    try:
        if not re.fullmatch(r"(?:[A-Za-z0-9_-]+|[A-Za-z0-9+/]+)={0,2}", encoded):
            raise ValueError
        raw = base64.b64decode(
            encoded + "=" * (-len(encoded) % 4), altchars=b"-_", validate=True
        )
        canonical = base64.b64encode(raw).decode().replace("+", "-").replace("/", "_")
        if encoded.replace("+", "-").replace("/", "_") not in (
            canonical,
            canonical.rstrip("="),
        ):
            raise ValueError
        if raw[:3].lower() in (b"%7b", b"%22"):
            if re.search(rb"%(?![0-9a-fA-F]{2})", raw):
                raise ValueError
            raw = unquote_to_bytes(raw)
    except ValueError:
        raise OAuthError("oauth_result_encoding") from None
    return _payload(raw)


def _payload(raw: bytes) -> dict[str, object]:
    """فقط یک نتیجه کامل. JWT مستقل نیز باید از تمام کنترل‌های امضا بگذرد."""
    raw = raw.strip()
    if raw == b"false":
        raise OAuthError("oauth_result_error")
    if raw.startswith(b'"'):
        try:
            # فقط یک رشته JSON، نه تفسیر چندباره یا جست‌وجوی توکن در متن.
            raw = json.loads(raw.decode("utf-8")).encode("utf-8")
        except (ValueError, RecursionError):
            raise OAuthError("oauth_envelope_string") from None
    if re.fullmatch(rb"[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+", raw):
        return {"id_token": raw.decode("ascii")}
    if not raw.startswith(b"{"):
        raise OAuthError("oauth_envelope_type")
    try:
        return decode_response(raw)
    except ValueError:
        raise OAuthError("oauth_envelope_json") from None


def _message(obj: bytes) -> dict[str, object]:
    """فقط مقادیر صریح پیام تلگرام، بدون اجرای جاوااسکریپت."""
    try:
        return decode_response(obj)
    except ValueError:
        pass
    fields = obj[1:-1].strip().removesuffix(b",").split(b",")
    if len(fields) not in (2, 3):
        raise OAuthError("oauth_message_fields")
    message: dict[str, object] = {}
    for field in fields:
        match = re.fullmatch(
            rb"""\s*(['"]?)([A-Za-z_]+)\1\s*:\s*(.*?)\s*""", field, re.DOTALL
        )
        if not match:
            raise OAuthError("oauth_message_format")
        key, raw = match[2].decode(), match[3]
        if key not in {"event", "result", "origin"}:
            raise OAuthError("oauth_message_fields")
        if key in message:
            raise OAuthError("oauth_message_format")
        if key == "result" and raw == b"false":
            message[key] = False
            continue
        value = re.fullmatch(rb"""(['"])([^'"\r\n]*)\1""", raw)
        if not value or not value[2].isascii():
            raise OAuthError("oauth_message_format")
        message[key] = value[2].replace(rb"\/", b"/").decode("ascii")
    return message


def _extract(body: bytes) -> tuple[str | None, dict[str, object]]:
    """نتیجه آماده بالادست یا پیام کتابخانه رسمی. هیچ اسکریپتی اجرا نمی‌شود."""
    marker = b"tgAuthResult="
    if marker in body:
        matches = re.findall(
            rb"""(?<![\w])tgAuthResult=([^'"\s&#<>]{1,16390})(?=['"\s&#<>]|$)""", body
        )
        if body.count(marker) != 1:
            raise OAuthError("oauth_result_ambiguous")
        if not matches:
            raise OAuthError("oauth_result_encoding")
        try:
            encoded = unquote_to_bytes(matches[0]).decode("ascii")
        except UnicodeError:
            raise OAuthError("oauth_result_encoding") from None
        if len(encoded) > 16384:
            raise OAuthError("oauth_result_encoding")
        data = _envelope(encoded)
        # در حضور دو مسیر، نتیجه یا مقصد متناقض پذیرفته نمی‌شود.
        if b"auth_result" in body and _token(_post_message(body)) != _token(data):
            raise OAuthError("oauth_result_ambiguous")
        return encoded, data
    return None, _post_message(body)


def _post_message(body: bytes) -> dict[str, object]:
    # telegram-login.js فقط پیام auth_result را به callback تبدیل می‌کند.
    if body.strip().startswith(b"{"):
        try:
            return decode_response(body)
        except ValueError:
            if b"auth_result" not in body or not body.strip().endswith(b"}"):
                raise OAuthError("oauth_push_json") from None
            return _message(body.strip())
    messages = []
    for obj in re.findall(rb"\{[^{}]{1,16384}\}", body.replace(rb"\"", b'"')):
        if b"auth_result" not in obj:
            continue
        message = _message(obj)
        if message.get("event") == "auth_result":
            messages.append(message)
    if not messages:
        raise OAuthError("oauth_result_missing")
    if len(messages) != 1:
        raise OAuthError("oauth_result_ambiguous")
    return messages[0]


def _key(jwks: bytes, kid: str) -> rsa.RSAPublicKey:
    try:
        keys = decode_response(jwks).get("keys")
    except ValueError:
        raise OAuthError("oauth_keys_format") from None
    if not isinstance(keys, list) or not all(isinstance(k, dict) for k in keys):
        raise OAuthError("oauth_keys_format")
    matches = [k for k in keys if k.get("kid") == kid]
    if not matches:
        raise OAuthError("oauth_key_unknown")
    if len(matches) != 1:
        raise OAuthError("oauth_key_ambiguous")
    key = matches[0]
    if (
        key.get("kty") != "RSA"
        or key.get("alg") != "RS256"
        or key.get("use", "sig") != "sig"
        or key.get("key_ops", ["verify"]) != ["verify"]
    ):
        raise OAuthError("oauth_key_invalid")
    try:
        exponent, modulus = _decode(key["e"]), _decode(key["n"])
        if (
            not 256 <= len(modulus) <= 1024
            or len(exponent) > 8
            or not modulus[0]
            or not exponent[0]
        ):
            raise ValueError
        pub = rsa.RSAPublicNumbers(
            int.from_bytes(exponent), int.from_bytes(modulus)
        ).public_key()
        if pub.key_size < 2048:
            raise ValueError
        return pub
    except (ValueError, KeyError, TypeError, OverflowError):
        raise OAuthError("oauth_key_invalid") from None


def _claims(jwt: str, jwks: bytes, expected: int, issued: int) -> dict[str, object]:
    try:
        header, payload, sig = jwt.split(".")
        meta = decode_response(_decode(header))
        signature = _decode(sig)
        plain = _decode(payload)
    except ValueError:
        raise OAuthError("oauth_token_format") from None
    if meta.get("alg") != "RS256" or meta.keys() & {"crit", "jku", "jwk", "x5u", "b64"}:
        raise OAuthError("oauth_algorithm")
    kid = meta.get("kid")
    if not isinstance(kid, str) or not kid or len(kid) > 256:
        raise OAuthError("oauth_key_id")
    pub = _key(jwks, kid)
    try:
        pub.verify(
            signature,
            f"{header}.{payload}".encode("ascii"),
            padding.PKCS1v15(),
            hashes.SHA256(),
        )
    except InvalidSignature:
        raise OAuthError("oauth_signature") from None
    try:
        claims = decode_response(plain)
    except ValueError:
        raise OAuthError("oauth_token_format") from None
    if claims.get("iss") != _ISSUER:
        raise OAuthError("oauth_issuer")
    if (
        claims.get("aud") not in (_CLIENT, int(_CLIENT), [_CLIENT])
        or claims.get("azp", _CLIENT) != _CLIENT
    ):
        raise OAuthError("oauth_audience")
    now = int(time.time())
    iat, exp, nbf = claims.get("iat"), claims.get("exp"), claims.get("nbf", 0)
    if (
        type(iat) is not int
        or type(exp) is not int
        or type(nbf) is not int
        or not 0 < iat < exp < 2**63
        or not 0 <= nbf < exp
    ):
        raise OAuthError("oauth_time_format")
    if now < issued:
        raise OAuthError("oauth_clock")
    if now >= exp:
        raise OAuthError("oauth_token_expired")
    if iat < issued:
        raise OAuthError("oauth_before_login")
    if iat > now:
        raise OAuthError("oauth_future")
    if nbf > now:
        raise OAuthError("oauth_not_yet_valid")
    if "id" not in claims:
        raise OAuthError("oauth_id_missing")
    raw_id = claims["id"]
    if raw_id is None:
        raise OAuthError("oauth_id_null")
    if type(raw_id) not in (int, str):
        raise OAuthError("oauth_id_type")
    try:
        uid = telegram_user_id(raw_id)
    except ValueError:
        if type(raw_id) is int:
            raise OAuthError("oauth_id_range") from None
        raise OAuthError("oauth_id_format") from None
    if type(expected) is not int or uid != expected:
        raise OAuthError("oauth_account")
    return claims


def _token(data: dict[str, object]) -> str:
    if "error" in data:
        raise OAuthError("oauth_result_error")
    event = data.get("event") == "auth_result"
    if event and "origin" in data and data["origin"] != ROOT[:-1]:
        raise OAuthError("oauth_message_origin")
    jwt = data.get("result" if event else "id_token")
    if event and jwt is False:
        raise OAuthError("oauth_result_error")
    if jwt is None:
        raise OAuthError("oauth_token_missing")
    if not isinstance(jwt, str) or len(jwt) > 8192:
        raise OAuthError("oauth_token_format")
    if data.keys() - ({"event", "result", "origin"} if event else {"id_token", "user"}):
        raise OAuthError("oauth_result_format")
    return jwt


def _result(body: bytes, jwks: bytes, expected: int, issued: int) -> str:
    encoded, data = _extract(body)
    jwt = _token(data)
    claims = _claims(jwt, jwks, expected, issued)
    if "user" in data:
        user = data["user"]
        if not isinstance(user, dict) or json.dumps(user, sort_keys=True) != json.dumps(
            claims, sort_keys=True
        ):
            raise OAuthError("oauth_user_mismatch")
    if encoded is not None:
        return encoded
    # تنها وقتی قالب آماده نداریم، معادل Login.auth در auction.js ساخته می‌شود.
    record = json.dumps(
        {"id_token": jwt, "user": claims}, ensure_ascii=False, separators=(",", ":")
    )
    try:
        return base64.b64encode(quote(record, safe="~()*!.'-_").encode()).decode()
    except UnicodeError:
        raise OAuthError("oauth_result_format") from None


async def telegram(
    wire: Wire,
    expected: int,
    display: Display,
    *,
    backend: httpx.MockTransport | None = None,
) -> str:
    """هیچ کوکی OAuth، شماره، کد یا نشانی QR در خزانه ذخیره نمی‌شود."""
    if any(
        logging.getLogger(name).isEnabledFor(logging.DEBUG)
        for name in ("httpcore.http11", "httpcore.connection")
    ):
        raise Unavailable("response")
    issued = int(time.time())
    jar = httpx.Cookies()
    async with backend or httpx.AsyncHTTPTransport(
        trust_env=False, retries=0
    ) as client:

        async def request(path: str, *, post: bool = False) -> bytes:
            req = httpx.Request(
                "POST" if post else "GET",
                _ISSUER + path,
                cookies=jar,
                headers={"User-Agent": "Starino/1.0", "Accept-Encoding": "identity"},
            )
            try:
                async with asyncio.timeout(wire.connection.timeout):
                    reply = await client.handle_async_request(req)
                    try:
                        reply.request = req
                        if reply.status_code == 429:
                            await wire.vault.pause(
                                _backoff(
                                    reply.headers.get("retry-after"),
                                    wire.connection.rate_floor,
                                )
                            )
                        if reply.status_code == 401:
                            raise OAuthError("oauth_unauthorized")
                        check_http_status(reply.status_code)
                        if reply.headers.get("content-encoding", "identity") not in (
                            "identity",
                            "gzip",
                        ):
                            raise Unavailable("response")
                        content = bytearray()
                        async for chunk in reply.aiter_bytes(8192):
                            content.extend(chunk)
                            if len(content) > 262144:
                                raise Unavailable("response")
                        if any(
                            x in content.lower()
                            for x in (
                                b"cf-chl-",
                                b"g-recaptcha",
                                b"/challenge-platform/",
                            )
                        ):
                            raise Unavailable("blocked")
                        jar.extract_cookies(reply)
                        return bytes(content)
                    finally:
                        await reply.aclose()
            except (httpx.HTTPError, TimeoutError, OSError):
                raise Unavailable("offline") from None

        page = await request("/auth/auth?" + _QUERY + "&quick_auth=new")
        matches = re.findall(rb"""setToken\(['"]([A-Za-z0-9_-]{1,512})['"]\)""", page)
        if len(matches) != 1:
            raise OAuthError("oauth_qr")
        token = matches[0].decode()
        await display("https://t.me/oauth?startapp=" + token)
        while True:
            await asyncio.sleep(1)
            wire.connection.check_establishing()
            reply = await request(
                "/auth/login?" + _QUERY + "&qtoken=" + token, post=True
            )
            try:
                data = decode_response(reply)
            except ValueError:
                raise OAuthError("oauth_status_format") from None
            status = data.get("status")
            if status == "expired":
                raise OAuthError("oauth_expired")
            if status == "declined":
                raise OAuthError("oauth_declined")
            if status == "cancelled":
                raise OAuthError("oauth_cancelled")
            if data.get("error"):
                raise OAuthError("oauth_result_error")
            if not isinstance(status, str) or not status:
                raise OAuthError("oauth_status_format")
            if status == "confirmed":
                wire.connection.check_establishing()
                body = await request("/auth/push?" + _QUERY)
                wire.connection.check_establishing()
                keys = await request("/.well-known/jwks.json")
                wire.connection.check_establishing()
                return _result(body, keys, expected, issued)
            if status == "refresh":
                fresh = data.get("qtoken", token)
                if not isinstance(fresh, str) or not re.fullmatch(
                    "[A-Za-z0-9_-]{1,512}", fresh
                ):
                    raise OAuthError("oauth_refresh")
                token = fresh
                await display("https://t.me/oauth?startapp=" + token)
            elif status not in ("consumed", "waiting", "pending"):
                raise OAuthError("oauth_status_unknown")
