"""کارگزار محدود مالک. ورودی فقط از لوله راه‌انداز خصوصی و بدون درگاه عمومی."""

import asyncio
import base64
import json
import logging
import os
import re
import sys
import time
from functools import partial
from hashlib import sha256
from uuid import uuid4

from pydantic import SecretStr
from sqlalchemy import URL, text
from sqlalchemy.ext.asyncio import create_async_engine

from app.fragment_source import decode_response
from app.fragment_source.connection import Unavailable
from app.orders import Stage
from app.private_data import PrivateData
from app.shop import Shop

from . import Stop
from .broadcast import submit
from .owner_recovery import (
    confirm_receipt,
    evidence,
    follow_fragment,
    notify_unknown,
    receipt_binding,
    reconcile,
)
from .owner_sign import device_request, dispatch_once
from .owner_store import OwnerStore, Purchase, packed, unpacked
from .purchase import check

_SPACING = 1.3
_TIMEOUT = 6


def output(event: str, **fields: object) -> None:
    print(json.dumps({"event": event, **fields}, separators=(",", ":")), flush=True)


def read() -> dict[str, object]:
    data = sys.stdin.buffer.readline(65537)
    check(data.endswith(b"\n") and len(data) <= 65536, "pipe")
    return decode_response(data)


async def bridge(action: str, **fields: object) -> dict[str, object]:
    reader, writer = await asyncio.open_unix_connection(
        "/tmp/fragment.sock", limit=65536
    )
    try:
        data = json.dumps({"action": action, **fields}, separators=(",", ":")).encode()
        check(len(data) < 65534, "length")
        writer.write(b"owner_session\n" + data + b"\n")
        await writer.drain()
        kind, message = json.loads(await asyncio.wait_for(reader.readline(), 115))
        if kind != "ok":
            reason = message.split()[-1]
            raise Stop(reason if re.fullmatch("[a-z_]{2,52}", reason) else "session")
        return decode_response(message.encode())
    finally:
        writer.close()
        await writer.wait_closed()


async def fragment(action: str, item: Purchase, packet: bytes | None) -> str:
    extra = (
        {}
        if packet is None
        else {
            "packet": base64.b64encode(packet).decode("ascii"),
            "hash": sha256(packet).hexdigest(),
        }
    )
    response = await bridge(
        action,
        order=str(item.order.id),
        payment=str(item.payment),
        plan=packed(item.plan),
        **extra,
    )
    return str(response["status"])


async def seal(item: Purchase) -> bytes:
    output("sign", request=device_request(item), storage=item.plan.storage_fee)
    async with asyncio.timeout(20):
        reply = await asyncio.to_thread(read)
    return base64.b64decode(str(reply["packet"]), validate=True)


async def active(store: OwnerStore, *, spending: bool = False) -> Purchase | None:
    async with store.shop.engine.begin() as db:
        await store.lock(db, spending=spending)
        return await store.active(db)


async def pay(store: OwnerStore) -> bool:
    async with store.shop.engine.begin() as db:
        limit = await store.lock(db, spending=True)
        check(await store.active(db) is None, "reconcile_only")
    order, payment = uuid4(), uuid4()
    output("notice", code="preparing_invoice")
    response = await bridge(
        "quote", order=str(order), payment=str(payment), fee_cap=limit
    )
    plan = unpacked(str(response["plan"]), store.actor, order, payment)
    item = await store.issue(plan)
    try:
        output(
            "approve",
            request=device_request(item),
            decision=item.decision,
            storage=plan.storage_fee,
        )
        try:
            async with asyncio.timeout(max(1, plan.invoice.valid_until - time.time())):
                reply = await asyncio.to_thread(read)
        except TimeoutError:
            raise Stop("expired") from None
        if reply.get("permit") != item.decision:
            raise Stop("cancelled")
        check(time.time() + 12 < plan.invoice.valid_until, "expired")
        # افزایش فقط در جزء زمان‌محور نگهداری و تا سقف نمایش‌داده‌شده مجاز است.
        await asyncio.sleep(_SPACING)
        renewed = await plan.reestimate(ttl=45, interval=_SPACING, rpc_timeout=_TIMEOUT)
        check(time.time() + 12 < renewed.estimate.valid_until, "estimate_short")
        reason = plan.change_reason(renewed)
        if reason:
            raise Stop(reason)
        await store.authorize(item, renewed, item.decision)
        await asyncio.sleep(_SPACING)
        await dispatch_once(
            store,
            payment,
            rpc_timeout=_TIMEOUT,
            sign=seal,
            submit=partial(submit, rpc_timeout=_TIMEOUT),
        )
        output("notice", code="broadcast_acknowledged")
        return True
    except Exception:
        state = await store.abandon(payment, cancel=True)
        if state == Stage.UNKNOWN:
            output("notice", code="checking_previous_transfer")
            return True
        raise


async def follow(
    store: OwnerStore, item: Purchase, action: str, *, just_paid: bool = False
) -> None:
    if item.order.state == Stage.DELIVERED:
        async with store.shop.engine.begin() as db:
            proofs = await evidence(db, item)
            if "owner_done" in proofs or action == "buy":
                output("end", code="delivered", **cost(proofs["owner_chain"]))
                return
    else:
        check(item.order.state == Stage.UNKNOWN, "not_sent")
        error = "chain_unavailable"
        for attempt in range(6 if just_paid else 1):
            try:
                if just_paid:
                    await asyncio.sleep(4 if attempt == 0 else 8)
                await reconcile(store, item, rpc_timeout=_TIMEOUT, interval=_SPACING)
                break
            except Stop as exc:
                error = str(exc)
                if error not in {
                    "chain_ambiguous",
                    "chain_response",
                    "chain_unavailable",
                    "chain_finality",
                }:
                    break
        else:
            await notify_unknown(store, item)
            output("end", code="pending_chain", reason=error)
            return
    async with store.shop.engine.begin() as db:
        proofs = await evidence(db, item)
    if "owner_chain" not in proofs:
        await notify_unknown(store, item)
        output("end", code="pending_chain", reason="chain_conflict")
        return
    chain = proofs["owner_chain"]
    try:
        status = await follow_fragment(store, item, fragment, retry=action == "report")
    except (Stop, Unavailable, TimeoutError, ConnectionError):
        status = "report_uncertain"
    async with store.shop.engine.begin() as db:
        proofs = await evidence(db, item)
    output(
        "network",
        **cost(chain),
        fragment=status,
        reported=proofs.get("owner_reported", {}).get("status") == "accepted",
    )
    if item.order.state == Stage.DELIVERED:
        output("end", code="delivered")
        return
    if action == "received" and (
        "owner_report_attempt" in proofs or "owner_done" in proofs
    ):
        binding = receipt_binding(item, chain)
        output(
            "receipt",
            binding=binding,
            username=item.plan.invoice.product.target,
            order=str(item.order.id),
            at=chain["at"],
        )
        reply = await asyncio.to_thread(read)
        if reply.get("receipt") == binding:
            await confirm_receipt(store, item, binding)
            output("end", code="delivered")
            return
    output(
        "end",
        code="awaiting_receipt" if status != "report_uncertain" else "report_uncertain",
    )


def cost(chain: dict[str, object]) -> dict[str, object]:
    return {k: chain[k] for k in ("amount", "fee", "total")}


async def run(config: dict[str, object]) -> None:
    action = str(config["action"])
    check(action in ("check", "buy", "status", "received", "report"), "action")
    actor = int(str(config["actor"]))
    engine = create_async_engine(
        URL.create(
            "postgresql+asyncpg",
            username="owner_purchase",
            password=str(config["password"]),
            host="postgres",
            database="shop",
        ),
        hide_parameters=True,
        connect_args={"timeout": 5, "command_timeout": 12},
        pool_size=2,
        max_overflow=0,
    )
    try:
        store = OwnerStore(
            Shop(engine, actor, None, "مالک", "همکار", trial_owner_id=actor),
            PrivateData(SecretStr(str(config["storage"]))),
            actor,
        )
        async with engine.connect() as control:
            check(
                bool(
                    await control.scalar(
                        text(
                            "SELECT pg_try_advisory_lock(hashtext('owner_fragment_run'))"
                        )
                    )
                ),
                "busy",
            )
            check(
                not await control.scalar(
                    text("""SELECT has_table_privilege(current_user,'shop.journal','INSERT')
                OR has_table_privilege(current_user,'shop.fragment_owner_scope','INSERT')""")
                ),
                "role",
            )
            item = await active(store)
            if action == "check":
                check((await bridge("check"))["ready"] is True, "session")
                output("end", code="private_route_ready")
                return
            if item and item.order.state in (Stage.QUOTED, Stage.RESERVED):
                await store.abandon(item.payment, cancel=True)
                item = None
            posted = False
            if item is None and action == "buy":
                posted = await pay(store)
                item = await active(store)
            if item is None:
                output("end", code="not_sent")
                return
            await follow(store, item, action, just_paid=posted)
    finally:
        await engine.dispose()


def main() -> int:
    logging.disable(logging.CRITICAL)
    try:
        check(not os.isatty(0) and os.getuid() != 0, "pipe")
        asyncio.run(run(read()))
        return 0
    except Exception as exc:  # noqa: BLE001 - هرگز متن استثنای احراز، پایگاه یا شبکه نمایش داده نشود
        reason = "internal"
        if isinstance(exc, Stop) and re.fullmatch("[a-z_]{2,52}", str(exc)):
            reason = str(exc)
        elif isinstance(exc, Unavailable):
            reason = exc.reason
        elif isinstance(exc, TimeoutError):
            reason = "timeout"
        output("end", code="stopped", reason=reason)
        return 1


if __name__ == "__main__":
    sys.exit(main())
