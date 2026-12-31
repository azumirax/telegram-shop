"""نسخه‌های محدودیت استعلام آزمایشی بازار، فقط برای مالک محیط آزمون."""

import re
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from fastapi import APIRouter, Request
from pydantic import Field
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from app import ton_proof
from app.finance_api import Confirmed
from app.omniston import Omniston
from app.panel import Current, _shop
from app.rules import RuleModel, owner_only
from app.shop import ConflictError, Shop, _clean
from app.swapwallet import SwapObserver
from app.ton_reference import Limits, Reference

router = APIRouter(prefix="/api/ton")
_HISTORY_SIZE = 10


class Risk(RuleModel):
    max_age_ms: int = Field(gt=0, le=5_000)
    skew_ms: int = Field(gt=0, le=1_000)
    timeout_ms: int = Field(gt=0, le=3_000)
    spread_bps: int = Field(gt=0, le=50)
    jump_bps: int = Field(gt=0, le=200)
    slippage_pips: int = Field(gt=0, le=5_000)

    def wire(self) -> dict[str, str]:
        return {k: str(v) for k, v in self.model_dump().items()}


_DEFAULT = Risk(
    max_age_ms=5000,
    skew_ms=1000,
    timeout_ms=3000,
    spread_bps=50,
    jump_bps=200,
    slippage_pips=5000,
)


class RiskUpdate(Confirmed):
    revision: str = Field(strict=True, pattern=r"^(0|[1-9][0-9]{0,18})$")
    value: dict[str, str]

    def validated(self) -> Risk:
        if self.confirmed is not True or int(self.revision) >= 2**63 - 1:
            raise ValueError("invalid_revision")
        if not all(re.fullmatch(r"[1-9][0-9]{0,3}", v) for v in self.value.values()):
            raise ValueError("invalid_limit")
        return Risk.model_validate({k: int(v) for k, v in self.value.items()})


class VerifiedRisk(RiskUpdate, ton_proof.Secured):
    pass


@dataclass(frozen=True)
class _Change:
    revision: int
    value: Risk
    reason: str
    at: datetime


async def _read(
    db: AsyncConnection, shop: Shop, actor: int, *, write: bool = False
) -> list[_Change]:
    await owner_only(shop, db, actor)
    if not actor or actor != shop.trial_owner_id:
        raise PermissionError
    # Protect the empty initial revision too. The shop policy lock is shared.
    await db.execute(
        text("SELECT pg_advisory_xact_lock(hashtext('shop.ton_risk'),1)")
        if write
        else text("SELECT pg_advisory_xact_lock_shared(hashtext('shop.ton_risk'),1)")
    )
    rows = await db.execute(
        text("""
        SELECT revision,value,reason,at FROM shop.ton_risk
        ORDER BY revision DESC LIMIT :size
    """),
        {"size": _HISTORY_SIZE},
    )
    return [
        _Change(row.revision, Risk.model_validate(row.value), row.reason, row.at)
        for row in rows
    ]


async def active_risk(shop: Shop, actor: int) -> Risk:
    async with shop.engine.begin() as db:
        rows = await _read(db, shop, actor)
    return rows[0].value if rows else _DEFAULT


async def reference_for(
    shop: Shop,
    actor: int,
    *,
    sandbox: bool = False,
    previous: tuple[int, Decimal] | None = None,
    observer: SwapObserver | None = None,
) -> Reference:
    """فقط ساخت خواننده از آخرین نسخه. تماس با بازار بیرون از تراکنش و با درخواست جداست."""
    risk = await active_risk(shop, actor)
    return Reference(
        Omniston(
            sandbox=sandbox,
            timeout_ms=risk.timeout_ms,
            max_age_ms=risk.max_age_ms,
            slippage_pips=risk.slippage_pips,
        ),
        Limits(
            timeout_ms=risk.timeout_ms,
            max_age_ms=risk.max_age_ms,
            skew_ms=risk.skew_ms,
            spread_bps=risk.spread_bps,
            jump_bps=risk.jump_bps,
        ),
        previous=previous,
        observer=observer,
    )


def _wire(rows: list[_Change]) -> dict[str, object]:
    return {
        "revision": str(rows[0].revision if rows else 0),
        "value": (rows[0].value if rows else _DEFAULT).wire(),
        "history": [
            {
                "revision": str(row.revision),
                "value": row.value.wire(),
                "reason": row.reason,
                "at": row.at.isoformat(),
            }
            for row in rows[:_HISTORY_SIZE]
        ],
    }


@router.get("/risk")
async def risk(request: Request, user: Current) -> dict[str, object]:
    shop = _shop(request)
    async with shop.engine.begin() as db:
        return _wire(await _read(db, shop, user.actor_id))


@router.post("/risk/challenge")
async def risk_challenge(
    request: Request, user: Current, body: RiskUpdate
) -> dict[str, object]:
    body.validated()
    shop = _shop(request)
    async with shop.engine.begin() as db:
        rows = await _read(db, shop, user.actor_id)
        if int(body.revision) != (rows[0].revision if rows else 0):
            raise ConflictError
    return await ton_proof.begin(request, user, body)


@router.post("/risk")
async def update_risk(
    request: Request, user: Current, body: VerifiedRisk
) -> dict[str, object]:
    shop = _shop(request)
    actor = user.actor_id
    value = body.validated()
    await ton_proof.verify(request, user, body)
    async with shop.engine.begin() as db:
        rows = await _read(db, shop, actor, write=True)
        reason = _clean(body.reason, 1, 160)
        revision = int(body.revision)
        if revision != (rows[0].revision if rows else 0):
            raise ConflictError
        if rows and value == rows[0].value:
            raise ValueError("unchanged")
        at = (
            await db.execute(
                text("""
            INSERT INTO shop.ton_risk(revision,actor,reason,value)
            VALUES (:revision,:actor,:reason,CAST(:value AS jsonb))
            RETURNING at
        """),
                {
                    "revision": revision + 1,
                    "actor": actor,
                    "reason": reason,
                    "value": value.model_dump_json(),
                },
            )
        ).scalar_one()
        return _wire([_Change(revision + 1, value, reason, at), *rows])
