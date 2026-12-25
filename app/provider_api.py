"""مدیریت اتصال‌های سرویس از نشست امن مالک."""

from typing import Any

import httpx
from fastapi import APIRouter, Request
from pydantic import Field, SecretStr, StrictBool

from app.bezanbecard import Environment
from app.finance_api import Confirmed
from app.panel import Current, _shop
from app.providers import GatewayConfig, Providers, Service
from app.sms_ir import SmsPolicy

router = APIRouter(prefix="/api/providers")


class TestRequest(Confirmed):
    reason: str = Field(default="", max_length=160)
    revision: int = Field(strict=True, ge=0)


class ProviderChange(TestRequest):
    reason: str = Field(min_length=1, max_length=160)
    enabled: StrictBool
    api_key: SecretStr = Field(default=SecretStr(""), max_length=1024, repr=False)
    return_secret: SecretStr = Field(default=SecretStr(""), max_length=1024, repr=False)
    webhook_secret: SecretStr = Field(
        default=SecretStr(""), max_length=1024, repr=False
    )
    sms: SmsPolicy | None = None
    gateway: GatewayConfig | None = None


def _providers(request: Request) -> Providers:
    state = request.app.state
    return Providers(
        _shop(request),
        state.data_key,
        phone_ready=state.phone_ready,
        panel_origin=state.panel_origin,
        production_allowed=getattr(state, "production_allowed", False),
    )


@router.get("/{name}")
async def settings(
    request: Request,
    user: Current,
    name: Service,
    environment: Environment | None = None,
) -> dict[str, Any]:
    return await _providers(request).state(user.actor_id, name, environment)


@router.post("/{name}")
async def save(
    request: Request, user: Current, name: Service, body: ProviderChange
) -> dict[str, Any]:
    return await _providers(request).save(
        user.actor_id,
        name,
        body.revision,
        body.reason,
        enabled=body.enabled,
        api_key=body.api_key,
        return_secret=body.return_secret,
        webhook_secret=body.webhook_secret,
        sms=body.sms,
        gateway=body.gateway,
    )


@router.post("/{name}/test")
async def check(
    request: Request, user: Current, name: Service, body: TestRequest
) -> dict[str, Any]:
    async with httpx.AsyncClient(follow_redirects=False, trust_env=False) as client:
        return await _providers(request).check(
            user.actor_id, name, body.revision, body.reason, client
        )
