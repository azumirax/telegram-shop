"""احراز مجدد برای یک تغییر مشخص TON، مستقل از نشست یا شاهد کیف."""

from fastapi import HTTPException, Request
from pydantic import Field

from app.auth import Session
from app.finance_api import Confirmed
from app.owner_proof import OwnerProof, Proof
from app.panel import _shop
from app.rules import owner_only
from app.shop import _clean


class Secured(Confirmed):
    proof: Proof | None = Field(default=None, repr=False)


def _intent(request: Request, body: Confirmed) -> dict[str, object]:
    return {
        "scope": request.scope["path"].removesuffix("/challenge"),
        "change": body.model_dump(mode="json", exclude={"proof"}),
    }


async def _service(request: Request, user: Session, body: Confirmed) -> OwnerProof:
    shop = _shop(request)
    async with shop.engine.begin() as db:
        await owner_only(shop, db, user.actor_id)
        if not user.actor_id or user.actor_id != shop.trial_owner_id:
            raise PermissionError
    _clean(body.reason, 1, 160)
    service: OwnerProof | None = getattr(request.app.state, "owner_proof", None)
    if service is None:
        raise HTTPException(503, "proof_unavailable")
    return service


async def begin(request: Request, user: Session, body: Confirmed) -> dict[str, object]:
    service = await _service(request, user, body)
    return await service.begin(user, _intent(request, body))


async def verify(request: Request, user: Session, body: Secured) -> None:
    service = await _service(request, user, body)
    if body.proof is None:
        raise HTTPException(403, "invalid_proof")
    await service.verify(user, _intent(request, body), body.proof)
    if await request.app.state.auth.session(request) != user:
        raise PermissionError
