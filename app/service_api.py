"""درگاه تنظیمات شبیه‌سازها. مقادیر صحیح در مرز وب رشته‌اند."""

import re
from hashlib import sha256
from typing import Annotated

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import Field, SecretStr, field_validator

from app.finance_api import Confirmed
from app.owner_proof import Proof
from app.panel import Body, Current, _auth, _proof, _shop
from app.service_settings import (
    Service,
    ServiceSettings,
    Versioned,
    change_settings,
    settings_for,
    settings_history,
)
from app.shop import ConflictError, _clean

router = APIRouter(prefix="/api/services")


def _integer(value: object) -> int:
    if not isinstance(value, str) or not re.fullmatch(r"0|[1-9][0-9]{0,18}", value):
        raise ValueError("Expected exact decimal string")
    return int(value)


class Update(Confirmed):
    revision: int = Field(ge=0, lt=2**63, strict=True)
    value: ServiceSettings
    api_key: SecretStr | None = Field(default=None, max_length=38, repr=False)

    @field_validator("revision", mode="before")
    @classmethod
    def exact_revision(cls, value: object) -> int:
        return _integer(value)

    @field_validator("value", mode="before")
    @classmethod
    def complete(cls, value: object) -> dict[str, object]:
        if (
            not isinstance(value, dict)
            or value.keys() != ServiceSettings.model_fields.keys()
        ):
            raise ValueError("Incomplete settings")
        return {
            name: item if name in ("enabled", "provider") else _integer(item)
            for name, item in value.items()
        }

    def intent(self, service: Service) -> dict[str, object]:
        self.value.check_service(service)
        if "trial_" in _clean(self.reason, 1, 160).lower():
            raise ValueError("Private audit data")
        # خروجی SecretStr همه کلیدها را یکسان می‌کند. حذف، حفظ و هر مقدار جدید متفاوت‌اند.
        fingerprint = None
        if self.api_key is not None:
            raw = self.api_key.get_secret_value()
            if raw and not re.fullmatch(r"trial_[0-9a-f]{32}", raw):
                raise ValueError("Only simulated credentials are supported")
            fingerprint = sha256(raw.encode()).hexdigest()
        return {
            "scope": f"/api/services/{service}/settings",
            "change": self.model_dump(mode="json", exclude={"api_key", "proof"}),
            "key_digest": fingerprint,
        }


class Verified(Update):
    proof: Proof | None = Field(default=None, repr=False)


class Pagination(Body):
    page: int = Field(default=1, ge=1, le=1_000_000)
    size: int = Field(default=10, ge=1, le=30)


def _settings(saved: Versioned) -> dict[str, object]:
    return {
        "trial": True,
        "revision": str(saved.revision),
        "has_key": saved.has_key,
        "value": {
            k: str(v) if type(v) is int else v
            for k, v in saved.value.model_dump().items()
        },
    }


@router.get("/{service}/settings")
async def settings(
    request: Request, user: Current, service: Service
) -> dict[str, object]:
    return _settings(await settings_for(_shop(request), user.actor_id, service))


async def _intent(
    request: Request, actor: int, service: Service, body: Update
) -> dict[str, object]:
    current = await settings_for(_shop(request), actor, service)
    if current.revision != body.revision:
        raise ConflictError
    return body.intent(service)


@router.post("/{service}/settings/challenge")
async def challenge(
    request: Request, user: Current, service: Service, body: Update
) -> dict[str, object]:
    intent = await _intent(request, user.actor_id, service, body)
    return await _proof(request).begin(user, intent)


@router.post("/{service}/settings")
async def update(
    request: Request, user: Current, service: Service, body: Verified
) -> dict[str, object]:
    intent = await _intent(request, user.actor_id, service, body)
    if body.proof is None:
        raise HTTPException(403, "invalid_proof")
    await _proof(request).verify(user, intent, body.proof)
    if await _auth(request).session(request) != user:
        raise PermissionError
    # تغییر نسخه و دسترسی هم‌زمان زیر قفل سرویس مشترک دوباره کنترل می‌شوند.
    saved = await change_settings(
        _shop(request),
        user.actor_id,
        service,
        body.revision,
        body.value,
        body.reason,
        confirmed=body.confirmed,
        api_key=body.api_key,
        data_key=request.app.state.data_key,
    )
    return _settings(saved)


@router.get("/{service}/history")
async def history(
    request: Request,
    user: Current,
    service: Service,
    params: Annotated[Pagination, Query()],
) -> dict[str, object]:
    rows = await settings_history(
        _shop(request), user.actor_id, service, page=params.page, size=params.size
    )
    return {
        "items": [
            {
                **_settings(r.settings),
                "at": r.at,
                "reason": r.reason,
                "by_self": r.by_self,
            }
            for r in rows
        ],
        "more": bool(rows and rows[-1].settings.revision > 1),
    }


@router.get("/{service}/status")
async def status(
    request: Request, user: Current, service: Service
) -> dict[str, object]:
    saved = await settings_for(_shop(request), user.actor_id, service)
    return {
        "revision": str(saved.revision),
        "provider": saved.value.provider,
        "mode": "simulation" if saved.value.enabled else "disabled",
        "connected": False,
        "has_key": saved.has_key,
    }
