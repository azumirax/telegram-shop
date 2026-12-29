"""امضای محدود همان سفارش و یک‌بار تحویل به فرستنده. فاقد فرمان، سرویس و ارسال خودکار."""

import asyncio
import os
import resource
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from uuid import UUID

from nacl.signing import SigningKey, VerifyKey
from sqlalchemy import text
from ton_core import ExternalMessage, NetworkGlobalID, SignatureDomain, begin_cell

from app.fragment_dispatch import review_once
from app.fragment_policy import audit
from app.orders import Stage

from . import Stop, key_vault
from .owner_store import OwnerStore, Purchase
from .purchase import check, strict_body


def _seal(item: Purchase) -> tuple[bytes, bytes]:
    """فقط در هویت جدا با اعتبارنامه خصوصی، پس از ثبت قطعی قصد و کنترل دوباره."""
    check(
        os.geteuid() != 0 and resource.getrlimit(resource.RLIMIT_CORE)[0] == 0,
        "isolation",
    )
    plan = item.plan
    check(
        item.sale.order.state == Stage.UNKNOWN and not item.sale.order.sandbox, "order"
    )
    state = key_vault._systemd_state(key_vault._STATE)
    creds = Path(os.environ.get("CREDENTIALS_DIRECTORY", ""))
    with key_vault._open_dir(state) as fd:
        check(set(os.listdir(fd)) == {key_vault._FILE}, "vault_rejected")
        cipher, aad, address = key_vault._credentials(creds)
        check(plan.identity.payer.address == "0:" + address.hex(), "wallet")
        seed = cipher.decrypt(
            key_vault._read(fd, key_vault._FILE, key_vault._LENGTH), aad=aad
        )
        key_vault._match(seed, address)
        key = SigningKey(seed)
        del seed
        check(bytes(key.verify_key).hex() == plan.identity.payer.public_key, "wallet")
        body = strict_body(plan.invoice, plan.expected, plan.seqno)
        payload = SignatureDomain(NetworkGlobalID.MAINNET).data_to_sign(body.hash)
        plan.validate(int(time.time()))
        check(time.time() < item.sale.order.expires_at.timestamp(), "expired")
        signature = key.sign(payload).signature
        VerifyKey(bytes(key.verify_key)).verify(payload, signature)
        signed = begin_cell().store_cell(body).store_bytes(signature).end_cell()
        wire = ExternalMessage(
            dest=plan.identity.payer.address, body=signed
        ).serialize()
        return signed.hash, wire.to_boc()


async def dispatch_once(
    store: OwnerStore,
    payment: UUID,
    *,
    rpc_timeout: float,
    submit: Callable[[bytes], Awaitable[None]],
) -> None:
    """فقط کارگزار خصوصی. قطع پس از claim حتی بدون خروجی امضا اجازه تلاش دوباره نیست."""
    attempt = await store.claim(payment, rpc_timeout=rpc_timeout)
    try:
        async with store.shop.engine.begin() as db:
            item = await store.guarded(db, payment, attempt)
            key = item.sale.order.id
            signing = asyncio.create_task(asyncio.to_thread(_seal, item))
            try:
                signed, packet = await asyncio.shield(signing)
            except asyncio.CancelledError:
                # تا اتمام کار محلی قفل حفظ می‌شود و بسته تحویل داده نمی‌شود.
                await signing
                raise
            item.plan.validate(int(time.time()))
            evidence: dict[str, object] = {
                "attempt": str(attempt),
                "signed": signed.hex(),
                "decision": item.decision,
            }
            await audit(db, store.actor, key, "owner_signed", evidence)
        await item.plan.refresh(rpc_timeout)
        async with store.shop.engine.begin() as db:
            check(await store.guarded(db, payment, attempt) == item, "changed")
            saved = await db.scalar(
                text("""
                SELECT detail FROM shop.fragment_audit WHERE order_id=:key AND actor=:actor
                 AND reason='owner_signed'
            """),
                {"key": key, "actor": store.actor},
            )
            check(saved == evidence, "reconcile_only")
            await audit(db, store.actor, key, "owner_submit", evidence)
        async with store.shop.engine.begin() as db:
            check(await store.guarded(db, payment, attempt) == item, "changed")
            saved = await db.scalar(
                text("""
                SELECT detail FROM shop.fragment_audit WHERE order_id=:key AND actor=:actor
                 AND reason='owner_submit'
            """),
                {"key": key, "actor": store.actor},
            )
            check(saved == evidence, "reconcile_only")
            # یک تحویل محدود زیر قفل توقف. هیچ تلاشی به دلیل گم شدن پاسخ تکرار نمی‌شود.
            remaining = (
                min(
                    item.sale.order.expires_at.timestamp(),
                    item.plan.estimate.valid_until,
                )
                - time.time()
            )
            check(0 < rpc_timeout <= remaining, "expired")
            async with asyncio.timeout(rpc_timeout):
                await submit(packet)
    except Exception:  # noqa: BLE001 - هیچ بدنه امضا یا پاسخ شبکه نباید بیرون برود
        async with store.shop.engine.begin() as db:
            scope = await store.scope(db)
            await review_once(db, store.actor, scope.order_id)
        raise Stop("reconcile_only") from None
