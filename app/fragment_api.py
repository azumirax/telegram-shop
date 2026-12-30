"""کنترل دامنهٔ فروش جاری. هیچ مسیری برای تنظیم کیف، نشست فرگمنت یا ارسال واقعی ندارد."""

from dataclasses import asdict
from hashlib import sha256
from typing import Literal, Self
from uuid import UUID

from fastapi import APIRouter, Request
from pydantic import UUID4, Field, field_validator, model_validator
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from app.finance_api import Confirmed
from app.fragment_dispatch import Dispatcher, lookup_allowed, release
from app.fragment_policy import (
    LIVE_WALLET,
    PURCHASE_WALLET,
    Part,
    Section,
    audit,
    current,
    save,
    unpack_policy,
    used,
    validate_part,
)
from app.fragment_sales import Sales
from app.owner_proof import Proof
from app.panel import Body, Current, _auth, _proof, _shop
from app.private_data import PrivateData
from app.rules import owner_only
from app.sales_mode import control
from app.shop import ConflictError, Shop, _clean
from app.ton_api import _unpack, _wire
from app.ton_operations import Supply
from app.ton_sales import add_stock, inventory
from app.wallet import _now

router = APIRouter(prefix="/api/sales")


class Change(Confirmed):
    action: Literal["configure", "resume", "approve", "reject", "supply"]
    revision: int = Field(ge=0, lt=2**63, strict=True)
    trial: bool = Field(default=True, strict=True)
    sales_revision: int | None = Field(default=None, gt=0, strict=True)
    value: Part | None = None
    section: Section | None = None
    change_id: UUID4 | None = None
    supply: dict[str, str] | None = None
    order_id: UUID | None = None

    @field_validator("revision", "value", "sales_revision", mode="before")
    @classmethod
    def exact(cls, value: object) -> object:
        return _unpack(value)

    @model_validator(mode="after")
    def shape(self) -> Self:
        if (
            (self.action == "configure") != (self.value is not None)
            or (self.action == "configure") != (self.section is not None)
            or (self.action == "configure") != (self.change_id is not None)
            or (self.action == "supply") != (self.supply is not None)
            or (self.action in ("approve", "reject")) != (self.order_id is not None)
        ):
            raise ValueError("Invalid scope")
        if self.section and self.value:
            validate_part(self.section, self.value)
        if self.supply is not None:
            self.document()
        _clean(self.reason, 1, 160)
        return self

    def document(self) -> Supply:
        return Supply.model_validate(
            {**(self.supply or {}), "confirmed": True, "reason": self.reason}
        )

    def intent(self, decision: str | None = None) -> dict[str, object]:
        intent: dict[str, object] = {
            "scope": "sales",
            "change": self.model_dump(mode="json", exclude={"proof"}),
        }
        if self.order_id is not None:
            if not decision:
                raise ConflictError
            intent["decision"] = decision
        return intent


class Verified(Change):
    proof: Proof


class Lookup(Body):
    order_id: UUID


def _worker(request: Request) -> Dispatcher:
    return Dispatcher(_shop(request), Sales(PrivateData(request.app.state.data_key)))


def _history(raw: dict[str, object], action: str) -> dict[str, object]:
    draft = unpack_policy(raw)
    operation, _, suffix = action.partition(":")
    section, _, change_id = suffix.partition(":")
    return {
        "action": operation,
        "section": section or None,
        "change_id": change_id or None,
        "completed": draft.completed(),
        "value": _wire(draft.fields()),
    }


async def _scope(
    shop: Shop, db: AsyncConnection, body: Change | None = None
) -> tuple[bool, int]:
    state = await control(db)
    setup = state.preparing_market(shop)
    trial = state.mode == "test" or (not shop.production_allowed and not setup)
    if body and (
        state.quarantine
        or (setup and body.action not in ("configure", "supply"))
        or body.trial != trial
        or (
            body.sales_revision != state.revision
            and not (
                trial and body.sales_revision is None and not shop.production_allowed
            )
        )
        or (
            not trial
            and (
                body.order_id or body.section in ("giveaway_stars", "giveaway_premium")
            )
        )
    ):
        raise ConflictError
    return trial, state.revision


async def report(
    shop: Shop, actor: int, order_id: UUID | None = None
) -> dict[str, object]:
    async with shop.engine.begin() as db:
        await owner_only(shop, db, actor)
        trial, revision = await _scope(shop, db)
        wallet = PURCHASE_WALLET if trial else LIVE_WALLET
        version = await current(db, lock=True, sandbox=trial)
        stock = await inventory(db, wallet)
        history = await db.execute(
            text(
                "SELECT * FROM shop.fragment_policy WHERE sandbox=:trial ORDER BY revision DESC LIMIT 50"
            ),
            {"trial": trial},
        )
        supplies = await db.execute(
            text("""SELECT d.terms,s.reason,s.at FROM shop.ton_stock s JOIN shop.ton_supply d USING(source)
           WHERE s.wallet=:w ORDER BY s.at DESC LIMIT 100"""),
            {"w": wallet},
        )
        rows = await db.execute(
            text("""
            SELECT o.id,o.service,o.total,o.state,o.created_at,s.amount,s.winners,s.nano,s.fee_estimate,s.revision,
            CASE WHEN o.state='delivered' AND CAST(:id AS uuid) IS NOT NULL
                THEN encode(r.receipt, 'hex') END AS receipt,
            CASE WHEN s.recipient='customer' AND o.state='delivered' THEN (
                SELECT CASE WHEN a.reason='customer_completion' AND a.detail->>'policy'='chain_and_accepted'
                                AND a.detail->'independent_receipt'='false'::jsonb THEN 'chain_and_accepted'
                            WHEN a.reason='customer_delivery' THEN 'independent_receipt' END
                FROM shop.fragment_audit a WHERE a.order_id=o.id AND a.detail->>'receipt'=encode(r.receipt,'hex')
                AND a.reason IN ('customer_completion','customer_delivery') ORDER BY a.id DESC LIMIT 1
            ) END AS completion,
            q.detail->'pricing' AS pricing, ev.detail->'earnings' AS earnings,
            r.cost,r.fee,r.fee_units,r.profit,ev.detail->'breakdown' AS breakdown,
            (s.recipient<>'customer' AND o.state='reserved' AND s.nano+s.fee_reserve>(p.value->>'auto_nano')::bigint AND NOT EXISTS(
                SELECT FROM shop.fragment_audit a WHERE a.order_id=o.id AND a.reason='approved')) needs_approval,
            CASE WHEN s.recipient='customer' AND o.state='unknown' THEN (
                SELECT CASE
                  WHEN (array_agg(a.reason ORDER BY a.id DESC))[1]='customer_recheck' THEN 'customer_recheck'
                  WHEN bool_or(a.reason='accepted') THEN 'customer_settling'
                  WHEN bool_or(a.reason='customer_chain') THEN 'customer_report'
                  WHEN bool_or(a.reason='customer_broadcast' OR (o.sandbox AND a.reason='customer_submit'))
                     THEN 'customer_broadcast'
                  ELSE 'unknown' END FROM shop.fragment_audit a WHERE a.order_id=o.id
            ) ELSE coalesce((SELECT a.reason FROM shop.fragment_audit a WHERE a.order_id=o.id
            AND a.reason<>'evidence' ORDER BY a.id DESC LIMIT 1),'') END reason,
            s.recipient
            FROM shop.orders o JOIN shop.fragment_sales s ON o.id=s.order_id
            JOIN shop.fragment_policy p USING(revision)
            LEFT JOIN shop.order_results r ON r.order_id=o.id
            LEFT JOIN shop.order_events ev ON ev.order_id=o.id AND ev.state=o.state
            LEFT JOIN shop.order_events q ON q.order_id=o.id AND q.state='quoted'
            WHERE (o.user_id=:actor OR s.recipient='customer') AND s.wallet=:w AND (CAST(:id AS uuid) IS NULL OR o.id=:id)
            ORDER BY (o.state IN ('reserved','unknown')) DESC,o.created_at DESC LIMIT 100
        """),
            {"actor": actor, "w": wallet, "id": order_id},
        )
        items = []
        for r in rows:
            detail = r.breakdown or {}
            extras = r.cost - detail["purchase_toman"] if detail else None
            items.append(
                _wire(
                    {
                        "id": str(r.id),
                        "kind": r.service.removeprefix("fragment_"),
                        "amount": r.amount,
                        "winners": r.winners,
                        "total": r.total,
                        "nano": r.nano,
                        "fee_estimate": r.fee_estimate,
                        "state": r.state,
                        "needs_approval": r.needs_approval,
                        "reason": r.reason,
                        "at": r.created_at,
                        "revision": r.revision,
                        "receipt": r.receipt,
                        "completion": r.completion,
                        "pricing": {
                            k: r.pricing[k]
                            for k in (
                                "rate_source",
                                "rate_at",
                                "rate_toman",
                                "book",
                                "replacement",
                                "cost",
                            )
                        }
                        if r.pricing
                        else None,
                        "earnings": {
                            k: r.earnings[k] for k in ("sale_profit", "inventory_gain")
                        }
                        if r.earnings
                        else None,
                        "cost": r.cost,
                        "fee": r.fee,
                        "fee_units": r.fee_units,
                        "profit": r.profit,
                        "extras": extras,
                        "recipient": r.recipient,
                        "breakdown": detail or None,
                    }
                )
            )
        if order_id and not items:
            raise PermissionError
        draft = version.draft()
        return {
            "trial": trial,
            "setup": not trial and not shop.production_allowed,
            "sales_revision": str(revision),
            "connected": False,
            "revision": str(version.revision),
            "paused": version.paused,
            "cause": version.cause,
            "at": version.at,
            "value": _wire(draft.fields()),
            "completed": draft.completed(),
            "ready": bool(version.value and version.value.ready()),
            "stock": _wire(asdict(stock)),
            "used": _wire(dict(await used(db, wallet=wallet))),
            "orders": items,
            "history": [
                {
                    "at": h.at,
                    "revision": str(h.revision),
                    **_history(h.value, h.action),
                    "reason": h.reason,
                    "paused": h.paused,
                }
                for h in history
            ],
            "supplies": [dict(**s.terms, reason=s.reason, at=s.at) for s in supplies],
        }


@router.get("")
async def summary(
    request: Request, user: Current, order_id: UUID | None = None
) -> dict[str, object]:
    shop = _shop(request)
    result = await report(shop, user.actor_id, order_id)
    if result["trial"] is False:
        from app.fragment_provider import product_status

        async with shop.engine.connect() as db:
            version = await current(db, sandbox=False)
        if str(version.revision) != result["revision"]:
            raise ConflictError
        products = await product_status(shop, request.app.state.data_key, version)
        result["connected"] = any(not errors for errors in products.values())
        result["products"] = {kind: not errors for kind, errors in products.items()}
    return result


@router.post("/stop")
async def stop(request: Request, user: Current) -> dict[str, object]:
    shop = _shop(request)
    async with shop.engine.begin() as db:
        await owner_only(shop, db, user.actor_id)
        trial, _ = await _scope(shop, db)
        v = await current(db, lock=True, sandbox=trial)
        if v.cause not in ("manual", "security", "failures"):
            await save(
                db, user.actor_id, v, "manual", "توقف فوری پرداخت به درخواست مالک"
            )
    return await report(shop, user.actor_id)


@router.post("/status")
async def status(request: Request, user: Current, body: Lookup) -> dict[str, object]:
    shop = _shop(request)
    async with shop.engine.begin() as db:
        await owner_only(shop, db, user.actor_id)
        trial, _ = await _scope(shop, db)
        customer = await db.scalar(
            text(
                """SELECT s.recipient='customer' FROM shop.fragment_sales s
                JOIN shop.orders o ON o.id=s.order_id
                WHERE o.id=:key AND s.wallet=:wallet FOR UPDATE OF o"""
            ),
            {"key": body.order_id, "wallet": PURCHASE_WALLET if trial else LIVE_WALLET},
        )
        if customer is None or (await control(db)).quarantine:
            raise PermissionError
        if (
            customer is True
            and not await lookup_allowed(db, body.order_id)
            and await db.scalar(
                text("""
                SELECT state='unknown' AND NOT EXISTS (
                    SELECT FROM shop.fragment_audit WHERE order_id=:key AND reason='accepted'
                ) FROM shop.orders WHERE id=:key
                """),
                {"key": body.order_id},
            )
        ):
            await audit(db, user.actor_id, body.order_id, "customer_recheck")
    if customer is not True:
        await _worker(request).status(body.order_id)
    return await report(shop, user.actor_id, body.order_id)


async def _decision(request: Request, db: AsyncConnection, body: Change) -> str | None:
    if body.order_id is None:
        return None
    worker = _worker(request)
    try:
        account = await worker.account(db, body.order_id)
    except LookupError:
        raise PermissionError from None
    sale = await worker.sales.read(account, body.order_id)
    if not sale.needs_approval or sale.approval_blocked:
        raise ConflictError
    return sale.decision_hash


@router.post("/challenge")
async def challenge(request: Request, user: Current, body: Change) -> dict[str, object]:
    shop = _shop(request)
    async with shop.engine.begin() as db:
        await owner_only(shop, db, user.actor_id)
        if body.sales_revision is None:
            raise ConflictError
        await _scope(shop, db, body)
        decision = await _decision(request, db, body)
        version = await current(db, lock=True, sandbox=body.trial)
        if version.revision != body.revision:
            raise ConflictError
        if body.action == "resume":
            version.resume_cause()
    result: dict[str, object] = await _proof(request).begin(user, body.intent(decision))
    return result


async def commit(
    shop: Shop,
    actor: int,
    body: Change,
    sales: Sales | None = None,
    *,
    decision: str | None = None,
) -> None:
    async with shop.engine.begin() as db:
        await owner_only(shop, db, actor)
        await _scope(shop, db, body)
        if body.order_id:
            if sales is None:
                raise PermissionError
            account = await Dispatcher(shop, sales).account(db, body.order_id)
            sale = await sales.read(account, body.order_id)
            v = await current(db, lock=True)
            if (
                not sale.needs_approval
                or sale.approval_blocked
                or body.revision != v.revision
                or decision != sale.decision_hash
            ):
                raise ConflictError
            if body.action == "approve":
                if (await _now(db)) >= sale.order.expires_at:
                    raise ConflictError
                await sales.recheck(db, v, sale)
                await audit(
                    db,
                    actor,
                    body.order_id,
                    "approved",
                    {"reason": body.reason, "decision": decision},
                )
            else:
                await release(account, sale, "declined", body.reason)
            return
        v = await current(db, lock=True, sandbox=body.trial)
        if v.revision != body.revision:
            raise ConflictError
        if body.action == "supply":
            doc = body.document()
            await add_stock(
                db,
                shop,
                actor,
                PURCHASE_WALLET if body.trial else LIVE_WALLET,
                source=sha256(
                    (b"trial-supply:" if body.trial else b"fragment-supply:")
                    + doc.source.upper().encode("ascii")
                ).digest(),
                nano=int(doc.nano),
                cost=doc.cost,
                reason=body.reason,
                confirmed=doc.confirmed,
                terms=doc.model_dump(exclude={"reason", "confirmed"}),
            )
        else:
            await save(
                db,
                actor,
                v,
                body.action,
                body.reason,
                value=body.value,
                section=body.section,
                change_id=body.change_id,
            )


@router.post("/change")
async def change(request: Request, user: Current, body: Verified) -> dict[str, object]:
    shop = _shop(request)
    async with shop.engine.begin() as db:
        await owner_only(shop, db, user.actor_id)
        if body.sales_revision is None:
            raise ConflictError
        await _scope(shop, db, body)
        decision = await _decision(request, db, body)
    await _proof(request).verify(user, body.intent(decision), body.proof)
    if await _auth(request).session(request) != user:
        raise PermissionError
    await commit(
        shop,
        user.actor_id,
        body,
        _worker(request).sales if body.order_id else None,
        decision=decision,
    )
    return await report(shop, user.actor_id)
