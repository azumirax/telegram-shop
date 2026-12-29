"""ارتباط محدود با Fragment بر پایه utils/http.py و utils/auth.py نسخه ثابت."""

import asyncio
import json
import logging
import math
import re
import time
from collections.abc import Mapping
from email.utils import parsedate_to_datetime
from typing import Protocol

import httpx

from app.fragment_source.client import _FLOWS, check_http_status
from app.fragment_source.connection import Connection, Unavailable
from app.fragment_source.vault import COOKIE_KEYS, Session

ROOT = "https://fragment.com/"
_METHODS = {ROOT + path[1:]: set(names) for path, *names in _FLOWS.values()}
_METHODS[ROOT + "stars/buy"].add("updateStarsPrices")
_METHODS[ROOT + "stars/giveaway"].add("updateStarsGiveawayPrices")
_METHODS[ROOT + "premium/giveaway"].add("updatePremiumGiveawayPrices")
_AUTH = {"checkTonProofAuth", "logIn"}
_HASH = re.compile(rb"/api\?hash=([a-fA-F0-9]{1,128})(?![a-zA-Z0-9_-])")
_LIMIT = 1_048_576


class Storage(Protocol):
    async def load(self) -> Session | None: ...
    async def save(self, cookies: dict[str, str], expires_at: int) -> None: ...
    async def revoke(self) -> None: ...
    async def pause(self, until: int) -> None: ...
    async def paused(self) -> bool: ...
    async def consume(self, challenge: str) -> None: ...


def _hash(body: bytes) -> str:
    values = {match.group(1) for match in _HASH.finditer(body.replace(b"\\/", b"/"))}
    if len(values) != 1:
        raise Unavailable("response")
    return values.pop().decode("ascii")


def wallet_challenge(body: bytes) -> str:
    try:
        text = body.decode("utf-8")
        marker = "Wallet.init("
        if text.count(marker) != 1:
            raise ValueError
        data, _ = json.JSONDecoder().raw_decode(text.partition(marker)[2].lstrip())
        challenge = data.get("ton_proof") if isinstance(data, dict) else None
        if (
            not isinstance(challenge, str)
            or not 1 <= len(challenge) <= 1024
            or not challenge.isprintable()
            or challenge.startswith("starino-demo:")
        ):
            raise ValueError
        return challenge
    except (ValueError, RecursionError):
        raise Unavailable("response") from None


def _backoff(header: str | None, minimum: float) -> int:
    now = time.time()
    if header is None:
        return math.ceil(now + minimum)
    try:
        end = (
            now + int(header)
            if header.isdecimal()
            else parsedate_to_datetime(header).timestamp()
        )
        return math.ceil(max(now + minimum, end))
    except (TypeError, ValueError, OSError, OverflowError):
        return 0  # مهلت ناخوانا نباید به تلاش زودهنگام منجر شود.


async def _read(reply: httpx.Response) -> bytes:
    check_http_status(reply.status_code)
    if reply.headers.get("content-encoding", "identity").lower() != "identity":
        raise Unavailable("response")
    if reply.is_stream_consumed:
        body = reply.content
    else:
        data = bytearray()
        async for part in reply.aiter_raw():
            if len(data) + len(part) > _LIMIT:
                raise Unavailable("response")
            data.extend(part)
        body = bytes(data)
    if not 0 < len(body) <= _LIMIT:
        raise Unavailable("response")
    if any(
        v in body.lower()
        for v in (b"cf-chl-", b"/cdn-cgi/challenge-platform/", b"g-recaptcha")
    ):
        raise Unavailable("blocked")
    return body


class Wire:
    """یک نویسنده برای هر نشست. فقط روی HTTPS ثابت، بدون پراکسی، تغییر مسیر یا تکرار."""

    def __init__(
        self,
        connection: Connection,
        vault: Storage,
        *,
        backend: httpx.MockTransport | None = None,
    ) -> None:
        self.connection = connection
        self.vault = vault
        self._http = backend or httpx.AsyncHTTPTransport(trust_env=False, retries=0)
        self.cookies: dict[str, str] = {}
        self.expires = 0

    async def aclose(self) -> None:
        self.clear()
        await self._http.aclose()

    def clear(self) -> None:
        self.cookies.clear()
        self.expires = 0

    def _rotate(self, response: httpx.Response) -> None:
        seen: set[str] = set()
        for cookie in response.cookies.jar:
            if cookie.name not in COOKIE_KEYS:
                continue
            if (
                cookie.domain.lstrip(".") != "fragment.com"
                or cookie.path != "/"
                or cookie.name in seen
                or not cookie.value
            ):
                raise Unavailable("session")
            seen.add(cookie.name)
            self.cookies[cookie.name] = cookie.value
            if cookie.expires is not None:
                self.expires = min(self.expires, cookie.expires)
        # CookieJar کوکی حذف‌شده را در فهرست پاسخ نمی‌آورد.
        for value in response.headers.get_list("set-cookie"):
            name = value.split("=", 1)[0].strip()
            if name in COOKIE_KEYS and name not in seen:
                raise Unavailable("session")

    async def _exchange(self, request: httpx.Request) -> bytes:
        # در سطح پایین از ثبت URL شامل hash در گزارش عادی httpx جلوگیری می‌شود.
        if any(
            logging.getLogger(name).isEnabledFor(logging.DEBUG)
            for name in ("httpcore.http11", "httpcore.connection")
        ):
            raise Unavailable("response")
        try:
            async with asyncio.timeout(self.connection.timeout):
                reply = await self._http.handle_async_request(request)
                try:
                    reply.request = request
                    if reply.status_code == 429:
                        await self.vault.pause(
                            _backoff(
                                reply.headers.get("retry-after"),
                                self.connection.rate_floor,
                            )
                        )
                    body = await _read(reply)
                    self._rotate(reply)
                    return body
                finally:
                    await reply.aclose()
        except (httpx.TransportError, OSError):
            raise Unavailable("offline") from None

    async def request(
        self,
        page: str,
        *,
        login: bool,
        method: str | None = None,
        fields: Mapping[str, str | int] | None = None,
        html: bytes = b"",
    ) -> bytes:
        if login:
            if page != ROOT or (method is not None and method not in _AUTH):
                raise Unavailable("changed")
            await self.connection.before_handshake()
        else:
            if page == ROOT and method is None:
                await self.connection.before_request(retry=False)
            elif page not in _METHODS or (
                method is not None and method not in _METHODS[page]
            ):
                raise Unavailable("changed")
            # کنترل فاصله GET قبلا در UnsignedClient انجام شده است.
            if method is not None:
                await self.connection.before_request(retry=False)
            self.connection.check()
        return await self._send(page, method, fields, html)

    async def _report_purchase(
        self, page: str, fields: Mapping[str, str | int], html: bytes
    ) -> bytes:
        # مسیر خرید مستقل است. فهرست مجاز بازبینی بدون امضا گسترش نمی‌یابد.
        if page not in (
            ROOT + _FLOWS["stars"][0][1:],
            ROOT + _FLOWS["premium"][0][1:],
        ) or not all(fields.get(key) for key in ("account", "device", "boc")):
            raise Unavailable("changed")
        await self.connection.before_request(retry=False)
        return await self._send(page, "confirmReq", fields, html)

    async def _send(
        self,
        page: str,
        method: str | None,
        fields: Mapping[str, str | int] | None,
        html: bytes,
    ) -> bytes:
        if page != ROOT and page not in _METHODS:
            raise Unavailable("changed")
        if self.expires <= time.time():
            raise Unavailable("expired")
        headers = {
            "User-Agent": "Starino/1.0",
            "Accept-Encoding": "identity",
            "Referer": ROOT,
        }
        if method is None:
            request = httpx.Request("GET", page, headers=headers, cookies=self.cookies)
        else:
            headers.update(
                {
                    "Referer": page,
                    "X-Aj-Referer": page,
                    "Origin": ROOT[:-1],
                    "X-Requested-With": "XMLHttpRequest",
                }
            )
            request = httpx.Request(
                "POST",
                ROOT + "api",
                params={"hash": _hash(html)},
                data={**(fields or {}), "method": method},
                headers=headers,
                cookies=self.cookies,
            )
        try:
            return await self._exchange(request)
        finally:
            # پاسخ دیررس هنگام ابطال نباید اطلاعات نشست را به حافظه برگرداند.
            if not self.expires:
                self.clear()


async def probe_public() -> None:
    """فقط یک GET عمومی، بدون ذخیره، ارسال داده، تلاش مجدد یا خروجی محتوای صفحه."""
    async with httpx.AsyncHTTPTransport(trust_env=False, retries=0) as backend:
        async with asyncio.timeout(15):
            request = httpx.Request(
                "GET",
                ROOT,
                headers={"User-Agent": "Starino/1.0", "Accept-Encoding": "identity"},
            )
            reply = await backend.handle_async_request(request)
            try:
                html = await _read(reply)
                _hash(html)
                wallet_challenge(html)
            finally:
                await reply.aclose()
