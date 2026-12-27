"""مالک فقط نشانی عمومی را ثبت می‌کند. شاهد زنجیره و امضا مسیر جدا دارند."""

import json
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, Query, Request
from pydantic import Field, field_validator
from sqlalchemy import RowMapping, text
from sqlalchemy.ext.asyncio import AsyncConnection

from app import ton_proof
from app.finance_api import Confirmed
from app.panel import Body, Current, _shop
from app.rules import owner_only
from app.shop import ConflictError, Shop
from app.ton_deposits import CUSTOMER_CREDIT, TestWallet, _account
from app.ton_reports import locked_summary
from app.ton_runtime import DEPOSIT_WALLET, SALE_WALLET
from app.ton_settings import load_settings
from app.ton_wallets import lock_wallets, receivers, validate_legacy
from app.ton_witness import Witness

router = APIRouter(prefix="/wallets")
type Role = Literal["receive", "sale"]
type Reason = Literal[
    "ثبت اولین کیف", "جایگزینی کیف", "تغییر مسیر دریافت", "بازگشت به کیف قبلی"
]


class Prepare(Body):
    role: Role
    revision: str = Field(pattern=r"^(0|[1-9][0-9]{0,17})$")
    address: str = Field(pattern=r"^0Q[A-Za-z0-9_-]{46}$", repr=False)
    reason: Reason

    @field_validator("address")
    @classmethod
    def public_address(cls, value: str) -> str:
        _account(value)
        return value


class Confirm(Confirmed):
    id: UUID
    revision: str = Field(pattern=r"^(0|[1-9][0-9]{0,17})$")


class VerifiedConfirm(Confirm, ton_proof.Secured):
    pass


@dataclass(frozen=True)
class Registry:
    shop: Shop
    actor: int
    origin: str
    initial: str

    async def authorize(self, db: AsyncConnection, *, write: bool = False) -> None:
        await owner_only(self.shop, db, self.actor)
        if not self.shop.trial_owner_id or (write and not self.initial):
            raise PermissionError
        await lock_wallets(db, write=write)

    @property
    def original(self) -> TestWallet:
        return TestWallet(id=DEPOSIT_WALLET, address=self.initial)

    async def check(self, db: AsyncConnection, body: Prepare) -> str | None:
        await validate_legacy(db, self.actor, self.original)
        if await revision(db) != body.revision:
            raise ConflictError
        active = await receivers(db, self.original)
        sale = await db.scalar(
            text("""
            SELECT w.address FROM shop.ton_wallet_changes c JOIN shop.ton_wallets w ON w.id=c.wallet
            WHERE w.role='sale' ORDER BY c.revision DESC LIMIT 1
        """)
        )
        previous = active[0].address if body.role == "receive" else sale
        if previous == body.address or await db.scalar(
            text("""
            SELECT EXISTS(SELECT FROM shop.ton_wallets WHERE account=:account
               AND (role<>:role OR address<>:address))
        """),
            {
                "account": _account(body.address),
                "role": body.role,
                "address": body.address,
            },
        ):
            raise ValueError("Incompatible wallet")
        if body.role == "sale":
            if any(_account(body.address) == _account(w.address) for w in active):
                raise ValueError("Role collision")
            if (await sale_status(db))["blocked"]:
                raise ConflictError
        return previous

    async def prepare(self, body: Prepare) -> dict[str, object]:
        async with self.shop.engine.begin() as db:
            await self.authorize(db, write=True)
            previous = await self.check(db, body)
            now: datetime = (
                await db.execute(text("SELECT clock_timestamp()"))
            ).scalar_one()
            expires = now + timedelta(minutes=10)
            key = uuid4()
            # Different domain and message length from any wallet transfer digest.
            message = json.dumps(
                {
                    "purpose": "starino-wallet-control/v1",
                    "network": -3,
                    "version": "V5R1",
                    "origin": self.origin,
                    "id": key.hex,
                    "role": body.role,
                    "address": body.address,
                    "revision": body.revision,
                    "expires": int(expires.timestamp()),
                },
                sort_keys=True,
                separators=(",", ":"),
            )
            await db.execute(
                text(
                    "DELETE FROM shop.ton_proposals WHERE expires_at<=clock_timestamp()"
                )
            )
            await db.execute(
                text("""
                INSERT INTO shop.ton_proposals(id,actor,role,address,previous,reason,revision,challenge,expires_at)
                VALUES(:id,:actor,:role,:address,:previous,:reason,:revision,:challenge,:expires)
            """),
                {
                    **body.model_dump(),
                    "id": key,
                    "actor": self.actor,
                    "previous": previous,
                    "revision": int(body.revision),
                    "challenge": message,
                    "expires": expires,
                },
            )
            return await proposal_data(db, self.actor, key)

    async def confirm(self, body: Confirm) -> None:
        async with self.shop.engine.begin() as db:
            await self.authorize(db, write=True)
            proposal = await pending(db, self.actor, body.id)
            if (
                not proposal["evidence"]
                or proposal["reason"] != body.reason
                or not body.confirmed
            ):
                raise ConflictError
            request = Prepare(
                role=proposal["role"],
                reason=proposal["reason"],
                address=proposal["address"],
                revision=body.revision,
            )
            previous = await self.check(db, request)
            witness = Witness.model_validate_json(json.dumps(proposal["evidence"]))
            witness.verify(proposal, self.origin)
            if (
                previous != proposal["previous"]
                or int(body.revision) != proposal["revision"]
            ):
                raise ConflictError
            await register(db, self.original, "receive")
            wallet = await register(
                db, TestWallet(id=uuid4(), address=request.address), request.role
            )
            result = await db.scalar(
                text("""
                INSERT INTO shop.ton_wallet_changes(revision,proposal,wallet,actor,reason,previous,challenge,evidence)
                SELECT revision+1,id,:wallet,actor,reason,previous,challenge,evidence FROM shop.ton_proposals
                WHERE id=:id AND expires_at>clock_timestamp()
                    AND to_timestamp((evidence->>'observed')::double precision) >= clock_timestamp()-interval '2 minutes'
                RETURNING revision
            """),
                {"id": body.id, "wallet": wallet},
            )
            if not result:
                raise ConflictError
            await db.execute(
                text("DELETE FROM shop.ton_proposals WHERE id=:id"), {"id": body.id}
            )

    async def status(self) -> dict[str, object]:
        async with self.shop.engine.begin() as db:
            await owner_only(self.shop, db, self.actor)
            data: dict[str, object] = {
                "network": "production",
                "revision": "0",
                "receive": None,
                "sale": None,
                "previous": [],
                "blocked": True,
                "reserved": "0",
                "unknown": "0",
                "signer_ready": False,
                "history": [],
            }
            if not self.shop.trial_owner_id:
                return data
            await lock_wallets(db)
            data.update(network="testnet", revision=await revision(db))
            if not self.initial:
                return data
            data.update(await sale_status(db))
            receive = await receivers(db, self.original)
            history = await db.execute(
                text("""
                SELECT c.revision::text AS revision,c.at,w.role,w.address,c.reason,c.previous
                FROM shop.ton_wallet_changes c JOIN shop.ton_wallets w ON w.id=c.wallet
                ORDER BY c.revision DESC LIMIT 100
            """)
            )
            data["history"] = [dict(row) for row in history.mappings()]
            prior = []
            versions = await db.execute(
                text("""
                SELECT w.id,w.role,w.address,max(c.at) AS checked_at,coalesce(max(c.revision),0) AS version
                FROM shop.ton_wallets w LEFT JOIN shop.ton_wallet_changes c ON c.wallet=w.id
                GROUP BY w.id ORDER BY version DESC
            """)
            )
            for row in versions:
                item = await details(
                    db,
                    self.actor,
                    row.id,
                    row.role,
                    row.address,
                    str(row.version),
                    row.checked_at,
                )
                if data[row.role] is None:
                    data[row.role] = item
                else:
                    prior.append(item)
            if data["receive"] is None:
                data["receive"] = await details(
                    db,
                    self.actor,
                    receive[0].id,
                    "receive",
                    receive[0].address,
                    "0",
                    None,
                )
            data["signer_ready"] = data["sale"] is not None
            data["previous"] = prior
            return data


async def register(db: AsyncConnection, wallet: TestWallet, role: Role) -> UUID:
    params = {
        "id": wallet.id,
        "address": wallet.address,
        "role": role,
        "account": _account(wallet.address),
    }
    await db.execute(
        text("""
        INSERT INTO shop.ton_wallets(id,role,address,account)
        VALUES(:id,:role,:address,:account) ON CONFLICT DO NOTHING
    """),
        params,
    )
    key = await db.scalar(
        text(
            "SELECT id FROM shop.ton_wallets WHERE account=:account AND role=:role AND address=:address"
        ),
        params,
    )
    if not isinstance(key, UUID) or wallet.id == DEPOSIT_WALLET and key != wallet.id:
        raise ConflictError
    return key


async def revision(db: AsyncConnection) -> str:
    return str(
        await db.scalar(
            text("SELECT coalesce(max(revision),0) FROM shop.ton_wallet_changes")
        )
    )


async def sale_status(db: AsyncConnection) -> dict[str, object]:
    settings = (await load_settings(db)).value
    report = await locked_summary(db, SALE_WALLET, settings)
    quoted = await db.scalar(
        text("""
        SELECT EXISTS(SELECT FROM shop.orders o JOIN shop.ton_sales s ON o.id=s.order_id
        WHERE s.wallet=:wallet AND o.state='quoted')
    """),
        {"wallet": SALE_WALLET},
    )
    return {
        "blocked": bool(
            settings.sale_enabled
            or report.stock.held
            or report.pending
            or quoted
            or not report.matches
        ),
        "unknown": str(report.pending),
        "reserved": str(report.stock.held),
    }


_STATUS = f"""
    CASE WHEN EXISTS ({CUSTOMER_CREDIT}) THEN 'settled'
         WHEN EXISTS(SELECT FROM shop.ton_incoming t WHERE t.invoice_id=i.id) THEN 'review'
         WHEN i.expires_at<=statement_timestamp() THEN 'expired' ELSE 'open' END
"""


async def details(
    db: AsyncConnection,
    actor: int,
    key: UUID,
    role: str,
    address: str,
    version: str,
    checked_at: datetime | None,
) -> dict[str, object]:
    result = (
        await db.execute(
            text(f"""
        SELECT (SELECT count(*) FROM shop.ton_invoices i WHERE i.wallet=:id AND i.sandbox
                     AND i.user_id=:actor AND ({_STATUS})='open') AS open,
               (SELECT count(*) FROM shop.ton_incoming WHERE wallet=:id AND outcome='late') AS late,
               (SELECT position FROM shop.ton_cursors WHERE wallet=:id) AS position,
               (SELECT checked_at FROM shop.ton_observations WHERE wallet=:id) AS checked,
               (SELECT failed OR checked_at<clock_timestamp()-interval '5 minutes'
                  FROM shop.ton_observations WHERE wallet=:id) AS failed
    """),
            {"id": key, "actor": actor},
        )
    ).one()
    return {
        "id": str(key),
        "address": address,
        "role": role,
        "version": version,
        "open": str(result.open),
        "late": str(result.late),
        "cursor": str(result.position or 0),
        "checked_at": result.checked or checked_at,
        "error": role == "receive" and result.failed is not False,
    }


async def pending(db: AsyncConnection, actor: int, key: UUID) -> RowMapping:
    row = (
        (
            await db.execute(
                text("""
        SELECT * FROM shop.ton_proposals WHERE id=:id AND actor=:actor AND expires_at>clock_timestamp()
    """),
                {"id": key, "actor": actor},
            )
        )
        .mappings()
        .one_or_none()
    )
    if not row:
        raise ConflictError
    return row


async def proposal_data(
    db: AsyncConnection, actor: int, key: UUID
) -> dict[str, object]:
    row = await pending(db, actor, key)
    if str(row["revision"]) != await revision(db) or (
        row["evidence"]
        and not await db.scalar(
            text("SELECT to_timestamp(:stamp)>=clock_timestamp()-interval '2 minutes'"),
            {"stamp": float(row["evidence"]["observed"])},
        )
    ):
        raise ConflictError
    return {
        k: str(row[k])
        for k in ("id", "address", "role", "revision", "challenge", "reason")
    } | {
        "previous": row["previous"],
        "expires_at": row["expires_at"],
        "verified": bool(row["evidence"]),
    }


def registry(request: Request, actor: int) -> Registry:
    return Registry(
        _shop(request),
        actor,
        request.app.state.panel_origin,
        request.app.state.ton_trial_receiver,
    )


@router.get("")
async def wallets(request: Request, user: Current) -> dict[str, object]:
    return await registry(request, user.actor_id).status()


@router.post("/prepare")
async def prepare(request: Request, user: Current, body: Prepare) -> dict[str, object]:
    return await registry(request, user.actor_id).prepare(body)


@router.get("/proposal/{key}")
async def proposal(request: Request, user: Current, key: UUID) -> dict[str, object]:
    store = registry(request, user.actor_id)
    async with store.shop.engine.begin() as db:
        await store.authorize(db)
        return await proposal_data(db, store.actor, key)


@router.post("/confirm/challenge")
async def confirm_challenge(
    request: Request, user: Current, body: Confirm
) -> dict[str, object]:
    store = registry(request, user.actor_id)
    async with store.shop.engine.begin() as db:
        await store.authorize(db)
        proposal = await proposal_data(db, store.actor, body.id)
        if (
            not proposal["verified"]
            or proposal["revision"] != body.revision
            or proposal["reason"] != body.reason
        ):
            raise ConflictError
    return await ton_proof.begin(request, user, body)


@router.post("/confirm")
async def confirm(
    request: Request, user: Current, body: VerifiedConfirm
) -> dict[str, object]:
    await ton_proof.verify(request, user, body)
    store = registry(request, user.actor_id)
    await store.confirm(Confirm.model_validate(body.model_dump(exclude={"proof"})))
    return await store.status()


@router.get("/{wallet_id}/invoices")
async def invoices(
    request: Request,
    user: Current,
    wallet_id: UUID,
    page: int = Query(default=1, ge=1, le=1000000),
) -> dict[str, object]:
    store = registry(request, user.actor_id)
    async with store.shop.engine.begin() as db:
        await store.authorize(db)
        if not any(w.id == wallet_id for w in await receivers(db, store.original)):
            raise PermissionError
        rows = (
            (
                await db.execute(
                    text(f"""
            SELECT i.id,i.nano::text AS nano,i.expires_at,{_STATUS} AS state
              FROM shop.ton_invoices i WHERE i.user_id=:actor AND i.sandbox AND i.wallet=:wallet
              ORDER BY i.created_at DESC,i.id LIMIT 11 OFFSET :offset
        """),
                    {
                        "actor": store.actor,
                        "wallet": wallet_id,
                        "offset": (page - 1) * 10,
                    },
                )
            )
            .mappings()
            .all()
        )
    return {"items": [dict(r) for r in rows[:10]], "more": len(rows) > 10}
