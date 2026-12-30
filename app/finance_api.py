"""ورودی احراز شده وب برای عملیات فاز سوم."""

from typing import Annotated, Literal, Self
from uuid import UUID

from fastapi import APIRouter, HTTPException, Query, Request, Response
from pydantic import Field, StrictBool, model_validator

from app import cards, channels
from app.operations import Report, credit_info, current_policy, report
from app.panel import Body, Current, _shop
from app.receipts import image
from app.rules import Amount, Channel, Policy, Rules, change_policy
from app.wallet import discrepancy, manual_credit, review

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
    reason: str = Field(default="", max_length=160)
    revision: int = Field(ge=0, strict=True)
    rules: Rules


class Payment(Confirmed):
    user_id: UserId
    id: UUID
    amount: Annotated[Amount, Field(strict=True)]


class Credit(Payment):
    sales_revision: int = Field(strict=True, gt=0)
    transfer: Reference


class Discrepancy(Payment):
    revision: int = Field(strict=True, ge=0)
    resolved: StrictBool
    bank_amount: Annotated[Amount, Field(strict=True)] | None = None
    transfer: Reference | None = None


class Review(Discrepancy):
    approve: StrictBool
    matched: StrictBool
    transfer: Reference | None

    @model_validator(mode="after")
    def check_review(self) -> Self:
        if self.approve != self.matched or self.approve != (self.transfer is not None):
            raise ValueError("Invalid bank reference")
        if self.approve == self.resolved or self.approve != (
            self.bank_amount is not None
        ):
            raise ValueError("Confirm bank amount or disposition of funds")
        return self


@router.get("/credit-info")
async def customer(request: Request, user: Current, user_id: int) -> dict[str, object]:
    return await credit_info(_shop(request), user.actor_id, user_id)


@router.get("/deposits/{key}/receipt")
async def receipt(request: Request, user: Current, key: UUID) -> Response:
    try:
        body = await image(
            _shop(request), user.actor_id, key, request.app.state.data_key
        )
    except LookupError:
        raise HTTPException(404, "not_found") from None
    except ValueError:
        raise HTTPException(503, "unavailable") from None
    return Response(
        body,
        media_type="image/jpeg",
        headers={"Cross-Origin-Resource-Policy": "same-origin"},
    )


@router.post("/discrepancy")
async def flag(request: Request, user: Current, body: Discrepancy) -> dict[str, str]:
    state = await discrepancy(
        _shop(request),
        user.actor_id,
        body.user_id,
        body.id,
        amount=body.amount,
        revision=body.revision,
        reason=body.reason,
        resolved=body.resolved,
        bank_amount=body.bank_amount,
        transfer=body.transfer,
    )
    return {"state": state}


@router.get("/rules")
async def rules(
    request: Request, user: Current, section: Literal["card"] | None = None
) -> Policy | dict[str, object]:
    if section == "card":
        return await cards.settings(
            _shop(request), user.actor_id, request.app.state.data_key
        )
    return await current_policy(_shop(request), user.actor_id)


@router.post("/rules")
async def save_rules(
    request: Request,
    user: Current,
    body: PolicyChange | cards.CardChange,
    section: Literal["card"] | None = None,
) -> Policy | dict[str, object]:
    if section == "card" and isinstance(body, cards.CardChange):
        return await cards.settings(
            _shop(request), user.actor_id, request.app.state.data_key, body
        )
    if section is not None or not isinstance(body, PolicyChange):
        raise ValueError("Wrong settings section")

    async def check(items: tuple[Channel, ...]) -> None:
        await channels.request_check(request.app.state.cache, items)

    try:
        return await change_policy(
            _shop(request),
            user.actor_id,
            body.revision,
            body.rules,
            body.reason,
            from_panel=True,
            check_channels=check,
        )
    except channels.ChannelError as exc:
        raise HTTPException(422, f"channel_{exc.reason}_{exc.index}") from None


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
        sales_revision=body.sales_revision,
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
        revision=body.revision,
        bank_amount=body.bank_amount,
        matched=body.matched,
        resolved=body.resolved,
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
