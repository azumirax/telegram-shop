"""ورودی احراز شده وب برای عملیات فاز سوم."""

from typing import Annotated, Self
from uuid import UUID

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import Field, StrictBool, model_validator

from app.operations import Report, current_policy, report
from app.panel import Body, Current, _shop
from app.rules import Amount, Method, Policy, Rules, change_policy
from app.wallet import manual_credit, review

router = APIRouter(prefix="/api")
UserId = Annotated[int, Field(strict=True, ge=1, lt=2**52)]
Reference = Annotated[str, Field(min_length=6, max_length=96)]


class Confirmed(Body):
    confirmed: StrictBool
    reason: str = Field(min_length=1, max_length=160)

    @model_validator(mode="after")
    def require_confirmation(self) -> Self:
        if not self.confirmed:
            raise ValueError("Confirmation required")
        return self


class PolicyChange(Confirmed):
    revision: int = Field(ge=0, strict=True)
    rules: Rules


class Payment(Confirmed):
    user_id: UserId
    id: UUID
    amount: Annotated[Amount, Field(strict=True)]


class Credit(Payment):
    transfer: Reference


class Review(Payment):
    approve: StrictBool
    matched: StrictBool
    transfer: Reference | None

    @model_validator(mode="after")
    def check_review(self) -> Self:
        if self.approve != self.matched or self.approve != (self.transfer is not None):
            raise ValueError("Invalid bank reference")
        return self


@router.get("/rules")
async def rules(request: Request, user: Current) -> Policy:
    return await current_policy(_shop(request), user.actor_id)


@router.post("/rules")
async def save_rules(request: Request, user: Current, body: PolicyChange) -> Policy:
    if Method.GATEWAY in body.rules.methods:
        raise HTTPException(422, "gateway_unavailable")
    return await change_policy(
        _shop(request), user.actor_id, body.revision, body.rules, body.reason
    )


@router.post("/credit")
async def credit(request: Request, user: Current, body: Credit) -> dict[str, str]:
    state = await manual_credit(
        _shop(request),
        user.actor_id,
        body.user_id,
        body.id,
        body.amount,
        body.transfer,
        body.reason,
    )
    return {"state": state.value}


@router.post("/review")
async def decision(request: Request, user: Current, body: Review) -> dict[str, str]:
    state = await review(
        _shop(request),
        user.actor_id,
        body.user_id,
        body.id,
        amount=body.amount,
        transfer=body.transfer,
        reason=body.reason,
    )
    return {"state": state.value}


def register_report(kind: Report) -> None:
    @router.get("/" + kind.value, name=kind.name.lower())
    async def items(
        request: Request,
        user: Current,
        page: int = 1,
        size: int = 10,
        q: Annotated[str, Query(max_length=64)] = "",
        state: str = "",
    ) -> dict[str, object]:
        return await report(_shop(request), user.actor_id, kind, page, size, q, state)


for kind in Report:
    register_report(kind)
