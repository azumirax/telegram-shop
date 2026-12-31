"""اسناد تامین آزمایش و سابقه بررسی مستقل از دفترکل و تراکنش شبکه."""

import hashlib
from dataclasses import asdict
from typing import Annotated, Literal

from fastapi import APIRouter, Query, Request
from pydantic import Field, model_validator
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from app import ton_proof
from app.finance_api import Confirmed
from app.panel import Current, _shop
from app.rules import owner_only
from app.shop import ConflictError, Shop, _clean
from app.ton_runtime import DEPOSIT_WALLET, SALE_WALLET
from app.ton_sales import inventory, record_stock

router = APIRouter(prefix="/api/ton")
Ref = Annotated[str, Field(pattern=r"^[a-zA-Z0-9_-]{3,64}$")]
Amount = Annotated[str, Field(pattern=r"^(0|[1-9][0-9]{0,18})$")]
_HASH = r"^[A-Fa-f0-9]{64}$"


class Supply(Confirmed):
    method: Literal["ton", "usdt"] = "usdt"
    other_toman: Amount = "0"
    source: Ref
    nano: Amount
    usdt_micro: Amount
    purchase_toman: Amount
    reference_toman: Amount
    trade_toman: Amount
    withdrawal_toman: Amount
    conversion_toman: Amount

    @property
    def cost(self) -> int:
        return sum(
            map(
                int,
                (
                    self.purchase_toman,
                    self.trade_toman,
                    self.withdrawal_toman,
                    self.conversion_toman,
                    self.other_toman,
                ),
            )
        )

    @model_validator(mode="after")
    def bounded(self) -> "Supply":
        if self.method == "ton":
            if any(
                int(v)
                for v in (self.usdt_micro, self.reference_toman, self.conversion_toman)
            ):
                raise ValueError("Unexpected conversion")
        elif not all(
            0 < int(v) < 2**63 for v in (self.usdt_micro, self.reference_toman)
        ):
            raise ValueError("Missing conversion")
        if not all(
            0 < int(v) < 2**63
            for v in (
                self.nano,
                self.purchase_toman,
                self.cost,
            )
        ):
            raise ValueError("Invalid purchase")
        return self


class VerifiedSupply(Supply, ton_proof.Secured):
    pass


class Review(Confirmed):
    revision: Amount
    tx: str = Field(pattern=_HASH)
    evidence: Ref
    decision: Literal["pending", "rejected"]


async def _owner(shop: Shop, actor: int, db: AsyncConnection) -> None:
    if not actor or shop.trial_owner_id != actor:
        raise PermissionError
    await owner_only(shop, db, actor)


async def supplies(shop: Shop, actor: int) -> dict[str, object]:
    async with shop.engine.begin() as db:
        await _owner(shop, actor, db)
        stock = await inventory(db, SALE_WALLET)
        history = await db.execute(
            text("""
            SELECT d.terms,s.reason,s.at FROM shop.ton_stock s JOIN shop.ton_supply d USING(source)
            WHERE s.sandbox AND s.wallet=:wallet AND s.actor_id=:actor ORDER BY s.at DESC LIMIT 100
        """),
            {"wallet": SALE_WALLET, "actor": actor},
        )
        return {
            "stock": {k: str(v) for k, v in asdict(stock).items()},
            "items": [{**r.terms, "at": r.at, "reason": r.reason} for r in history],
        }


async def register(shop: Shop, actor: int, body: Supply) -> None:
    if not actor or actor != shop.trial_owner_id:
        raise PermissionError
    source = hashlib.sha256(
        b"trial-supply:" + body.source.upper().encode("ascii")
    ).digest()
    await record_stock(
        shop,
        actor,
        SALE_WALLET,
        source=source,
        nano=int(body.nano),
        cost=body.cost,
        reason=body.reason,
        confirmed=body.confirmed,
        terms=body.model_dump(exclude={"reason", "confirmed"}),
    )


async def review(
    shop: Shop, actor: int, tx: str, body: Review | None = None
) -> dict[str, object]:
    raw = bytes.fromhex(tx)
    async with shop.engine.begin() as db:
        await _owner(shop, actor, db)
        if not await db.scalar(
            text("""
            SELECT t.tx FROM shop.ton_incoming t LEFT JOIN shop.ton_invoices i ON t.invoice_id=i.id
            WHERE t.tx=:tx AND (t.wallet=:wallet OR t.wallet IN (SELECT id FROM shop.ton_wallets WHERE role='receive')) AND t.outcome<>'credited'
                AND (t.invoice_id IS NULL OR (i.user_id=:actor AND i.sandbox AND i.wallet=t.wallet))
            FOR UPDATE OF t
        """),
            {"tx": raw, "wallet": DEPOSIT_WALLET, "actor": actor},
        ):
            raise PermissionError
        revision = int(
            await db.scalar(
                text("SELECT max(revision) FROM shop.ton_reviews WHERE tx=:tx"),
                {"tx": raw},
            )
            or 0
        )
        if body:
            if int(body.revision) != revision or bytes.fromhex(body.tx) != raw:
                raise ConflictError
            revision += 1
            await db.execute(
                text("""
                INSERT INTO shop.ton_reviews(tx,revision,actor,reason,evidence,decision)
                VALUES(:tx,:revision,:actor,:reason,:evidence,:decision)
            """),
                {
                    "tx": raw,
                    "revision": revision,
                    "actor": actor,
                    "reason": _clean(body.reason, 1, 160),
                    "evidence": body.evidence,
                    "decision": body.decision,
                },
            )
        rows = await db.execute(
            text("""
            SELECT revision::text AS revision,at,reason,evidence,decision FROM shop.ton_reviews
            WHERE tx=:tx ORDER BY ton_reviews.revision DESC LIMIT 100
        """),
            {"tx": raw},
        )
        return {"revision": str(revision), "items": [dict(r) for r in rows.mappings()]}


@router.get("/supply")
async def list_supply(request: Request, user: Current) -> dict[str, object]:
    return await supplies(_shop(request), user.actor_id)


@router.post("/supply/challenge")
async def supply_challenge(
    request: Request, user: Current, body: Supply
) -> dict[str, object]:
    return await ton_proof.begin(request, user, body)


@router.post("/supply")
async def new_supply(
    request: Request, user: Current, body: VerifiedSupply
) -> dict[str, object]:
    shop = _shop(request)
    await ton_proof.verify(request, user, body)
    # فقط سند تامین به ثبت موجودی می‌رسد. اطلاعات احراز وارد terms نمی‌شود.
    document = Supply.model_validate(body.model_dump(exclude={"proof"}))
    await register(shop, user.actor_id, document)
    return await supplies(shop, user.actor_id)


@router.get("/review")
async def list_reviews(
    request: Request, user: Current, tx: Annotated[str, Query(pattern=_HASH)]
) -> dict[str, object]:
    return await review(_shop(request), user.actor_id, tx)


@router.post("/review")
async def save_review(
    request: Request, user: Current, body: Review
) -> dict[str, object]:
    return await review(_shop(request), user.actor_id, body.tx, body)
