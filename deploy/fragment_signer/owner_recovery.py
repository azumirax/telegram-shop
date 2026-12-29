"""بازیابی فقط خواندنی روی شبکه و تسویه زیر قفل با دو شاهد متفاوت."""

import re
from dataclasses import dataclass
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from app import orders
from app.auth import Session
from app.fragment_dispatch import review_once
from app.fragment_policy import audit, current, fault
from app.orders import Stage
from app.owner_proof import OwnerProof, Proof
from app.ton_allocation import allocate
from app.ton_sales import inventory
from app.wallet import _now

from . import Stop
from .chain import observe
from .owner_store import OwnerStore, Purchase
from .purchase import WALLET, check, digest


async def _evidence(
    db: AsyncConnection, item: Purchase
) -> dict[str, dict[str, object]]:
    rows = (
        await db.execute(
            text("""
        SELECT reason,detail,actor FROM shop.fragment_audit WHERE order_id=:key
        AND reason IN ('owner_passkey','owner_signed','owner_submit','owner_chain','owner_receipt')
        ORDER BY id
    """),
            {"key": item.sale.order.id},
        )
    ).all()
    result = {row.reason: row.detail for row in rows}
    check(
        len(result) == len(rows)
        and all(
            r.actor == item.plan.scope.actor
            and r.detail.get("decision") == item.decision
            for r in rows
        ),
        "proof_conflict",
    )
    return result


async def _submitted(
    db: AsyncConnection, item: Purchase, proofs: dict[str, dict[str, object]]
) -> bytes:
    check(item.sale.order.state == Stage.UNKNOWN, "state")
    action = proofs.get("owner_submit")
    if (
        not action
        or action != proofs.get("owner_signed")
        or not proofs.get("owner_passkey")
    ):
        raise Stop("reconcile_only")
    event = (
        await db.execute(
            text("""
        SELECT reference,detail FROM shop.order_events WHERE order_id=:key AND state='unknown'
    """),
            {"key": item.sale.order.id},
        )
    ).one()
    check(
        event.reference == item.plan.estimate.digest
        and event.detail["fragment_wallet"] == str(WALLET)
        and event.detail["seqno"] == item.plan.seqno
        and event.detail["decision"] == item.decision
        and action["attempt"] == event.detail["attempt"]
        and event.detail["sender"] == item.plan.scope.sender_hash.hex(),
        "proof_conflict",
    )
    signed = bytes.fromhex(str(action["signed"]))
    check(len(signed) == 32 and any(signed), "proof_conflict")
    return signed


async def recover(
    store: OwnerStore, payment: UUID, *, rpc_timeout: float, interval: float
) -> Stage:
    """قطع، انقضا یا نبود مدرک هرگز مجوز ارسال یا آزادسازی سفارش نامعلوم نیست."""
    async with store.shop.engine.begin() as db:
        account = await store.account(db)
        item = await store.read(db, account)
        order = item.sale.order
        check(order.payment_id == payment, "order")
        if order.state == Stage.QUOTED and await _now(db) >= order.expires_at:
            return await orders.expire(account, order)
        if order.state == Stage.RESERVED and await _now(db) >= order.expires_at:
            # قبل از ثبت قصد. ساخت امضا در این مرحله ممکن نیست.
            await current(db, lock=True)
            check(
                not await db.scalar(
                    text("""
                SELECT EXISTS(SELECT FROM shop.order_events WHERE order_id=:key AND state='unknown')
            """),
                    {"key": order.id},
                ),
                "reconcile_only",
            )
            return await orders.finish(
                account,
                order,
                delivered=False,
                reason="expired",
                receipt=None,
                cost=0,
                fee=0,
                fee_units=0,
            )
        if order.state != Stage.UNKNOWN:
            return order.state
        await current(db, lock=True)
        records = await _evidence(db, item)
        if not records.get("owner_submit"):
            await review_once(db, store.actor, order.id)
            return Stage.UNKNOWN
        signed = await _submitted(db, item, records)
        if "owner_chain" in records:
            return Stage.UNKNOWN
    try:
        tx = await observe(
            item.plan, signed, rpc_timeout=rpc_timeout, interval=interval
        )
        check(
            tx.signed_body == signed
            and tx.transaction != tx.delivery_tx
            and 0 < tx.fee <= item.sale.offer.reserve,
            "chain_conflict",
        )
    except Stop as error:
        async with store.shop.engine.begin() as db:
            locked = await store.read(db, await store.account(db))
            if locked.sale.order.state != Stage.UNKNOWN:
                return locked.sale.order.state
            await current(db, lock=True)
            if str(error) not in (
                "chain_unavailable",
                "chain_finality",
                "chain_ambiguous",
                "chain_response",
            ):
                await fault(db, store.actor, order.id, security=True)
            await review_once(db, store.actor, order.id)
        return Stage.UNKNOWN
    async with store.shop.engine.begin() as db:
        locked = await store.read(db, await store.account(db))
        if locked.sale.order.state != Stage.UNKNOWN:
            return locked.sale.order.state
        await current(db, lock=True)
        current_proofs = await _evidence(db, locked)
        check(
            locked == item and await _submitted(db, locked, current_proofs) == signed,
            "changed",
        )
        detail = {
            **records["owner_submit"],
            "proof": tx.transaction.hex(),
            "destination_tx": tx.delivery_tx.hex(),
            "fee": tx.fee,
            "at": tx.at,
        }
        if "owner_chain" in current_proofs:
            check(current_proofs["owner_chain"] == detail, "proof_conflict")
        else:
            await audit(db, store.actor, order.id, "owner_chain", detail)
        await review_once(db, store.actor, order.id)
        return Stage.UNKNOWN


@dataclass(frozen=True, slots=True, repr=False)
class Receipt:
    payment: UUID
    recipient: int
    stars: int
    transaction: str
    credited_at: int
    confirmed: bool

    async def intent(self, db: AsyncConnection, item: Purchase) -> dict[str, object]:
        records = await _evidence(db, item)
        signed = await _submitted(db, item, records)
        chain = records.get("owner_chain")
        if not chain:
            raise Stop("awaiting_chain")
        check(
            chain["signed"] == signed.hex()
            and chain["attempt"] == records["owner_submit"]["attempt"]
            and chain["decision"] == item.decision
            and type(chain["fee"]) is int
            and 0 < int(str(chain["fee"])) <= item.sale.offer.reserve
            and type(chain["at"]) is int
            and int(str(chain["at"])) <= int((await _now(db)).timestamp()),
            "chain_conflict",
        )
        check(
            self.confirmed is True
            and self.payment == item.sale.order.payment_id
            and type(self.stars) is int
            and self.stars == item.sale.product.amount == 50
            and type(self.recipient) is int
            and self.recipient == item.plan.identity.telegram_id
            and type(self.credited_at) is int
            and int(str(chain["at"]))
            <= self.credited_at
            <= int((await _now(db)).timestamp())
            and isinstance(self.transaction, str)
            and bool(re.fullmatch(r"[A-Za-z0-9_+=:/.-]{8,256}", self.transaction))
            and self.transaction
            not in (
                item.plan.invoice.req_id,
                chain["proof"],
                chain["destination_tx"],
                signed.hex(),
            ),
            "receipt",
        )
        return {
            **item.intent(),
            "action": "confirm_telegram_stars_receipt",
            "chain": chain["proof"],
            "transaction": digest(["telegram_stars", self.transaction]).hex(),
            "credit": digest([self.recipient, self.stars, self.credited_at]).hex(),
        }


async def receipt_challenge(
    store: OwnerStore, user: Session, auth: OwnerProof, receipt: Receipt
) -> dict[str, object]:
    check(user.actor_id == store.actor, "owner")
    async with store.shop.engine.begin() as db:
        item = await store.read(db, await store.account(db))
        intent = await receipt.intent(db, item)
    result = await auth.begin(user, intent)
    check(bool(result.get("publicKey")), "passkey_required")
    return {**result, "fallback": False}


async def confirm_receipt(
    store: OwnerStore, user: Session, auth: OwnerProof, receipt: Receipt, proof: Proof
) -> Stage:
    check(
        user.actor_id == store.actor
        and proof.assertion is not None
        and proof.password is None
        and proof.code is None,
        "passkey_required",
    )
    async with store.shop.engine.begin() as db:
        prior = await store.read(db, await store.account(db))
        intent = await receipt.intent(db, prior)
    await auth.verify(user, intent, proof)
    async with store.shop.engine.begin() as db:
        account = await store.account(db)
        item = await store.read(db, account)
        await current(db, lock=True)
        check(item == prior and await receipt.intent(db, item) == intent, "changed")
        order = item.sale.order
        chain = (await _evidence(db, item))["owner_chain"]
        paid = int(str(chain["fee"]))
        tx = str(intent["transaction"])
        check(
            tx not in (chain["proof"], chain["destination_tx"], chain["signed"]),
            "proof_conflict",
        )
        await audit(
            db,
            store.actor,
            order.id,
            "owner_receipt",
            {
                "attempt": chain["attempt"],
                "decision": item.decision,
                "proof": tx,
                "credit": intent["credit"],
            },
        )
        stock = await inventory(db, WALLET)
        check(stock.held >= item.sale.nano + item.sale.offer.reserve, "reserve")
        cost, fee = stock.expense(item.sale.nano, paid)
        parts = await allocate(db, WALLET, cost, fee)
        check(bool(parts), "supply_terms")
        await audit(db, store.actor, order.id, "delivered")
        return await orders.finish(
            account,
            order,
            delivered=True,
            reason="delivered",
            receipt=bytes.fromhex(tx),
            cost=cost,
            fee=fee,
            fee_units=paid,
            breakdown=parts,
        )
