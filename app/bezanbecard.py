"""قرارداد آزمایشی درگاه، محدود به MockTransport و دامنه غیرقابل مسیریابی."""

import asyncio
import hmac
import json
import re
from dataclasses import dataclass
from typing import Any
from uuid import UUID

import httpx
from pydantic import SecretStr

from app.providers import GatewayConfig

_HOST = "https://bezanbecard.invalid"
_ORDERS = _HOST + "/api/v1/public/orders"
_STATUS = {"paid", "expired", "needs_review", "pending"}


@dataclass(frozen=True, repr=False)
class Created:
    order_id: str
    payment_token: str
    payment_url: str
    unique_amount: int
    status: str


@dataclass(frozen=True, repr=False)
class Proof:
    status: str
    reference: str | None = None


def payload(config: GatewayConfig, origin: str, operation: UUID, amount: int) -> bytes:
    config.validate_origin(origin)
    if not config.callback_url or not config.return_url or not config.merchant:
        raise ValueError("Incomplete gateway configuration")
    if type(amount) is not int or not 1_000 <= amount <= 100_000_000:
        raise ValueError("Invalid gateway amount")
    return json.dumps(
        {
            "merchant_order_id": str(operation),
            "amount": amount * 10,
            "description": "شارژ کیف پول",
            "callback_url": config.callback_url,
            "return_url": config.return_url,
        },
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode()


def _identifier(value: Any) -> bool:
    return isinstance(value, str) and bool(re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", value))


def _rial(value: Any) -> bool:
    return type(value) is int and 0 < value < 2**63


def created(
    data: dict[str, Any], operation: UUID, amount: int, merchant: str
) -> Created | None:
    token = data.get("payment_token")
    if (
        not _identifier(data.get("order_id"))
        or not _identifier(token)
        or len(data["payment_token"]) < 16
        or data.get("payment_url") != f"{_HOST}/pay/{token}"
        or not _rial(data.get("unique_amount"))
        or data.get("merchant_order_id", str(operation)) != str(operation)
        or data.get("merchant_id", merchant) != merchant
        or (
            "base_amount" in data
            and (not _rial(data["base_amount"]) or data["base_amount"] != amount * 10)
        )
        or not isinstance(data.get("status"), str)
        or data["status"] not in _STATUS
    ):
        return None
    return Created(
        data["order_id"],
        data["payment_token"],
        data["payment_url"],
        data["unique_amount"],
        data["status"],
    )


def verify(
    data: dict[str, Any], operation: UUID, amount: int, merchant: str, order: Created
) -> Proof:
    status = data.get("status")
    if not isinstance(status, str) or status not in _STATUS:
        return Proof("unknown")
    token = data.get("payment_token")
    if (
        data.get("merchant_id") != merchant
        or data.get("merchant_order_id") != str(operation)
        or data.get("order_id") != order.order_id
        or not isinstance(token, str)
        or not token.isascii()
        or not hmac.compare_digest(token, order.payment_token)
        or not _rial(data.get("base_amount"))
        or data["base_amount"] != amount * 10
        or not _rial(data.get("unique_amount"))
        or data["unique_amount"] != order.unique_amount
    ):
        return Proof("mismatch")
    if status != "paid":
        return Proof(status)
    reference = data.get("payment_reference")
    if not isinstance(reference, str) or not re.fullmatch(
        r"[a-zA-Z0-9]{6,96}", reference
    ):
        return Proof("mismatch")
    return Proof("paid", reference)


class Contract:
    """هیچ مسیر پیش فرضی به شبکه یا میزبان احتمالی پذیرنده ندارد."""

    def __init__(self, transport: httpx.MockTransport):
        if not isinstance(transport, httpx.MockTransport):
            raise TypeError("Gateway contract not confirmed")
        self.transport = transport

    async def _call(self, request: httpx.Request) -> tuple[str, dict[str, Any]]:
        try:
            async with asyncio.timeout(20):
                response = await self.transport.handle_async_request(request)
                try:
                    if not response.is_success:
                        return {
                            400: "validation_error",
                            401: "unauthenticated",
                            403: "forbidden",
                            404: "not_found",
                            422: "validation_error",
                            429: "rate_limited",
                        }.get(response.status_code, "unknown"), {}
                    await response.aread()
                    value = response.json()
                    if isinstance(value, dict):
                        return "ok", value
                finally:
                    await response.aclose()
        except (httpx.HTTPError, OSError, ValueError, RecursionError):
            return "unknown", {}
        return "invalid_response", {}

    async def create(
        self, key: SecretStr, idempotency_key: UUID, body: bytes
    ) -> tuple[str, dict[str, Any]]:
        return await self._call(
            httpx.Request(
                "POST",
                _ORDERS,
                content=body,
                headers={
                    "x-api-key": key.get_secret_value(),
                    "Accept": "application/json",
                    "Content-Type": "application/json",
                    "Idempotency-Key": str(idempotency_key),
                },
            )
        )

    async def query(self, key: SecretStr, token: str) -> tuple[str, dict[str, Any]]:
        if not _identifier(token):
            raise ValueError("Invalid gateway token")
        return await self._call(
            httpx.Request(
                "GET",
                _ORDERS + "/" + token,
                headers={
                    "x-api-key": key.get_secret_value(),
                    "Accept": "application/json",
                },
            )
        )
