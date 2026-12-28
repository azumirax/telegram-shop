"""محدوده methods/purchases.py نسخه ۱۴.۷.۰. پیاده‌سازی شبکه و امضا در این بخش وجود ندارد."""

import asyncio
import json
import re
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Literal, Protocol
from uuid import UUID

from app.fragment_source import (
    Invoice,
    Product,
    account_id,
    decode_response,
    prepare_transaction,
    request_id,
    telegram_user_id,
)
from app.fragment_source.connection import Connection, Unavailable

__all__ = ["IntentStore", "Payer", "Transport", "Unavailable", "UnsignedClient"]

# مسیرها و نام متدهای چهار خرید از نسخه ثابت. نام متد از پاسخ گرفته نمی‌شود.
_FLOWS = {
    "stars": (
        "/stars/buy",
        "searchStarsRecipient",
        "updateStarsBuyState",
        "initBuyStarsRequest",
        "getBuyStarsLink",
    ),
    "premium": (
        "/premium/gift",
        "searchPremiumGiftRecipient",
        "updatePremiumState",
        "initGiftPremiumRequest",
        "getGiftPremiumLink",
    ),
    "giveaway_stars": (
        "/stars/giveaway",
        "searchStarsGiveawayRecipient",
        "updateStarsGiveawayState",
        "initGiveawayStarsRequest",
        "getGiveawayStarsLink",
    ),
    "giveaway_premium": (
        "/premium/giveaway",
        "searchPremiumGiveawayRecipient",
        "updatePremiumGiveawayState",
        "initGiveawayPremiumRequest",
        "getGiveawayPremiumLink",
    ),
}


def check_http_status(status: int) -> None:
    if type(status) is not int:
        raise Unavailable("response")
    if status == 403:
        raise Unavailable("blocked")
    if status == 401:
        raise Unavailable("session")
    if status == 429:
        raise Unavailable("limited")
    if 500 <= status < 600:
        raise Unavailable("server")
    if status != 200:
        raise Unavailable("response")


class Transport(Protocol):
    async def call(
        self, page: str, method: str, fields: Mapping[str, str | int]
    ) -> tuple[int, bytes]:
        """یک درخواست در محیط مجاز، بدون تغییر مقصد یا تکرار خودکار."""
        ...


class IntentStore(Protocol):
    """قرارداد با موتور سفارش. ثبت قصد باید پایدار و روی شناسه پرداخت یکتا باشد."""

    async def claim(self, payment: UUID, product: Product) -> bool: ...
    async def remember(self, payment: UUID, req_id: str) -> None: ...
    async def prior(self, payment: UUID, product: Product) -> str | None: ...


@dataclass(frozen=True, slots=True, repr=False)
class Payer:
    address: str
    public_key: str
    state_init: str

    def __post_init__(self) -> None:
        account_id(self.address)
        if (
            not isinstance(self.public_key, str)
            or not isinstance(self.state_init, str)
            or not re.fullmatch("[a-fA-F0-9]{64}", self.public_key)
            or not re.fullmatch(r"[A-Za-z0-9+/=_-]{0,16384}", self.state_init)
        ):
            raise ValueError("Invalid public account")

    def account(self) -> str:
        return json.dumps(
            {
                "address": self.address,
                "chain": "-239",
                "publicKey": self.public_key,
                "walletStateInit": self.state_init,
            }
        )


def _principal(value: object) -> int:
    """اصل فاکتور TON به نانوتون، بدون گرد کردن و استنتاج از مجموع پیام‌ها."""
    if type(value) is int:
        value = str(value)
    if not isinstance(value, str) or not re.fullmatch(
        r"(?:0|[1-9][0-9]{0,9})(?:\.[0-9]{1,9})?", value
    ):
        raise Unavailable("response")
    whole, _, fraction = value.partition(".")
    principal = int(whole) * 10**9 + int(fraction.ljust(9, "0"))
    if not 0 < principal < 2**63:
        raise Unavailable("response")
    return principal


def _terms(product: Product) -> dict[str, int]:
    if product.kind == "stars":
        return {"quantity": product.amount}
    if product.kind == "premium":
        return {"months": product.amount}
    if product.winners is None:
        raise Unavailable("changed")
    return {
        "quantity": product.winners,
        "stars" if product.kind == "giveaway_stars" else "months": product.amount,
    }


def _check_recipient(response: dict[str, object], telegram_id: int | None) -> None:
    if telegram_id is None:
        return
    for field in ("telegram_id", "recipient_id"):
        if field not in response:
            continue
        try:
            received = telegram_user_id(response[field])
        except ValueError:
            raise Unavailable("changed") from None
        if type(telegram_id) is not int or received != telegram_id:
            raise Unavailable("changed")


def _check_echo(response: dict[str, object], product: Product, recipient: str) -> None:
    fields: dict[str, str | int] = {
        "recipient": recipient,
        "username": product.target,
        "item_kind": product.kind,
        **_terms(product),
    }
    if product.winners is not None:
        fields["winners"] = product.winners
    for key, trusted in fields.items():
        if key in response and (
            type(response[key]) is not type(trusted) or response[key] != trusted
        ):
            raise Unavailable("changed")


class UnsignedClient:
    def __init__(
        self,
        transport: Transport,
        intents: IntentStore,
        payer: Payer,
        *,
        connection: Connection,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._transport = transport
        self._intents = intents
        self._payer = payer
        self._connection = connection
        self._clock = clock

    async def _call(
        self, page: str, method: str, retry: bool = False, /, **fields: str | int
    ) -> dict[str, object]:
        await self._connection.before_request(retry=retry)
        try:
            async with asyncio.timeout(self._connection.timeout):
                status, body = await self._transport.call(
                    "https://fragment.com" + page, method, fields
                )
        except OSError:
            raise Unavailable("offline") from None
        except Unavailable:
            raise
        except Exception:  # noqa: BLE001 - خطای خام حمل‌ونقل محرمانه است
            # جزئیات استثنای کلاینت شبکه می‌تواند نشانی یا اطلاعات نشست داشته باشد.
            raise Unavailable("response") from None
        check_http_status(status)
        try:
            data = decode_response(body)
        except ValueError:
            raise Unavailable("response") from None
        if data.get("challenge"):
            raise Unavailable("blocked")
        if any(
            data.get(key)
            for key in ("need_login", "need_ton", "need_verify", "unauthorized")
        ):
            raise Unavailable("session")
        if (
            data.get("error")
            or data.get("evm")
            or data.get("ok", True) is not True
            or data.get("payment_method", "ton") != "ton"
        ):
            raise Unavailable("response")
        return data

    async def _resolve(
        self, product: Product, telegram_id: int | None = None, *, myself: bool = False
    ) -> str:
        page, search, state, _, _ = _FLOWS[product.kind]
        status = await self._call(
            page, state, mode="new", lv="false", dh=str(time.time_ns())
        )
        if status.get("ok") is not True and status.get("mode") != "new":
            raise Unavailable("response")
        extra: dict[str, int | str] = {}
        if product.kind == "stars":
            extra["quantity"] = ""
        elif product.kind in ("premium", "giveaway_premium"):
            extra.update(_terms(product))
        response = await self._call(page, search, query=product.target, **extra)
        if "found" not in response:
            raise Unavailable("response")
        found = response["found"]
        if found is False or found is None:
            raise Unavailable("recipient")
        if not isinstance(found, dict):
            raise Unavailable("response")
        _check_recipient(found, telegram_id)
        if myself and found.get("myself") is not True:
            raise Unavailable("recipient")
        if found.get("username", product.target) != product.target:
            raise Unavailable("changed")
        token = found.get("recipient")
        if not isinstance(token, str) or not re.fullmatch("[!-~]{1,512}", token):
            raise Unavailable("response")
        return token

    async def resolve_self(self, product: Product, telegram_id: int) -> str:
        if (
            product.kind not in ("stars", "premium")
            or type(telegram_id) is not int
            or telegram_id <= 0
        ):
            raise Unavailable("recipient")
        async with self._connection.operation():
            return await self._resolve(product, telegram_id, myself=True)

    async def resolve(self, product: Product) -> str:
        async with self._connection.operation():
            return await self._resolve(product)

    async def prepare_once(
        self,
        payment: UUID,
        product: Product,
        *,
        recipient: str,
        telegram_id: int | None = None,
        expected_price: int | None = None,
        available: Product | None = None,
        channel_admin: bool = False,
    ) -> Invoice:
        """گزینه تاییدشده همان کانال و دسترسی مدیر از مرز مستقل دریافت می‌شوند."""
        page, _, _, init, link = _FLOWS[product.kind]
        if product.winners is not None and (
            channel_admin is not True or available != product
        ):
            raise Unavailable("changed")
        async with self._connection.operation():
            if await self._resolve(product, telegram_id) != recipient:
                raise Unavailable("recipient")
            terms = _terms(product)
            if product.winners is not None:
                if product.kind == "giveaway_stars":
                    price = await self._call(page, "updateStarsGiveawayPrices", **terms)
                else:
                    price = await self._call(
                        page, "updatePremiumGiveawayPrices", quantity=product.winners
                    )
                if price.get("ok") is not True:
                    raise Unavailable("response")
                _check_echo(price, product, recipient)
            self._connection.check()
            if (
                not isinstance(payment, UUID)
                or not payment.int
                or await self._intents.claim(payment, product) is not True
            ):
                raise Unavailable("claimed")
            initialized = await self._call(
                page, init, recipient=recipient, payment_method="ton", **terms
            )
            try:
                req_id = request_id(initialized.get("req_id"))
            except ValueError:
                raise Unavailable("response") from None
            await self._intents.remember(payment, req_id)
            _check_echo(initialized, product, recipient)
            _check_recipient(initialized, telegram_id)
            principal = _principal(initialized.get("amount"))
            if expected_price is not None and principal != expected_price:
                raise Unavailable("changed")
            raw = await self._call(
                page,
                link,
                account=self._payer.account(),
                transaction=1,
                id=req_id,
                show_sender=1,
            )
            _check_echo(raw, product, recipient)
            try:
                return prepare_transaction(
                    raw,
                    product=product,
                    req_id=req_id,
                    sender_address=self._payer.address,
                    payment_nanoton=principal,
                    now=int(self._clock()),
                )
            except ValueError:
                raise Unavailable("changed") from None

    async def lookup(
        self, payment: UUID, product: Product, *, retry_read: bool = False
    ) -> Literal["unidentified", "pending", "page_done"]:
        """فقط مرجع قبلی ثبت شده برای همین پرداخت و محصول قابل پیگیری است."""
        if not isinstance(payment, UUID) or not payment.int:
            raise Unavailable("changed")
        page, _, state, _, _ = _FLOWS[product.kind]
        req_id = await self._intents.prior(payment, product)
        if req_id is None:
            return "unidentified"
        async with self._connection.operation():
            fields = {
                "id": request_id(req_id),
                "mode": "new",
                "lv": "false",
                "dh": str(time.time_ns()),
            }
            try:
                data = await self._call(page, state, **fields)
            except Unavailable as exc:
                if retry_read is not True or exc.reason != "offline":
                    raise
                data = await self._call(page, state, True, **fields)
            return self._result(data, req_id, product)

    @staticmethod
    def _result(
        data: dict[str, object], req_id: str, product: Product
    ) -> Literal["pending", "page_done"]:
        if (
            not isinstance(data.get("mode"), str)
            or type(data.get("need_update")) is not bool
        ):
            raise Unavailable("response")
        echoes: dict[str, str | int] = {
            "id": req_id,
            "req_id": req_id,
            "username": product.target,
            "item_kind": product.kind,
            **_terms(product),
        }
        if product.winners is not None:
            echoes["winners"] = product.winners
        if any(
            k in data and (type(data[k]) is not type(v) or data[k] != v)
            for k, v in echoes.items()
        ):
            raise Unavailable("changed")
        if (
            ("id" in data or "req_id" in data)
            and data.get("mode") == "done"
            and data.get("need_update") is False
        ):
            return "page_done"
        return "pending"
