"""تایید QR تلگرام بر اساس utils/auth.py نسخه ۱۴٫۷٫۰ و Telegram Login."""

import asyncio
import base64
import json
import re
import time
from collections.abc import Awaitable, Callable
from urllib.parse import quote, unquote, urlencode

import httpx
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from app.fragment_source import decode_response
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


def _decode(value: str) -> bytes:
    if not re.fullmatch("[A-Za-z0-9_-]{1,16384}", value):
        raise ValueError
    return base64.b64decode(
        value + "=" * (-len(value) % 4), altchars=b"-_", validate=True
    )


def _result(body: bytes, jwks: bytes, expected: int, issued: int) -> str:
    """اعتبارسنجی محلی قبل از ارسال نتیجه به مقصد ثابت Fragment."""
    try:
        matches = re.findall(rb"tgAuthResult=([A-Za-z0-9_-]+)", body)
        if len(matches) == 1:
            encoded = matches[0].decode()
            raw = _decode(encoded).decode()
            data = decode_response(unquote(raw).encode())
            jwt = data["id_token"]
        else:
            # بعضی نسخه‌های post_message فقط id_token را به مرورگر برمی‌گردانند.
            tokens = set(
                re.findall(
                    rb'["\x27](eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+)["\x27]',
                    body,
                )
            )
            if matches or len(tokens) != 1:
                raise ValueError
            jwt = tokens.pop().decode()
        if not isinstance(jwt, str) or len(jwt) > 8192:
            raise ValueError
        header, payload, sig = jwt.split(".")
        meta = decode_response(_decode(header))
        if (
            meta.get("alg") != "RS256"
            or not isinstance(meta.get("kid"), str)
            or "crit" in meta
        ):
            raise ValueError
        keys = decode_response(jwks)["keys"]
        if not isinstance(keys, list):
            raise TypeError
        (key,) = [
            k for k in keys if isinstance(k, dict) and k.get("kid") == meta["kid"]
        ]
        if key.get("kty") != "RSA" or key.get("alg") != "RS256":
            raise ValueError
        pub = rsa.RSAPublicNumbers(
            int.from_bytes(_decode(key["e"])), int.from_bytes(_decode(key["n"]))
        ).public_key()
        if pub.key_size < 2048:
            raise ValueError
        pub.verify(
            _decode(sig),
            f"{header}.{payload}".encode("ascii"),
            padding.PKCS1v15(),
            hashes.SHA256(),
        )
        claims = decode_response(_decode(payload))
        now = int(time.time())
        if (
            claims.get("iss") != _ISSUER
            or str(claims.get("aud")) != _CLIENT
            or type(claims.get("iat")) is not int
            or type(claims.get("exp")) is not int
            or not issued <= int(str(claims["iat"])) <= now < int(str(claims["exp"]))
            or type(claims.get("id")) is not int
            or claims["id"] != expected
        ):
            raise ValueError
        # همان قالب btoa(encodeURIComponent(JSON.stringify(user))) مورد استفاده Login.auth
        record = json.dumps(
            {"id_token": jwt, "user": claims}, ensure_ascii=False, separators=(",", ":")
        )
        return base64.b64encode(quote(record, safe="~()*!.'-_").encode()).decode()
    except (ValueError, TypeError, KeyError, InvalidSignature, OverflowError):
        raise Unavailable("session") from None


async def telegram(
    wire: Wire,
    expected: int,
    display: Display,
    *,
    backend: httpx.MockTransport | None = None,
) -> str:
    """هیچ کوکی OAuth، شماره، کد یا نشانی QR در خزانه ذخیره نمی‌شود."""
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
            raise Unavailable("response")
        token = matches[0].decode()
        await display("https://t.me/oauth?startapp=" + token)
        while True:
            await asyncio.sleep(1)
            wire.connection.check_establishing()
            data = decode_response(
                await request("/auth/login?" + _QUERY + "&qtoken=" + token, post=True)
            )
            status = data.get("status")
            if status == "confirmed":
                body = await request("/auth/push?" + _QUERY)
                keys = await request("/.well-known/jwks.json")
                return _result(body, keys, expected, issued)
            if status == "refresh":
                fresh = data.get("qtoken")
                if not isinstance(fresh, str) or not re.fullmatch(
                    "[A-Za-z0-9_-]{1,512}", fresh
                ):
                    raise Unavailable("response")
                token = fresh
                await display("https://t.me/oauth?startapp=" + token)
            elif status not in ("consumed", "waiting", "pending"):
                raise Unavailable("session")
