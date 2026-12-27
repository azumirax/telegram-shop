"""Only synthetic ownership signatures and database replay in a disposable CI database."""

import asyncio
import base64
import binascii
import secrets
import time
from dataclasses import replace
from datetime import UTC, datetime
from uuid import UUID, uuid4

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from pydantic import SecretStr
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from app.config import Settings
from app.customers import CustomerAction, locked_profile
from app.rules import load_policy
from app.shop import ConflictError, Shop
from app.ton_deposits import (
    Cursor,
    Incoming,
    Outcome,
    TestWallet,
    apply_incoming,
    checkpoint,
    get_invoice,
    invoice,
)
from app.ton_history import history
from app.ton_settings import change_settings, settings_for
from app.ton_simulation import build
from app.ton_wallet_api import Confirm, Prepare, Registry, proposal_data
from app.ton_wallets import destination_for, invoice_address, observe
from app.ton_witness import V5_CODE, Witness, accept_witness, v5_account
from app.ton_worker import audit
from app.wallet import State

ORIGIN = "https://panel.example"
ACTOR = 919411
ADDRESS = "0QAAAQIDBAUGBwgJCgsMDQ4PEBESExQVFhcYGRobHB0eH_vs"


def fixture(key: Ed25519PrivateKey) -> str:
    payload = b"\xd1" + v5_account(key.public_key().public_bytes_raw())
    return base64.urlsafe_b64encode(
        payload + binascii.crc_hqx(payload, 0).to_bytes(2, "big")
    ).decode()


async def exercise(engine: AsyncEngine) -> None:
    shop = Shop(engine, ACTOR, ACTOR + 1, "مالک", "مدیر", trial_owner_id=ACTOR)
    config = Settings(
        environment="staging",
        db_password=SecretStr("a" * 30),
        redis_password=SecretStr("b" * 30),
        owner_id=ACTOR,
        trial_owner_id=ACTOR,
        data_key=SecretStr(secrets.token_hex(32)),
        ton_trial_receiver=ADDRESS,
    )
    runtime = build(config, shop)
    assert runtime
    store = Registry(shop, ACTOR, ORIGIN, ADDRESS)
    initial = await store.status()
    assert (
        initial["revision"] == "0"
        and initial["blocked"]
        and not initial["signer_ready"]
    )
    candidate = Ed25519PrivateKey.generate()
    address = fixture(candidate)
    request = Prepare(
        role="receive", address=address, revision="0", reason="جایگزینی کیف"
    )
    try:
        await replace(store, actor=ACTOR + 1).prepare(request)
    except PermissionError:
        pass
    else:
        raise AssertionError("Delegated rotation")
    try:
        await store.prepare(request.model_copy(update={"role": "sale"}))
    except ConflictError:
        pass
    else:
        raise AssertionError("Rotation while selling")
    proposal = await store.prepare(request)
    confirm = Confirm(
        id=UUID(str(proposal["id"])),
        confirmed=True,
        revision="0",
        reason=request.reason,
    )
    try:
        await store.confirm(confirm)
    except ConflictError:
        pass
    else:
        raise AssertionError("Proof required")

    def proof(proposal: dict[str, object], key: Ed25519PrivateKey) -> Witness:
        return Witness(
            id=UUID(str(proposal["id"])),
            network=-3,
            code=V5_CODE,
            source="offline" if proposal["role"] == "receive" else "signer",
            public_key=key.public_key().public_bytes_raw().hex(),
            signature=key.sign(str(proposal["challenge"]).encode()).hex(),
            legacy_sender=fixture(Ed25519PrivateKey.generate()),
            block=1,
            observed=int(time.time()),
            balance=1000,
            position=1,
            tx="a" * 64,
        )

    witness = proof(proposal, candidate)
    for bad in (
        witness.model_copy(update={"observed": 1}),
        witness.model_copy(update={"signature": "0" * 128}),
        proof(proposal, Ed25519PrivateKey.generate()),
    ):
        try:
            await accept_witness(shop, ORIGIN, bad)
        except ConflictError:
            pass
        else:
            raise AssertionError("Invalid attestation")
    await accept_witness(shop, ORIGIN, witness)
    async with engine.connect() as db:
        assert (await proposal_data(db, ACTOR, witness.id))["verified"]
    settings = await settings_for(shop, ACTOR)
    policy = settings.value.pricing
    assert policy
    await runtime.sales.rates.refresh_if_due(policy)
    async with engine.begin() as db:
        profile = await locked_profile(db, ACTOR, trial_owner_id=ACTOR)

        async def account(conn: AsyncConnection) -> CustomerAction:
            return CustomerAction(
                conn, replace(profile, trial=True), await load_policy(conn)
            )

        action = await account(db)
        old = await destination_for(action, runtime.receiver)
        swap = asyncio.create_task(store.confirm(confirm))
        item = await invoice(
            action, uuid4(), old, nano=100000000, market=runtime.sales.rates
        )
        assert not swap.done()
    await swap
    try:
        await store.confirm(confirm)
    except ConflictError:
        pass
    else:
        raise AssertionError("Spent challenge")
    async with engine.begin() as db:
        action = await account(db)
        original = await get_invoice(action, item.id)
        assert original and await invoice_address(action, original, old) == ADDRESS
        active = await destination_for(action, old)
        assert active.address == address and active.id != old.id
        for wallet in (old, active):
            try:
                await invoice(
                    action, uuid4(), wallet, nano=100000000, market=runtime.sales.rates
                )
            except ConflictError:
                pass
            else:
                raise AssertionError("Stale address or no reader")
    previous = await checkpoint(shop, old)
    event = Incoming(
        tx=secrets.token_bytes(32),
        position=previous.position + 1,
        previous_position=previous.position,
        previous_tx=previous.tx,
        destination=old.address,
        body=bytes(4) + item.memo.encode(),
        received_at=datetime.now(UTC),
        nano=item.nano,
        testnet=True,
        final=True,
        internal=True,
        native=True,
        success=True,
        bounced=False,
    )

    async def interrupted(target: TestWallet, cursor: Cursor) -> list[Incoming]:
        if target == active:
            raise OSError
        return [event]

    try:
        await observe(shop, old, interrupted)
    except ConflictError:
        pass
    else:
        raise AssertionError("Reader failure hidden")
    assert (await checkpoint(shop, old)).tx == event.tx and await checkpoint(
        shop, active
    ) == Cursor()
    assert await apply_incoming(shop, old, event) == Outcome.CREDITED

    async def healthy(target: TestWallet, cursor: Cursor) -> list[Incoming]:
        return []

    await observe(shop, old, healthy)
    async with engine.begin() as db:
        action = await account(db)
        new = await invoice(
            action, uuid4(), active, nano=item.nano, market=runtime.sales.rates
        )
        entries, _ = await history(action, old.id, invoices=True, page=1)
        assert new.memo != item.memo and {
            entry.id: entry.state for entry in entries
        }.items() >= {(item.id, State.SETTLED), (new.id, State.OPEN)}
    assert await audit(shop, runtime)
    status = await store.status()
    assert status["revision"] == "1" and status["previous"] and status["history"]
    disabled = await change_settings(
        shop,
        ACTOR,
        settings.revision,
        settings.value.model_copy(update={"sale_enabled": False}),
        "آزمون تعویض",
        confirmed=True,
    )
    try:
        sale = Prepare(
            role="sale", address=address, revision="1", reason="ثبت اولین کیف"
        )
        try:
            await store.prepare(sale)
        except ValueError:
            pass
        else:
            raise AssertionError("Reusing receiving address")
        key = Ed25519PrivateKey.generate()
        assert not (await store.status())["blocked"]
        p = await store.prepare(sale.model_copy(update={"address": fixture(key)}))
        w = proof(p, key)
        await accept_witness(shop, ORIGIN, w)
        await store.confirm(
            Confirm(id=w.id, confirmed=True, revision="1", reason=sale.reason)
        )
        assert (await store.status())["signer_ready"]
    finally:
        await change_settings(
            shop, ACTOR, disabled.revision, settings.value, "بازگردانی", confirmed=True
        )
    async with engine.connect() as db:
        assert (
            await db.scalar(
                text("SELECT count(*) FROM shop.journal WHERE ton_invoice_id=:id"),
                {"id": item.id},
            )
            == 1
        )
