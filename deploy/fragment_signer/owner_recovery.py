"""بازیابی پرداخت تنها با خواندن شبکه. گزارش به فرگمنت از ارسال مالی جداست."""

from collections.abc import Awaitable, Callable
from hashlib import sha256
from uuid import uuid4

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from app import orders
from app.fragment_policy import audit
from app.orders import Stage
from app.ton_queue import enqueue
from app.ton_sales import inventory
from app.wallet import _now

from . import Stop
from .chain import observe
from .owner_sign import checked_packet, context
from .owner_store import OwnerStore, Purchase
from .purchase import WALLET, check, digest

Evidence = dict[str, dict[str, object]]
Report = Callable[[str, Purchase, bytes | None], Awaitable[str]]


async def evidence(db: AsyncConnection, item: Purchase) -> Evidence:
    rows = (
        await db.execute(
            text("""SELECT reason,detail,actor FROM shop.fragment_audit WHERE order_id=:key
       AND reason LIKE 'owner%' ORDER BY id"""),
            {"key": item.order.id},
        )
    ).all()
    result: Evidence = {}
    for row in rows:
        check(
            row.actor == item.plan.scope.actor
            and row.detail.get("decision") == item.decision,
            "proof_conflict",
        )
        result[row.reason] = row.detail
    return result


async def committed(db: AsyncConnection, item: Purchase, proofs: Evidence) -> bytes:
    check(item.order.state in (Stage.UNKNOWN, Stage.DELIVERED), "state")
    action = proofs.get("owner_submit")
    if (
        not action
        or action != proofs.get("owner_signed")
        or not proofs.get("owner_confirmed")
    ):
        raise Stop("reconcile_only")
    event = (
        await db.execute(
            text("""SELECT reference,detail FROM shop.order_events
            WHERE order_id=:key AND state='unknown'"""),
            {"key": item.order.id},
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


async def record(
    store: OwnerStore, item: Purchase, reason: str, **fields: object
) -> None:
    async with store.shop.engine.begin() as db:
        await store.lock(db)
        check(item == await store.read(db, item.payment), "changed")
        await audit(
            db,
            store.actor,
            item.order.id,
            reason,
            {"decision": item.decision, **fields},
        )


async def reconcile(
    store: OwnerStore, item: Purchase, *, rpc_timeout: float, interval: float
) -> bool:
    async with store.shop.engine.begin() as db:
        await store.lock(db)
        check(item == await store.read(db, item.payment), "changed")
        proofs = await evidence(db, item)
        signed = await committed(db, item, proofs)
        if "owner_chain" in proofs:
            return True
    tx = await observe(item.plan, signed, rpc_timeout=rpc_timeout, interval=interval)
    check(
        tx.signed_body == signed
        and tx.transaction != tx.delivery_tx
        and 0 < tx.fee <= item.plan.scope.fee_cap,
        "chain_conflict",
    )
    async with store.shop.engine.begin() as db:
        await store.lock(db)
        locked = await store.read(db, item.payment)
        latest = await evidence(db, locked)
        check(
            locked == item and await committed(db, locked, latest) == signed, "changed"
        )
        check(tx.at <= int((await _now(db)).timestamp()), "chain_time")
        detail: dict[str, object] = {
            "decision": item.decision,
            "signed": signed.hex(),
            "attempt": proofs["owner_submit"]["attempt"],
            "proof": tx.transaction.hex(),
            "destination_tx": tx.delivery_tx.hex(),
            "fee": tx.fee,
            "at": tx.at,
            "amount": item.plan.invoice.payment_nanoton,
            "total": item.plan.invoice.payment_nanoton + tx.fee,
        }
        if "owner_chain" in latest:
            check(latest["owner_chain"] == detail, "proof_conflict")
        else:
            await audit(db, store.actor, item.order.id, "owner_chain", detail)
    return True


async def notify_unknown(store: OwnerStore, item: Purchase) -> None:
    async with store.shop.engine.begin() as db:
        await store.lock(db)
        if item != await store.read(db, item.payment):
            return
        if "owner_unknown" not in await evidence(db, item):
            await audit(
                db,
                store.actor,
                item.order.id,
                "owner_unknown",
                {"decision": item.decision},
            )
            await enqueue(
                db,
                store.actor,
                "fragment_connection",
                "unknown",
                f"fragment_connection:{item.payment.hex}",
            )


async def follow_fragment(
    store: OwnerStore, item: Purchase, send: Report, *, retry: bool = False
) -> str:
    """در قطع پاسخ ابتدا پیگیری وضعیت. تکرار محدود گزارش فقط با درخواست صریح."""
    async with store.shop.engine.begin() as db:
        await store.lock(db)
        check(item == await store.read(db, item.payment), "changed")
        proofs = await evidence(db, item)
        signed = await committed(db, item, proofs)
        chain = proofs.get("owner_chain")
        if not chain or chain["signed"] != signed.hex():
            raise Stop("awaiting_chain")
        if "owner_done" in proofs:
            return "page_done"
        previous = proofs.get("owner_report_attempt")
    if previous:
        status = await send("lookup", item, None)
        if status == "page_done":
            await record(store, item, "owner_done")
            return status
        if status != "pending" or not retry or "owner_reported" in proofs:
            return status
    async with store.shop.engine.begin() as db:
        await store.lock(db)
        latest = await evidence(db, item)
        check(
            latest.get("owner_report_attempt") == previous
            and "owner_reported" not in latest
            and "owner_done" not in latest
            and item == await store.read(db, item.payment),
            "report_pending",
        )
        meta = latest["owner_submit"]
        packet = store.data.decrypt_bytes(
            bytes.fromhex(str(meta["packet"])),
            purpose=context(item, signed),
            user_id=store.actor,
        )
        check(
            sha256(packet).hexdigest() == meta["hash"]
            and checked_packet(item, packet) == signed,
            "packet",
        )
        await audit(
            db,
            store.actor,
            item.order.id,
            "owner_report_attempt",
            {"decision": item.decision, "nonce": uuid4().hex},
        )
    result = await send("report", item, packet)
    check(result in ("accepted", "reported"), "report_unconfirmed")
    await record(store, item, "owner_reported", status=result)
    status = await send("lookup", item, None)
    if status == "page_done":
        await record(store, item, "owner_done")
    return status


async def confirm_receipt(
    store: OwnerStore, item: Purchase, confirmation: str
) -> Stage:
    """اعلام دریافت از ترمینال خصوصی پس از بررسی تاریخچه همان حساب توسط مالک."""
    async with store.shop.engine.begin() as db:
        await store.lock(db)
        current = await store.read(db, item.payment)
        check(current == item and current.order.state == Stage.UNKNOWN, "changed")
        proofs = await evidence(db, item)
        signed = await committed(db, item, proofs)
        chain = proofs.get("owner_chain")
        if not chain or chain["signed"] != signed.hex():
            raise Stop("awaiting_chain")
        check(
            confirmation == receipt_binding(item, chain)
            and chain["attempt"] == proofs["owner_submit"]["attempt"]
            and ("owner_report_attempt" in proofs or "owner_done" in proofs),
            "receipt",
        )
        amount = item.plan.invoice.payment_nanoton
        fee = int(str(chain["fee"]))
        check(
            0 < fee <= item.plan.scope.fee_cap
            and chain["amount"] == amount
            and chain["total"] == amount + fee,
            "chain_conflict",
        )
        stock = await inventory(db, WALLET)
        check(
            stock.held == amount + item.plan.scope.fee_cap
            and stock.nano >= amount + fee,
            "reserve",
        )
        await audit(
            db,
            store.actor,
            item.order.id,
            "owner_receipt",
            {
                "decision": item.decision,
                "attempt": chain["attempt"],
                "proof": confirmation,
                "source": "manual_stars_history",
                "stars": 50,
            },
        )
        await db.execute(
            text("""INSERT INTO shop.order_results(order_id,receipt,cost,fee,profit,fee_units)
              VALUES(:key,:proof,0,0,0,:fee)"""),
            {"key": item.order.id, "proof": bytes.fromhex(confirmation), "fee": fee},
        )
        return await orders._transition(
            db,
            item.order,
            Stage.DELIVERED,
            "owner_expense",
            detail={
                "amount_nanoton": amount,
                "network_nanoton": fee,
                "total_nanoton": amount + fee,
            },
        )


def receipt_binding(item: Purchase, chain: dict[str, object]) -> str:
    return digest(
        [
            "owner_received",
            item.decision,
            str(item.payment),
            item.plan.identity.telegram_id,
            item.plan.invoice.product.amount,
            chain["proof"],
            chain["destination_tx"],
            chain["at"],
        ]
    ).hex()
