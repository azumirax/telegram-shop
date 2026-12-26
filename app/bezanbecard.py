"""ارتباط با API پذیرنده. هیچ پاسخ HTTP به تنهایی مجوز شارژ نیست."""

import asyncio
import json
import math
import re
import time
from dataclasses import dataclass, field
from email.utils import parsedate_to_datetime
from typing import TYPE_CHECKING, Any, Literal
from uuid import UUID

import httpx
from pydantic import SecretStr

if TYPE_CHECKING:
    from app.providers import GatewayConfig

Environment = Literal["sandbox", "production"]
_BASE = "https://a.bezanbecard.com/v1"
_VERSION = "2026-10-01"
_RETURN = "/payments/bezanbecard/return"
_WEBHOOK = "/payments/bezanbecard/webhook"
_STATUS = {
    "requires_payment",
    "processing",
    "partially_paid",
    "requires_review",
    "succeeded",
    "expired",
    "canceled",
}
_ID = re.compile(r"pay_[A-Za-z0-9_-]{1,124}")
_ERRORS = {
    400: "validation_error",
    401: "unauthenticated",
    403: "forbidden",
    404: "not_found",
    422: "validation_error",
    429: "rate_limited",
}


@dataclass(frozen=True, slots=True, repr=False)
class Result:
    status: str
    data: dict[str, Any] = field(default_factory=dict)
    retry_after: int = 0
    request_id: str = ""


@dataclass(frozen=True, slots=True, repr=False)
class Payment:
    id: str
    status: str
    amount: int
    expected_amount: int
    amount_remaining: int
    amount_received: int
    amount_overpaid: int
    amount_shortfall: int
    expires_at: int
    checkout_url: str


def key_matches(token: str, environment: Environment) -> bool:
    # Restricted sandbox credentials use the same API, never production.
    # The authenticated account and payment must still match the selected mode.
    if environment == "sandbox":
        return bool(re.fullmatch(r"(?:sk|rk)_test_[!-~]{1,1016}", token))
    return environment == "production" and bool(
        re.fullmatch(r"sk_(?!test_)[!-~]{1,1021}", token)
    )


def _valid_amount(amount: int) -> bool:
    return type(amount) is int and 1_000 <= amount <= 200_000_000


def payload(
    config: "GatewayConfig", origin: str, operation: UUID, amount: int
) -> bytes:
    """Build the exact bytes persisted with the idempotency key, before network I/O."""
    config.validate_origin(origin)
    if (
        config.environment not in ("sandbox", "production")
        or config.return_url != origin.rstrip("/") + _RETURN
        or config.callback_url != origin.rstrip("/") + _WEBHOOK
        or not isinstance(operation, UUID)
        or not _valid_amount(amount)
    ):
        raise ValueError("Invalid gateway payment")
    return json.dumps(
        {
            "amount": amount * 10,
            "reference": str(operation),
            "return_url": config.return_url,
        },
        separators=(",", ":"),
    ).encode()


def _payment_id(value: Any) -> bool:
    return isinstance(value, str) and bool(_ID.fullmatch(value))


def _checkout(value: Any) -> bool:
    return isinstance(value, str) and bool(
        re.fullmatch(
            r"https://bezanbecard\.com/[A-Za-z0-9_-][A-Za-z0-9_.~/?=&%+-]{0,2000}",
            value,
        )
    )


def parse(
    data: dict[str, Any],
    operation: UUID,
    amount: int,
    payment_id: str | None = None,
    *,
    environment: Environment = "sandbox",
    previous_expected: int | None = None,
) -> Payment | None:
    """Validate the identity and units. Reconciliation separately decides finality."""
    if (
        not isinstance(data, dict)
        or not isinstance(operation, UUID)
        or not _valid_amount(amount)
        or data.get("object") != "payment"
        or not _payment_id(data.get("id"))
        or (payment_id is not None and data["id"] != payment_id)
        or data.get("reference") != str(operation)
        or environment not in ("sandbox", "production")
        or data.get("livemode") is not (environment == "production")
        or data.get("currency") != "irr"
        or type(data.get("amount")) is not int
        or data["amount"] != amount * 10
        or not isinstance(data.get("status"), str)
        or data["status"] not in _STATUS
        or type(data.get("expires_at")) is not int
        or not 0 < data["expires_at"] < 253402300800
        or not _checkout(data.get("checkout_url"))
    ):
        return None
    # The provider clears the unique amount at the end of checkout. Only a
    # previously bound payment can supply it, never the reported receipt.
    expected = data.get("expected_amount")
    if (
        expected is None
        and "expected_amount" in data
        and payment_id is not None
        and environment == "sandbox"
        and data["status"] in ("succeeded", "expired", "canceled")
    ):
        expected = previous_expected
    if type(expected) is not int or not 0 < expected < 2**63:
        return None
    for key in (
        "amount_remaining",
        "amount_received",
        "amount_overpaid",
        "amount_shortfall",
    ):
        if type(data.get(key)) is not int or not 0 <= data[key] < 2**63:
            return None
    return Payment(
        id=data["id"],
        status=data["status"],
        amount=data["amount"],
        expected_amount=expected,
        amount_remaining=data["amount_remaining"],
        amount_received=data["amount_received"],
        amount_overpaid=data["amount_overpaid"],
        amount_shortfall=data["amount_shortfall"],
        expires_at=data["expires_at"],
        checkout_url=data["checkout_url"],
    )


def _retry_after(header: str) -> int:
    if re.fullmatch(r"[0-9]{1,9}", header):
        return max(1, int(header))
    try:
        parsed = parsedate_to_datetime(header)
        if parsed.tzinfo:
            return max(1, math.ceil(parsed.timestamp() - time.time()))
    except (ValueError, TypeError, OverflowError):
        pass
    return 60


def _unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate response field")
    return result


def _response(
    response: httpx.Response, environment: Environment, *, creating: bool
) -> Result:
    try:
        data = response.json(object_pairs_hook=_unique)
    except (ValueError, RecursionError):
        data = None
    if not response.is_success:
        status = _ERRORS.get(response.status_code, "unknown")
        error = data.get("error") if isinstance(data, dict) else None
        request_id = ""
        if isinstance(error, dict):
            if (
                response.status_code == 400
                and error.get("code") == "idempotency_key_reused"
            ):
                status = "idempotency_key_reused"
            rid = error.get("request_id")
            if isinstance(rid, str) and re.fullmatch(r"req_[A-Za-z0-9_-]{1,124}", rid):
                request_id = rid
            # Other conflicts can mean that a payment is still being created.
            if (
                creating
                and environment == "sandbox"
                and response.status_code == 409
                and "Idempotent-Replayed" not in response.headers
                and request_id
                and response.headers.get("Request-Id", request_id) == request_id
                and set(data) == {"error"}
                and error.keys()
                <= {"type", "code", "message", "request_id", "param", "doc_url"}
                and error.get("type") == "invalid_request_error"
                and error.get("code") == "card_none_available"
                and isinstance(error.get("message"), str)
                and error["message"].strip()
            ):
                status = "card_none_available"
        retry = (
            _retry_after(response.headers.get("Retry-After", ""))
            if status == "rate_limited"
            else 0
        )
        return Result(status, retry_after=retry, request_id=request_id)
    if (
        not isinstance(data, dict)
        or "error" in data
        or (
            "livemode" in data and data["livemode"] is not (environment == "production")
        )
    ):
        return Result("invalid_response")
    return Result("ok", data)


class Contract:
    def __init__(self, client: httpx.AsyncClient, environment: Environment = "sandbox"):
        if environment not in ("sandbox", "production"):
            raise ValueError("Invalid environment")
        self.client = client
        self.environment = environment

    def for_environment(self, environment: Environment) -> "Contract":
        return (
            self
            if self.environment == environment
            else Contract(self.client, environment)
        )

    async def _call(
        self,
        secret: SecretStr,
        path: str,
        *,
        params: dict[str, str] | None = None,
        body: bytes | None = None,
        key: UUID | None = None,
    ) -> Result:
        token = secret.get_secret_value()
        if not key_matches(token, self.environment):
            return Result("validation_error")
        headers = {
            "Authorization": f"Bearer {token}",
            "Bezanbecard-Version": _VERSION,
            "Accept": "application/json",
        }
        if body is not None:
            if not isinstance(key, UUID) or not isinstance(body, bytes) or not body:
                return Result("validation_error")
            headers["Idempotency-Key"] = str(key)
            headers["Content-Type"] = "application/json"
        # Never inherit a caller's auth, cookies or extra query parameters.
        request = httpx.Request(
            "POST" if body is not None else "GET",
            _BASE + path,
            headers=headers,
            params=params,
            content=body,
        )
        try:
            async with asyncio.timeout(20):
                response = await self.client.send(
                    request, auth=None, follow_redirects=False
                )
                return _response(
                    response,
                    self.environment,
                    creating=body is not None and path == "/payments",
                )
        except (httpx.HTTPError, httpx.InvalidURL, OSError, ValueError, RecursionError):
            return Result("unknown")

    async def account(self, secret: SecretStr) -> Result:
        return await self._call(secret, "/account")

    async def create(
        self, secret: SecretStr, idempotency_key: UUID, body: bytes
    ) -> Result:
        if not body or not isinstance(idempotency_key, UUID):
            return Result("validation_error")
        return await self._call(secret, "/payments", body=body, key=idempotency_key)

    async def get(self, secret: SecretStr, payment_id: str) -> Result:
        if not _payment_id(payment_id):
            return Result("validation_error")
        return await self._call(secret, "/payments/" + payment_id)

    async def search(self, secret: SecretStr, operation: UUID) -> Result:
        """A unique match is a candidate only after the last page is read."""
        if not isinstance(operation, UUID):
            return Result("validation_error")
        try:
            async with asyncio.timeout(20):
                return await self._pages(secret, operation)
        except TimeoutError:
            return Result("unknown")

    async def _pages(self, secret: SecretStr, operation: UUID) -> Result:
        params = {"reference": str(operation), "limit": "100"}
        seen: set[str] = set()
        found = None
        while True:
            result = await self._call(secret, "/payments", params=params)
            if result.status != "ok":
                return result
            entries = result.data.get("data")
            more = result.data.get("has_more")
            if (
                not isinstance(entries, list)
                or type(more) is not bool
                or (more and not entries)
                or len(entries) > 100
            ):
                return Result("invalid_response")
            for item in entries:
                if (
                    not isinstance(item, dict)
                    or item.get("object") != "payment"
                    or not _payment_id(item.get("id"))
                    or item.get("livemode") is not (self.environment == "production")
                ):
                    return Result("invalid_response")
                if item["id"] in seen:
                    return Result("ambiguous")
                seen.add(item["id"])
                if item.get("reference") == str(operation):
                    if found is not None:
                        return Result("ambiguous")
                    found = item
            if not more:
                return Result("ok", found) if found is not None else Result("not_found")
            params["starting_after"] = entries[-1]["id"]

    async def test_deposit(
        self,
        secret: SecretStr,
        payment_id: str,
        idempotency_key: UUID,
        amount: int | None = None,
    ) -> Result:
        """Test helper accepts only a verified sandbox payment, never a live one."""
        if self.environment != "sandbox":
            return Result("validation_error")
        if amount is not None and (type(amount) is not int or not 0 < amount < 2**63):
            return Result("validation_error")
        candidate = await self.get(secret, payment_id)
        if candidate.status != "ok":
            return candidate
        item = candidate.data
        if (
            item.get("object") != "payment"
            or item.get("id") != payment_id
            or item.get("livemode") is not False
            or item.get("currency") != "irr"
            or item.get("status") not in ("requires_payment", "partially_paid")
        ):
            return Result("invalid_response")
        data: dict[str, Any] = {"payment": payment_id}
        if amount is not None:
            data["amount"] = amount
        return await self._call(
            secret,
            "/test_helpers/deposits",
            body=json.dumps(data, separators=(",", ":")).encode(),
            key=idempotency_key,
        )
