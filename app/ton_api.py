"""پنل TON. گزارش‌های شبیه‌سازی از مشاهده عمومی تتر جدا می‌مانند."""

import re
from dataclasses import asdict
from typing import Annotated

from fastapi import APIRouter, Query, Request
from pydantic import Field, field_validator

from app import ton_admin, ton_proof
from app.finance_api import Confirmed
from app.panel import Body, Current, _shop
from app.rules import owner_only
from app.shop import ConflictError, Shop
from app.swapwallet import SwapObserver, SwapUnavailable
from app.ton_reports import summary
from app.ton_risk import active_risk
from app.ton_runtime import SALE_WALLET
from app.ton_settings import (
    TonSettings,
    Versioned,
    change_settings,
    load_settings,
    settings_for,
    settings_history,
    trial_defaults,
)
from app.ton_wallet_api import router as wallets_router

router = APIRouter(prefix="/api/ton")
router.include_router(wallets_router)


def _wire(values: dict[str, object]) -> dict[str, object]:
    """Represent bigint amounts as strings before a browser can round them."""
    return {
        key: str(value)
        if type(value) is int
        else _wire(value)
        if isinstance(value, dict)
        else value
        for key, value in values.items()
    }


def _unpack(value: object) -> object:
    if isinstance(value, dict):
        return {key: _unpack(v) for key, v in value.items()}
    if isinstance(value, str) and re.fullmatch(r"0|[1-9][0-9]{0,18}", value):
        return int(value)
    return value


class Update(Confirmed):
    revision: int = Field(ge=0, lt=2**63, strict=True)
    value: TonSettings

    @field_validator("revision", "value", mode="before")
    @classmethod
    def exact(cls, value: object) -> object:
        return _unpack(value)

    @field_validator("value")
    @classmethod
    def complete(cls, value: TonSettings) -> TonSettings:
        if value.model_fields_set != TonSettings.model_fields.keys() or (
            value.pricing
            and value.pricing.model_fields_set
            != type(value.pricing).model_fields.keys()
        ):
            raise ValueError("Incomplete settings")
        return value


class VerifiedUpdate(Update, ton_proof.Secured):
    pass


class Pagination(Body):
    page: int = Field(default=1, ge=1, le=1_000_000)
    size: int = Field(default=10, ge=1, le=30)


class Filter(Pagination):
    q: str = Field(default="", max_length=64)
    state: str = Field(default="", max_length=16)


def _settings(settings: Versioned, trial: bool) -> dict[str, object]:
    return {
        "trial": trial,
        "revision": str(settings.revision),
        "value": _wire(settings.value.model_dump()),
    }


@router.get("/settings")
async def settings(request: Request, user: Current) -> dict[str, object]:
    shop = _shop(request)
    saved = await settings_for(shop, user.actor_id)
    result = _settings(saved, bool(shop.trial_owner_id))
    if saved.revision == 0 and shop.trial_owner_id == user.actor_id:
        result["trial_defaults"] = _wire(trial_defaults().model_dump())
    return result


async def _previous(shop: Shop, actor: int, body: Update) -> TonSettings:
    current = await settings_for(shop, actor)
    if body.revision != current.revision:
        raise ConflictError
    return current.value


@router.post("/settings/challenge")
async def settings_challenge(
    request: Request, user: Current, body: Update
) -> dict[str, object]:
    await _previous(_shop(request), user.actor_id, body)
    return await ton_proof.begin(request, user, body)


@router.post("/settings")
async def update(
    request: Request, user: Current, body: VerifiedUpdate
) -> dict[str, object]:
    shop = _shop(request)
    previous = await _previous(shop, user.actor_id, body)
    refresh_only = (
        previous.pricing is not None
        and body.value.pricing is not None
        and previous.pricing.refresh_minutes != body.value.pricing.refresh_minutes
        and previous.model_dump(exclude={"pricing": {"refresh_minutes"}})
        == body.value.model_dump(exclude={"pricing": {"refresh_minutes"}})
    )
    if not refresh_only or body.proof is not None:
        await ton_proof.verify(request, user, body)
    # change_settings نسخه و مجوز را زیر قفل تنظیمات دوباره کنترل می‌کند.
    saved = await change_settings(
        shop,
        user.actor_id,
        body.revision,
        body.value,
        body.reason,
        confirmed=body.confirmed,
    )
    return _settings(saved, bool(shop.trial_owner_id))


@router.get("/history")
async def changes(
    request: Request, user: Current, params: Annotated[Pagination, Query()]
) -> dict[str, object]:
    rows = await settings_history(
        _shop(request), user.actor_id, page=params.page, size=params.size
    )
    return {
        "items": [
            {
                "revision": str(r.revision),
                "at": r.at,
                "role": r.actor_role,
                "by_self": r.by_self,
                "reason": r.reason,
                "previous": _wire(r.previous.model_dump()),
                "current": _wire(r.current.model_dump()),
            }
            for r in rows
        ],
        "more": bool(rows and rows[-1].revision > 1),
    }


@router.get("/orders")
async def orders(
    request: Request, user: Current, params: Annotated[Filter, Query()]
) -> dict[str, object]:
    shop = _shop(request)
    result = await ton_admin.orders(shop, user.actor_id, **params.model_dump())
    totals = await summary(shop, user.actor_id, SALE_WALLET)
    return {
        "items": [_wire(asdict(row)) for row in result.items],
        "total": result.total,
        "summary": {**_wire(asdict(totals)), "matches": totals.matches},
    }


@router.get("/deposits")
async def deposits(
    request: Request, user: Current, params: Annotated[Filter, Query()]
) -> dict[str, object]:
    result = await ton_admin.deposits(
        _shop(request), user.actor_id, **params.model_dump()
    )
    return {
        "items": [_wire(asdict(row)) for row in result.items],
        "total": result.total,
    }


async def _minutes(shop: Shop, actor: int) -> int:
    async with shop.engine.begin() as db:
        await owner_only(shop, db, actor)
        pricing = (await load_settings(db)).value.pricing
    return pricing.refresh_minutes if pricing else 5


def _status(
    observer: SwapObserver, minutes: int, jump_bps: int | None
) -> dict[str, object]:
    try:
        observer.current(minutes)
    except SwapUnavailable:
        available = False
    else:
        available = True
    last = observer.last_success
    prior = observer.previous_success
    jumped = bool(
        available and last and prior and jump_bps and last.jumped(prior.price, jump_bps)
    )
    return {
        "status": "jump" if jumped else observer.status,
        "available": available and not jumped,
        "source": "swap_wallet",
        "pair": "USDT/IRT",
        "financial_ready": False,
        "price": format(last.price, "f") if last else None,
        "received_at": last.received_at if last else None,
        "retry_not_before": observer.retry_not_before,
    }


@router.get("/status")
async def status(request: Request, user: Current) -> dict[str, object]:
    shop = _shop(request)
    minutes = await _minutes(shop, user.actor_id)
    limit = (
        (await active_risk(shop, user.actor_id)).jump_bps
        if shop.trial_owner_id
        else None
    )
    return _status(request.app.state.ton_observer, minutes, limit)


@router.post("/status")
async def check(request: Request, user: Current, body: Body) -> dict[str, object]:
    """Only a public reference price. No wallet calls, retries or changes to sale prices."""
    shop = _shop(request)
    observer: SwapObserver = request.app.state.ton_observer
    minutes = await _minutes(shop, user.actor_id)
    try:
        await observer.refresh_if_due(minutes)
    except SwapUnavailable:
        # The observer records the failure separately from the last successful reading.
        pass
    return await status(request, user)
