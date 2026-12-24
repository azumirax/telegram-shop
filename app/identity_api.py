"""ارائه مدارک فقط از مسیر نشست مجاز با ثبت دسترسی و کنترل نسخه."""

from typing import Annotated, Any, Literal

from fastapi import APIRouter, HTTPException, Query, Request, Response
from pydantic import Field, StrictBool

from app import identity
from app.finance_api import Confirmed
from app.panel import Body, Current, _shop

router = APIRouter(prefix="/api/identity")


class Selection(Body):
    id: int = Field(strict=True, ge=1, lt=2**63)
    revision: int = Field(strict=True, ge=1, lt=2**63)


class Media(Selection):
    kind: Literal["card", "pledge", "video"]


class Decision(Confirmed, Selection):
    policy_revision: int = Field(strict=True, ge=0)
    decision: Literal["approved", "rejected", "correction"]
    correction: Literal["card", "pledge", "video", "pan"] | None
    checks: list[StrictBool] = Field(min_length=1, max_length=8)


@router.get("")
async def cases(
    request: Request,
    user: Current,
    page: int = 1,
    size: int = 10,
    q: Annotated[str, Query(max_length=64)] = "",
    state: str = "",
) -> dict[str, Any]:
    return await identity.queue(_shop(request), user.actor_id, page, size, q, state)


@router.post("/media")
async def media(request: Request, user: Current, body: Media) -> Response:
    key = request.app.state.data_key
    if not key.get_secret_value():
        raise HTTPException(503, "unavailable")
    data = await identity.media(
        _shop(request), user.actor_id, key, body.id, body.revision, body.kind
    )
    return Response(
        data,
        media_type="video/mp4" if body.kind == "video" else "image/jpeg",
        headers={"Cross-Origin-Resource-Policy": "same-origin"},
    )


@router.post("/decision")
async def decide(request: Request, user: Current, body: Decision) -> dict[str, str]:
    state = await identity.decide(
        _shop(request),
        user.actor_id,
        body.id,
        body.revision,
        body.policy_revision,
        body.decision,
        body.correction,
        body.checks,
        body.reason,
    )
    return {"state": state}
