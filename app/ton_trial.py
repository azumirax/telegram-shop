"""Owner-only staging commands. Accept the local signed-off trial reader over stdin only."""

import asyncio
import json
import sys
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from sqlalchemy import text

from app.config import Settings
from app.customers import CustomerAction, locked_profile
from app.rules import load_policy, owner_only
from app.shop import Shop
from app.ton_address import account_id
from app.ton_deposits import Cursor, Incoming, invoice, replay
from app.ton_operations import Supply, register
from app.ton_pricing import NANO
from app.ton_runtime import SALE_WALLET, TonRuntime
from app.ton_settings import change_settings, settings_for, trial_defaults
from app.ton_simulation import build
from app.ton_witness import Witness, accept_witness
from app.ton_worker import audit


async def setup(shop: Shop) -> None:
    actor = shop.trial_owner_id
    if not actor:
        raise PermissionError
    prior = await settings_for(shop, actor)
    if not prior.revision:
        policy = trial_defaults().model_copy(
            update={"sale_enabled": True, "deposit_enabled": True}
        )
        await change_settings(
            shop,
            actor,
            0,
            policy,
            "شروع آزمون مالک با نرخ و موجودی ساختگی",
            confirmed=True,
        )
    async with shop.engine.connect() as db:
        exists = await db.scalar(
            text("SELECT EXISTS(SELECT 1 FROM shop.ton_stock WHERE wallet=:wallet)"),
            {"wallet": SALE_WALLET},
        )
    if not exists:
        await register(
            shop,
            actor,
            Supply(
                source="TRIAL-V1",
                nano=str(200 * NANO),
                usdt_micro="480000000",
                purchase_toman="140160000",
                reference_toman="291600",
                trade_toman="0",
                withdrawal_toman="0",
                conversion_toman="0",
                reason="موجودی ساختگی برای آزمون مالک، بدون خرید",
                confirmed=True,
            ),
        )


async def issue(
    shop: Shop, runtime: TonRuntime, plan: dict[str, Any]
) -> dict[str, object]:
    if (
        plan.get("network") != -3
        or plan.get("slot") != 2
        or plan.get("version") != "testnet-v5r1-1"
        or plan.get("amount") != NANO // 10
        or not isinstance(plan.get("memo"), str)
    ):
        raise ValueError("Wrong testnet plan")
    actor = shop.trial_owner_id
    config = await settings_for(shop, actor)
    if not config.value.pricing or not config.value.deposit_enabled:
        raise PermissionError
    await runtime.sales.rates.refresh_if_due(config.value.pricing)
    async with shop.engine.begin() as db:
        await owner_only(shop, db, actor)
        account = await locked_profile(db, actor)
        action = CustomerAction(db, replace(account, trial=True), await load_policy(db))
        item = await invoice(
            action,
            UUID(plan["payment_id"]),
            runtime.receiver,
            nano=NANO // 10,
            market=runtime.sales.rates,
            signer_memo=plan["memo"],
        )
        if item.expires_at <= datetime.now(UTC):
            raise ValueError("Expired test invoice")
    return {
        "invoice": "open",
        "expires_at": item.expires_at.isoformat(),
        "amount_toman": item.amount,
    }


def parse_events(data: dict[str, Any], receiver: str) -> list[Incoming]:
    def raw(address: str) -> str:
        return "0:" + account_id(address, testnet=True)[1:].hex()

    if (
        data.get("network") != -3
        or data["receiver"] != receiver
        or data["receiver_id"] != raw(receiver)
        or data["sender_id"] != raw(data["sender"])
        or data["sender_id"] == data["receiver_id"]
        or not 3 <= len(data["transfers"]) <= 16
    ):
        raise ValueError("Unexpected testnet history")
    cursor = Cursor()
    result = []
    matched = 0
    seen: set[bytes] = set()
    for row in data["transfers"]:
        slot = row["trial_slot"]
        if type(slot) is not int or slot not in {0, matched + 1} or slot > 3:
            raise ValueError("Unexpected transfer slot")
        if slot:
            matched += 1
        event = Incoming(
            tx=bytes.fromhex(row["tx"]),
            position=row["position"],
            previous_position=row["previous_position"],
            previous_tx=bytes.fromhex(row["previous_tx"]),
            destination=row["destination"],
            body=bytes.fromhex(row["body"]),
            received_at=datetime.fromtimestamp(row["utime"], UTC),
            nano=row["nano"],
            testnet=row["testnet"],
            final=row["final"],
            internal=row["internal"],
            native=row["native"],
            success=row["success"],
            bounced=row["bounced"],
        )
        if (
            not cursor.follows(event)
            or event.destination != receiver
            or event.tx in seen
            or (slot != 0 and event.nano != NANO // 10)
            or event.memo != (row["memo"] or None)
            or bool(event.memo) != (slot == 2)
            or (not slot and bool(event.body))
            or not row["masterchain"]
            or not (event.internal and event.native and event.success and event.final)
            or event.bounced
            or event.received_at > datetime.now(UTC)
            or not 0 < row["net_nano"] <= event.nano
        ):
            raise ValueError("Invalid testnet event")
        seen.add(event.tx)
        result.append(event)
        cursor = Cursor(event.position, event.tx)
    if matched != 3:
        raise ValueError("Missing authorized transfer")
    return result


async def main(command: str, data: dict[str, Any]) -> object:
    settings = Settings()
    engine = settings.engine()
    try:
        shop = settings.shop(engine)
        if not shop or not (runtime := build(settings, shop)):
            raise PermissionError
        if command == "witness":
            witness = Witness.model_validate_json(json.dumps(data))
            await accept_witness(shop, settings.panel_origin, witness)
            return {"ownership_verified": True}
        if command == "setup":
            await setup(shop)
        elif command == "invoice":
            return await issue(shop, runtime, data)
        elif command == "replay":
            events = parse_events(data, runtime.receiver.address)
            async with engine.connect() as db:
                if not await db.scalar(
                    text(
                        "SELECT id FROM shop.ton_invoices WHERE wallet=:wallet AND user_id=:user AND sandbox AND memo=:memo"
                    ),
                    {
                        "wallet": runtime.receiver.id,
                        "user": shop.trial_owner_id,
                        "memo": next(e.memo for e in events if e.memo),
                    },
                ):
                    raise ValueError("Invoice not linked to the trial")
            outcomes = await replay(shop, runtime.receiver, events)
            return {"outcomes": list(outcomes), "balanced": await audit(shop, runtime)}
        elif command != "check":
            raise ValueError("Unknown command")
        return {"balanced": await audit(shop, runtime)}
    finally:
        await engine.dispose()


if __name__ == "__main__":
    try:
        mode = sys.argv[1]
        payload = (
            json.loads(sys.stdin.buffer.read(32768))
            if mode in {"invoice", "replay", "witness"}
            else {}
        )
        print(json.dumps(asyncio.run(main(mode, payload))))
    except Exception as exc:  # noqa: BLE001 - no raw input or database parameters
        print(type(exc).__name__)
        sys.exit(1)
