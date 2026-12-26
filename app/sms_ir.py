"""اتصال محدود به دو مسیر رسمی SMS.ir. متن پاسخ و قالب از این مرز خارج نمی‌شود."""

import asyncio
import re
from typing import Any

import httpx
from pydantic import BaseModel, ConfigDict, Field, SecretStr

_PARAMETER = r"^[a-zA-Z][a-zA-Z0-9_]{0,31}$"


class SmsPolicy(BaseModel):
    model_config = ConfigDict(
        frozen=True, strict=True, extra="forbid", hide_input_in_errors=True
    )

    template_id: int | None = Field(default=None, ge=1, lt=2**31)
    parameter: str = Field(default="CODE", pattern=_PARAMETER)
    ttl_seconds: int = Field(default=120, ge=60, le=900)
    resend_seconds: int = Field(default=60, ge=30, le=900)
    max_attempts: int = Field(default=5, ge=1, le=10)
    hourly_limit: int = Field(default=5, ge=1, le=10)


class Template(BaseModel):
    id: int
    parameters: tuple[str, ...]


def _parameters(row: dict[str, Any]) -> tuple[str, ...]:
    params = row.get("parameters", row.get("parameterNames"))
    if params is None:
        body = row.get("body", row.get("text", row.get("templateText")))
        if not isinstance(body, str):
            return ()
        params = re.findall(r"#([^#]+)#", body)
    if isinstance(params, str):
        params = params.split(",")
    if not isinstance(params, list):
        return ()
    names = []
    for entry in params:
        name = (
            entry.get("name", entry.get("Name")) if isinstance(entry, dict) else entry
        )
        if not isinstance(name, str):
            return ()
        name = name.strip().strip("#")
        if not re.fullmatch(_PARAMETER, name):
            return ()
        if name not in names:
            names.append(name)
    return tuple(names)


def _response(response: httpx.Response) -> tuple[str, dict[str, Any]]:
    http_error = {
        400: "validation_error",
        401: "unauthenticated",
        403: "forbidden",
        404: "not_found",
        429: "rate_limited",
    }.get(response.status_code)
    if http_error:
        return http_error, {}
    if not response.is_success:
        return "unknown", {}
    value = response.json()
    if not isinstance(value, dict):
        return "invalid_response", {}
    status = value.get("status", value.get("Status"))
    if type(status) is not int:
        return "invalid_response", {}
    return ("ok", value) if status == 1 else ("rejected", {})


def _camel(row: dict[str, Any]) -> dict[str, Any]:
    return {k[:1].lower() + k[1:]: v for k, v in row.items()}


class SmsClient:
    def __init__(self, api_key: SecretStr, client: httpx.AsyncClient):
        if not re.fullmatch("[!-~]{1,1024}", api_key.get_secret_value()):
            raise ValueError("Invalid SMS key")
        self._key = api_key
        self._client = client
        self.template_count: int | None = None

    def _headers(self) -> dict[str, str]:
        return {
            "X-API-KEY": self._key.get_secret_value(),
            "Accept": "application/json",
            "Content-Type": "application/json",
        }

    async def send_status(self, mobile: str, code: str, policy: SmsPolicy) -> str:
        if policy.template_id is None:
            return "disabled"
        payload = {
            "Mobile": "0" + mobile[3:],
            "TemplateId": policy.template_id,
            "Parameters": [{"Name": policy.parameter, "Value": code}],
        }
        try:
            async with asyncio.timeout(10):
                response = await self._client.post(
                    "https://api.sms.ir/v1/send/verify",
                    headers=self._headers(),
                    json=payload,
                    follow_redirects=False,
                )
            result, body = _response(response)
        except (httpx.HTTPError, TimeoutError, ValueError, RecursionError):
            return "unknown"
        if result != "ok":
            return result
        data = body.get("data", body.get("Data"))
        if isinstance(data, dict):
            mid = data.get("messageId", data.get("MessageId"))
            if type(mid) is int and mid > 0:
                return "sent"
        return "invalid_response"

    async def templates(self, policy: SmsPolicy) -> tuple[str, list[Template]]:
        try:
            async with asyncio.timeout(10):
                return await self._pages(policy)
        except (httpx.HTTPError, TimeoutError):
            return "unknown", []
        except (ValueError, RecursionError):
            return "invalid_response", []

    async def _pages(self, policy: SmsPolicy) -> tuple[str, list[Template]]:
        catalog: dict[int, Template] = {}
        selected = "template_missing"
        seen: set[int] = set()
        for page in range(1, 101):
            response = await self._client.get(
                "https://api.sms.ir/v1/templates",
                headers=self._headers(),
                params={"PageNumber": page, "PageSize": 100},
                follow_redirects=False,
            )
            result, body = _response(response)
            if result != "ok":
                return result, []
            root = _camel(body)
            data = root.get("data")
            meta = _camel(data) if isinstance(data, dict) else root
            items = (
                data
                if isinstance(data, list)
                else meta.get("templates", meta.get("items"))
            )
            if not isinstance(items, list):
                return "invalid_response", []
            for entry in items:
                if not isinstance(entry, dict):
                    return "invalid_response", []
                row = _camel(entry)
                tid = row.get("id", row.get("templateId"))
                status, kind = row.get("status"), row.get("type")
                if type(tid) is not int or not 0 < tid < 2**31 or tid in seen:
                    return "invalid_response", []
                seen.add(tid)
                if (
                    type(kind) is int
                    and kind == 1
                    and type(status) is int
                    and status == 2
                ):
                    params = _parameters(row)
                    catalog[tid] = Template(id=tid, parameters=params)
                    if tid == policy.template_id:
                        selected = (
                            "ok"
                            if params == (policy.parameter,)
                            else "template_invalid"
                        )
                elif tid == policy.template_id:
                    selected = "template_invalid"
                    if type(status) is int and status in (1, 3):
                        selected = (
                            "template_pending" if status == 1 else "template_rejected"
                        )
            total = meta.get("totalCount", root.get("totalCount"))
            pages = meta.get(
                "totalPages", meta.get("pageCount", root.get("totalPages"))
            )
            if type(total) is int:
                if total == len(seen):
                    break
                if total < len(seen) or not items:
                    return "invalid_response", []
            elif type(pages) is int:
                if page >= pages:
                    break
            elif len(items) < 100:
                break
        else:
            return "invalid_response", []
        self.template_count = len(seen)
        return selected, list(catalog.values())
