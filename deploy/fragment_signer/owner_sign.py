"""فقط کارگزار خصوصی، بدون دسترسی به کلید. ارسال مالی یک‌بار پس از ثبت قطعی قصد."""

import asyncio
import base64
import time
from collections.abc import Awaitable, Callable
from hashlib import sha256
from uuid import UUID, uuid4

from nacl.signing import VerifyKey
from sqlalchemy import text
from ton_core import Cell, ExternalMessage, NetworkGlobalID, SignatureDomain, begin_cell

from app import orders
from app.fragment_intents import reference
from app.fragment_policy import audit
from app.fragment_source.inspection import payment_scope
from app.orders import Stage

from . import Stop
from .owner_store import OwnerStore, Purchase
from .purchase import WALLET, check, strict_body


def device_request(item: Purchase) -> dict[str, object]:
    plan = item.plan
    msg = plan.invoice.messages[0]
    body = strict_body(plan.invoice, plan.expected, plan.seqno)
    result: dict[str, object] = {
        "order_id": str(item.order.id),
        "payment_id": str(item.payment),
        "username": plan.invoice.product.target,
        "telegram_id": plan.identity.telegram_id,
        "req_id": plan.invoice.req_id,
        "network": plan.network,
        "network_source": plan.network_source,
        "sender": plan.identity.payer.address,
        "public_key": plan.identity.payer.public_key,
        "destination": msg.address,
        "payload": base64.b64encode(msg.payload or b"").decode("ascii"),
        "amount": msg.amount,
        "fee": plan.estimate.fee_nanoton,
        "fee_cap": plan.scope.fee_cap,
        "cap": plan.scope.cap,
        "balance": plan.balance,
        "seqno": plan.seqno,
        "synced": plan.synced,
        "checked": plan.estimate.checked_at,
        "expires": plan.estimate.valid_until,
        "valid_until": plan.invoice.valid_until,
        "body_hash": body.hash.hex(),
        "payment_digest": plan.estimate.digest.hex(),
        "scope_digest": payment_scope(plan.invoice, plan.expected).hex(),
    }
    if plan.network_source == "transaction_mainnet":
        result["transaction_network"] = plan.network
    return result


def checked_packet(item: Purchase, packet: bytes) -> bytes:
    """بازسازی تمام بدنه و بسته و تطبیق امضا با کلید عمومی کیف پیش از قبول."""
    try:
        return _verify(item, packet)
    except Exception:  # noqa: BLE001 - خطای مبدل سلول یا امضا نباید دادهٔ بسته را چاپ کند
        raise Stop("packet") from None


def _verify(item: Purchase, packet: bytes) -> bytes:
    check(96 <= len(packet) <= 4096, "packet")
    plan = item.plan
    body = strict_body(plan.invoice, plan.expected, plan.seqno)
    root = Cell.one_from_boc(packet)
    header = root.begin_parse()
    check(header.load_uint(4) == 8, "packet")
    check(header.load_address() is not None and header.load_uint(6) == 0, "packet")
    signed = header.to_cell()
    check(len(signed.bits) == 642 and len(signed.refs) == 1, "packet")
    reader = signed.begin_parse()
    reader.load_uint(130)
    signature = reader.load_bytes(64)
    data = SignatureDomain(NetworkGlobalID.MAINNET).data_to_sign(body.hash)
    VerifyKey(bytes.fromhex(plan.identity.payer.public_key)).verify(data, signature)
    canonical = begin_cell().store_cell(body).store_bytes(signature).end_cell()
    wire = ExternalMessage(dest=plan.identity.payer.address, body=canonical).serialize()
    check(wire.to_boc() == packet and signed.hash == canonical.hash, "packet")
    return bytes(signed.hash)


def context(item: Purchase, signed: bytes) -> str:
    return f"owner:packet:{item.payment}:{item.decision}:{signed.hex()}"


async def dispatch_once(
    store: OwnerStore,
    payment: UUID,
    *,
    rpc_timeout: float,
    sign: Callable[[Purchase], Awaitable[bytes]],
    submit: Callable[[bytes], Awaitable[None]],
) -> None:
    async with store.shop.engine.begin() as db:
        prior = await store.guarded(db, payment, Stage.RESERVED)
    await prior.plan.refresh(rpc_timeout)
    attempt = uuid4()
    async with store.shop.engine.begin() as db:
        item = await store.guarded(db, payment, Stage.RESERVED)
        check(prior == item, "changed")
        plan = item.plan
        # خدمت آفلاین حتی در صورت قطع هیچ مسیری به شبکه ندارد.
        packet = await sign(item)
        signed = checked_packet(item, packet)
        plan.validate(int(time.time()))
        key = item.order.id
        envelope = store.data.encrypt_bytes(
            packet, purpose=context(item, signed), user_id=store.actor
        )
        evidence: dict[str, object] = {
            "attempt": str(attempt),
            "signed": signed.hex(),
            "decision": item.decision,
            "hash": sha256(packet).hexdigest(),
            "packet": envelope.hex(),
        }
        await audit(db, store.actor, key, "owner_signed", evidence)
        await orders.mark_dispatch(
            db,
            item.order,
            plan.estimate.digest,
            {
                "fragment_wallet": str(WALLET),
                "seqno": plan.seqno,
                "attempt": str(attempt),
                "decision": item.decision,
                "reference": reference(plan.invoice.req_id).hex(),
                "sender": plan.scope.sender_hash.hex(),
            },
        )
        await audit(db, store.actor, key, "owner_submit", evidence)
    # از این خط به بعد حتی خطای قبل از پاسخ شبکه فقط پیگیری می‌شود.
    try:
        async with store.shop.engine.begin() as db:
            await store.lock(db, spending=True)
            after = await store.read(db, payment)
            check(
                after.order.state == Stage.UNKNOWN
                and after.decision == item.decision
                and after.plan == plan,
                "order",
            )
            saved = await db.scalar(
                text("""SELECT detail FROM shop.fragment_audit WHERE order_id=:key
               AND reason='owner_submit' AND actor=:actor"""),
                {"key": key, "actor": store.actor},
            )
            check(saved == evidence, "reconcile_only")
            plan.validate(int(time.time()))
            remaining = (
                min(item.order.expires_at.timestamp(), plan.estimate.valid_until)
                - time.time()
            )
            check(0 < rpc_timeout <= remaining, "expired")
            async with asyncio.timeout(rpc_timeout):
                await submit(packet)
            await audit(
                db,
                store.actor,
                key,
                "owner_sent",
                {"decision": item.decision, "hash": evidence["hash"]},
            )
    except Exception:  # noqa: BLE001 - خطای فرستنده هرگز نباید متن پاسخ یا بسته را نمایش دهد
        raise Stop("reconcile_only") from None
