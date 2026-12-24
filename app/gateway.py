"""مرز درگاه. بازگشت مرورگر و اعلان بیرونی فقط می‌توانند استعلام را آغاز کنند."""

from dataclasses import dataclass
from enum import StrEnum
from typing import Protocol
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from app.customers import CustomerAction, locked_profile
from app.rules import load_policy
from app.wallet import Deposit, State, _event, _post, get_deposit


class Result(StrEnum):
    PAID = "paid"
    FAILED = "failed"
    PENDING = "pending"


@dataclass(frozen=True)
class Verification:
    operation: UUID
    amount_rial: int
    result: Result
    transfer: str | None = None


class Gateway(Protocol):
    """The trusted adapter authenticates the merchant and queries the provider directly."""

    async def create(self, operation: UUID, amount_rial: int) -> None: ...

    async def verify(self, operation: UUID) -> Verification: ...


async def _load(db: AsyncConnection, key: UUID) -> tuple[CustomerAction, Deposit]:
    uid = await db.scalar(
        text("SELECT user_id FROM shop.deposits WHERE id=:key AND method='gateway'"),
        {"key": key},
    )
    if uid is None:
        raise ValueError("Unknown operation")
    policy = await load_policy(db)
    action = CustomerAction(db, await locked_profile(db, uid), policy)
    return action, await get_deposit(action, key)


async def _move(db: AsyncConnection, key: UUID, state: State) -> State:
    await db.execute(
        text("UPDATE shop.deposits SET state=:state WHERE id=:id"),
        {"id": key, "state": state.value},
    )
    await _event(db, key, state, None, "gateway")
    return state


async def dispatch(engine: AsyncEngine, adapter: Gateway, key: UUID) -> State:
    """Only one worker may initiate. A crash even before I/O requires inquiry."""
    async with engine.begin() as db:
        _, record = await _load(db, key)
        if record.state is not State.OPEN:
            return record.state
        await _move(db, key, State.SENDING)
    try:
        await adapter.create(key, record.amount * 10)
    except OSError:
        # Adapter translates connection failures/timeouts to OSError.
        return await _finish(engine, key, None)
    return await reconcile(engine, adapter, key)


async def reconcile(engine: AsyncEngine, adapter: Gateway, key: UUID) -> State:
    async with engine.begin() as db:
        _, record = await _load(db, key)
        if record.state not in (State.SENDING, State.UNKNOWN):
            return record.state
    try:
        proof = await adapter.verify(key)
    except OSError:
        proof = None
    return await _finish(engine, key, proof)


async def _finish(engine: AsyncEngine, key: UUID, proof: Verification | None) -> State:
    async with engine.begin() as db:
        action, record = await _load(db, key)
        if record.state not in (State.SENDING, State.UNKNOWN):
            return record.state
        if (
            proof is not None
            and proof.operation == key
            and type(proof.amount_rial) is int
            and proof.amount_rial == record.amount * 10
        ):
            if proof.result is Result.FAILED and proof.transfer is None:
                return await _move(db, key, State.REJECTED)
            if proof.result is Result.PAID and proof.transfer:
                return await _post(
                    action, record, proof.transfer, None, "gateway_verified"
                )
        if record.state is State.UNKNOWN:
            return record.state
        return await _move(db, key, State.UNKNOWN)


async def unresolved(engine: AsyncEngine, after: UUID | None = None) -> list[UUID]:
    """Recover durable operations in pages. The only allowed next call is verify."""
    async with engine.connect() as db:
        rows = await db.scalars(
            text("""
            SELECT id FROM shop.deposits WHERE method='gateway' AND state IN ('sending','unknown')
                AND (CAST(:after AS uuid) IS NULL OR id>:after) ORDER BY id LIMIT 100
        """),
            {"after": after},
        )
        return list(rows)
