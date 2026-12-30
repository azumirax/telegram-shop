"""محدوده methods/purchases.py نسخه ۱۴.۷.۰. پیاده‌سازی شبکه و امضا در این بخش وجود ندارد."""

import asyncio
import json
import re
import time
from collections.abc import Awaitable, Callable, Mapping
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

__all__ = [
    "IntentStore",
    "Payer",
    "ReviewError",
    "Transport",
    "Unavailable",
    "UnsignedClient",
]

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


type ReviewStep = Literal[
    "state",
    "search",
    "init",
    "link",
    "lookup",
    "prices",
    "intent",
    "invoice",
    "estimate",
    "estimate_message",
]
type ReviewIssue = Literal[
    "transport",
    "format",
    "rejected",
    "currency",
    "ack",
    "mode",
    "missing",
    "found",
    "self",
    "token",
    "username",
    "reference",
    "amount",
    "price",
    "invoice",
    "claim",
    "remember",
    "subscribed",
    "package",
    "limit",
    "expectation",
    "destination",
    "sender",
    "network",
    "network_sender",
    "fields",
    "recipient",
    "echo",
    "integrity",
    "digest",
    "fee",
    "total",
    "previous",
    "message",
    "count",
    "state_init",
    "payload",
    "size",
    "boc",
    "exotic",
    "alignment",
    "branch",
    "depth",
    "split",
    "container",
    "opcode",
    "title",
    "separator",
    "encoding",
    "wallet",
    "clock",
    "timeout",
    "rpc",
]


class ReviewError(Unavailable):
    """فقط مرحله و علت ثابت کنسول، بدون تغییر سیاست توقف اتصال."""

    def __init__(
        self,
        step: ReviewStep,
        issue: ReviewIssue,
        reason: Literal[
            "response", "recipient", "changed", "price_changed", "unknown"
        ] = "response",
    ) -> None:
        super().__init__(reason)
        self.code = f"{step}_{issue}"


def _step(method: str, fields: Mapping[str, str | int]) -> ReviewStep:
    if method.startswith("search"):
        return "search"
    if method.startswith("init"):
        return "init"
    if method.startswith("get"):
        return "link"
    if method.endswith("Prices"):
        return "prices"
    return "lookup" if "id" in fields else "state"


def _rejection(error: object) -> ReviewIssue:
    """رده‌های شناخته‌شده نسخه ثابت. هیچ بخشی از متن سرویس برنمی‌گردد."""
    if isinstance(error, str):
        message = error.casefold()
        if "already subscribed" in message:
            return "subscribed"
        if "select one of the star packages" in message:
            return "package"
        if any(
            fragment in message
            for fragment in (
                "you can buy a minimum of",
                "you can buy up to",
                "you can choose up to",
            )
        ):
            return "limit"
    return "rejected"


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


def _check_recipient(
    response: dict[str, object],
    telegram_id: int | None,
    *,
    step: ReviewStep = "invoice",
) -> None:
    for field in ("telegram_id", "recipient_id"):
        if field not in response:
            continue
        try:
            received = telegram_user_id(response[field])
        except ValueError:
            raise ReviewError(step, "recipient", "changed") from None
        if type(telegram_id) is not int or received != telegram_id:
            raise ReviewError(step, "recipient", "changed")


def _check_echo(
    response: dict[str, object],
    product: Product,
    recipient: str,
    *,
    step: ReviewStep = "invoice",
) -> None:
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
            raise ReviewError(step, "echo", "changed")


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
        step = _step(method, fields)
        try:
            async with asyncio.timeout(self._connection.timeout):
                status, body = await self._transport.call(
                    "https://fragment.com" + page, method, fields
                )
            check_http_status(status)
        except OSError:
            raise Unavailable("offline") from None
        except Unavailable as exc:
            if exc.reason == "response":
                raise ReviewError(step, "transport") from None
            raise
        except ValueError:
            raise ReviewError(step, "format") from None
        except Exception:  # noqa: BLE001 - خطای خام حمل‌ونقل محرمانه است
            raise ReviewError(step, "transport") from None
        try:
            data = decode_response(body)
        except ValueError:
            raise ReviewError(step, "format") from None
        if data.get("challenge"):
            raise Unavailable("blocked")
        if any(
            data.get(key)
            for key in ("need_login", "need_ton", "need_verify", "unauthorized")
        ):
            raise Unavailable("session")
        if data.get("error"):
            issue = _rejection(data["error"])
            if getattr(self._intents, "customer_orders", False) is True:
                if step == "search" and issue == "subscribed":
                    raise ReviewError(step, issue, "recipient")
                if step == "prices" and issue in {"package", "limit"}:
                    raise ReviewError(step, issue, "price_changed")
            raise ReviewError(step, issue)
        if data.get("evm") or data.get("payment_method", "ton") != "ton":
            raise ReviewError(step, "currency")
        if data.get("ok", True) is not True:
            raise ReviewError(step, "ack")
        return data

    async def _recipient(
        self, product: Product, telegram_id: int | None = None, *, myself: bool = False
    ) -> tuple[str, dict[str, object]]:
        page, search, state, _, _ = _FLOWS[product.kind]
        status = await self._call(
            page, state, mode="new", lv="false", dh=str(time.time_ns())
        )
        if status.get("ok") is not True and status.get("mode") != "new":
            raise ReviewError("state", "mode")
        extra: dict[str, int | str] = {}
        if product.kind == "stars":
            extra["quantity"] = ""
        elif product.kind in ("premium", "giveaway_premium"):
            extra.update(_terms(product))
        response = await self._call(page, search, query=product.target, **extra)
        if "found" not in response:
            raise ReviewError("search", "missing")
        found = response["found"]
        if found is False or found is None:
            raise ReviewError("search", "missing", "recipient")
        if not isinstance(found, dict):
            raise ReviewError("search", "found")
        if telegram_id is not None:
            _check_recipient(found, telegram_id, step="search")
        if myself and found.get("myself") is not True:
            raise ReviewError("search", "self", "recipient")
        if found.get("username", product.target) != product.target:
            raise ReviewError("search", "username", "changed")
        token = found.get("recipient")
        if not isinstance(token, str) or not re.fullmatch("[!-~]{1,512}", token):
            raise ReviewError("search", "token")
        return token, found

    async def _resolve(
        self, product: Product, telegram_id: int | None = None, *, myself: bool = False
    ) -> str:
        token, found = await self._recipient(product, telegram_id, myself=myself)
        # اگر جست‌وجوی نخست فقط توکن داده بود، ورود شناسه نیز بازقیمت می‌خواهد.
        if getattr(
            self._intents, "customer_orders", False
        ) is True and telegram_id != self._customer_id(found):
            raise Unavailable("recipient")
        return token

    @staticmethod
    def _customer_id(found: dict[str, object]) -> int | None:
        if not {"telegram_id", "recipient_id"} & found.keys():
            return None
        try:
            target = telegram_user_id(
                found.get("recipient_id", found.get("telegram_id"))
            )
        except ValueError:
            raise Unavailable("recipient") from None
        _check_recipient(found, target, step="search")
        return target

    async def resolve_customer(self, product: Product) -> tuple[str, int | None]:
        if product.kind not in {"stars", "premium"}:
            raise Unavailable("recipient")
        async with self._connection.operation():
            token, found = await self._recipient(product)
            target = self._customer_id(found)
            if (
                target is None
                and getattr(self._intents, "customer_orders", False) is not True
            ):
                raise Unavailable("recipient")
            return token, target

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
        recheck_price: Callable[[Product], Awaitable[int]] | None = None,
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
                _check_echo(price, product, recipient, step="prices")
            self._connection.check()
            if not isinstance(payment, UUID) or not payment.int:
                raise Unavailable("claimed")
            if expected_price is not None and (
                type(expected_price) is not int or not 0 < expected_price < 2**63
            ):
                raise ReviewError("state", "price", "changed")
            if recheck_price is not None:
                latest = await recheck_price(product)
                self._connection.check()
                if (
                    expected_price is None
                    or type(latest) is not int
                    or not 0 < latest < 2**63
                ):
                    raise ReviewError("state", "price", "changed")
                if latest != expected_price:
                    raise ReviewError("state", "price", "price_changed")
            try:
                claimed = await self._intents.claim(payment, product)
            except Unavailable:
                raise
            except Exception:  # noqa: BLE001 - اطلاعات خصوصی پایگاه منتشر نشود
                raise ReviewError("intent", "claim") from None
            if claimed is not True:
                raise Unavailable("claimed")
            initialized = await self._call(
                page, init, recipient=recipient, payment_method="ton", **terms
            )
            try:
                req_id = request_id(initialized.get("req_id"))
            except ValueError:
                raise ReviewError("init", "reference") from None
            try:
                await self._intents.remember(payment, req_id)
            except Unavailable:
                raise
            except Exception:  # noqa: BLE001 - در نتیجه نامعلوم ایجاد تکرار نشود
                raise ReviewError("intent", "remember") from None
            _check_echo(initialized, product, recipient, step="init")
            customer = getattr(self._intents, "customer_orders", False) is True
            if telegram_id is not None or customer:
                _check_recipient(initialized, telegram_id, step="init")
            try:
                principal = _principal(initialized.get("amount"))
            except Unavailable:
                raise ReviewError("init", "amount") from None
            if expected_price is not None and principal != expected_price:
                raise ReviewError("init", "price", "price_changed")
            raw = await self._call(
                page,
                link,
                account=self._payer.account(),
                transaction=1,
                id=req_id,
                show_sender=1,
            )
            _check_echo(raw, product, recipient, step="link")
            if customer:
                _check_recipient(raw, telegram_id, step="link")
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
                raise ReviewError("link", "invoice", "changed") from None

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
            and data.get("pending", False) is False
        ):
            return "page_done"
        return "pending"
