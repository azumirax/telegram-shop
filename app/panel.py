"""درگاه وب. کنترل مجوز تغییر در تراکنش سرویس مشترک انجام می‌شود."""

import hmac
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field, SecretStr

from app.access import Permission, Role
from app.auth import Auth, Session
from app.owner_proof import OwnerProof
from app.shop import DEFAULT_NAME, Shop, Snapshot

router = APIRouter(prefix="/api")


class Body(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)


class Login(Body):
    username: str = Field(min_length=1, max_length=64)
    password: SecretStr = Field(min_length=1, max_length=128)


class Change(Body):
    revision: int = Field(ge=0, strict=True)
    reason: str = Field(min_length=1, max_length=160)


class NameChange(Change):
    reason: str = Field(default="", max_length=160)
    shop_name: str = Field(min_length=2, max_length=40)


class GrantsChange(Change):
    grants: list[Permission] = Field(max_length=7)


def _auth(request: Request) -> Auth:
    if devices := getattr(request.app.state, "devices", None):
        settings = devices.current()
        return Auth(request.app.state.cache, settings.accounts(), settings.panel_origin)
    auth: Auth = request.app.state.auth
    return auth


def _proof(request: Request) -> OwnerProof:
    if devices := getattr(request.app.state, "devices", None):
        return OwnerProof(request.app.state.cache, devices.current())
    proof: OwnerProof | None = getattr(request.app.state, "owner_proof", None)
    if proof is None:
        raise HTTPException(503, "proof_unavailable")
    return proof


def _shop(request: Request) -> Shop:
    shop: Shop | None = request.app.state.shop
    if shop is None:
        raise HTTPException(503, "unavailable")
    return shop


async def _session(request: Request) -> Session:
    return await _auth(request).session(request)


Current = Annotated[Session, Depends(_session)]


def _state(request: Request, user: Session, snapshot: Snapshot) -> dict[str, object]:
    policy = snapshot.policy
    role = policy.role_for(user.actor_id)
    if role is Role.CUSTOMER:
        raise PermissionError
    owner = role is Role.OWNER
    permissions = [p.value for p in Permission if policy.allows(user.actor_id, p)]
    edit = policy.allows(user.actor_id, Permission.MANAGE_APPEARANCE)
    manager = None
    if owner and policy.manager_id is not None:
        manager = {"name": snapshot.manager_name, "grants": sorted(policy.grants)}
    trial = owner and _shop(request).trial_owner_id == user.actor_id
    scope = None
    if (
        owner
        and (key := getattr(request.app.state, "data_key", None))
        and key.get_secret_value()
    ):
        # فقط مرز حافظه موقت فرم پس از ورود دوباره. هیچ مجوزی از این مقدار گرفته نمی‌شود.
        scope = hmac.digest(
            key.get_secret_value().encode(),
            f"sales-draft:{user.actor_id}".encode(),
            "sha256",
        ).hex()
    return {
        "csrf": user.csrf,
        "role": role.value,
        "services_trial": trial,
        "sales_admin": owner,
        "sales_scope": scope,
        "name": snapshot.owner_name if owner else snapshot.manager_name,
        "permissions": permissions,
        "manager": manager,
        "revision": snapshot.revision,
        "shop_name": snapshot.shop_name,
        "default_shop_name": DEFAULT_NAME,
        "appearance": snapshot.appearance.model_dump(mode="json") if edit else None,
        "bot_url": request.app.state.bot_url if edit else "",
    }


@router.post("/login")
async def login(request: Request, response: Response, body: Login) -> dict[str, object]:
    user = await _auth(request).login(
        request, response, body.username, body.password.get_secret_value()
    )
    return _state(request, user, await _shop(request).snapshot())


@router.get("/session")
async def session(request: Request, user: Current) -> dict[str, object]:
    return _state(request, user, await _shop(request).snapshot())


@router.post("/logout", status_code=204)
async def logout(request: Request, user: Current) -> Response:
    response = Response(status_code=204)
    await _auth(request).logout(request, response)
    return response


@router.post("/settings")
async def settings(
    request: Request, user: Current, body: NameChange
) -> dict[str, object]:
    updated = await _shop(request).change_name(
        user.actor_id, body.revision, body.shop_name, body.reason
    )
    return _state(request, user, updated)


@router.post("/grants")
async def grants(
    request: Request, user: Current, body: GrantsChange
) -> dict[str, object]:
    if len(set(body.grants)) != len(body.grants):
        raise ValueError("Duplicate grant")
    updated = await _shop(request).change_grants(
        user.actor_id, body.revision, frozenset(body.grants), body.reason
    )
    return _state(request, user, updated)


@router.get("/history")
async def history(
    request: Request,
    user: Current,
    q: Annotated[str, Query(max_length=100)] = "",
    source: str = "",
    role: str = "",
    kind: str = "",
    days: int = 0,
    page: Annotated[int, Query(ge=1, le=1_000_000)] = 1,
    size: int = 4,
) -> dict[str, object]:
    return await _shop(request).history(
        user.actor_id, q, source, role, days, page, size, kind
    )
