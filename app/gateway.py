"""مرز درگاه. بازگشت مرورگر و اعلان بیرونی فقط می‌توانند استعلام را آغاز کنند."""

import asyncio
import hashlib
import logging
import time
from dataclasses import dataclass
from enum import StrEnum
from typing import Protocol
from uuid import UUID, uuid4

from pydantic import SecretStr
from sqlalchemy import RowMapping, text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from app import bezanbecard as bbc
from app.customers import CustomerAction, locked_profile
from app.private_data import PrivateData
from app.providers import GatewayConfig, decrypt_key, operation
from app.providers import _load as provider
from app.rules import Method, load_policy
from app.shop import ConflictError
from app.wallet import (
    Deposit,
    DuplicateTransfer,
    State,
    _event,
    _post,
    get_deposit,
    invoice,
)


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


async def _load(
    db: AsyncConnection, key: UUID, *, bound: bool = False
) -> tuple[CustomerAction, Deposit]:
    uid = await db.scalar(
        text("SELECT user_id FROM shop.deposits WHERE id=:key AND method='gateway'"),
        {"key": key},
    )
    if uid is None:
        raise ValueError("Unknown operation")
    policy = await load_policy(db)
    action = CustomerAction(db, await locked_profile(db, uid), policy)
    if bound != bool(
        await db.scalar(
            text(
                "SELECT 1 FROM shop.payments WHERE operation=:id UNION ALL SELECT 1 FROM shop.gateway_orders WHERE operation=:id"
            ),
            {"id": key},
        )
    ):
        raise ConflictError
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


@dataclass(frozen=True, repr=False)
class Payment:
    url: str
    amount_rial: int
    credit_toman: int
    status: str
    received_rial: int
    remaining_rial: int


async def _details(db: AsyncConnection, key: UUID) -> RowMapping:
    return (
        (
            await db.execute(
                text("""
        SELECT p.*,k.owner_id,k.encrypted,
            coalesce(p.lease_until>clock_timestamp(),false) AS busy,
            coalesce(p.retry_at>clock_timestamp(),false) AS throttled,
            coalesce(p.next_check<=clock_timestamp(),p.checking IS NOT NULL) AS due
        FROM shop.payments p JOIN shop.provider_keys k ON p.key_id=k.id AND k.service='gateway'
        WHERE p.operation=:id FOR UPDATE OF p
    """),
                {"id": key},
            )
        )
        .mappings()
        .one()
    )


def _status(p: bbc.Payment, row: RowMapping, record: Deposit) -> str:
    if row["flagged"]:
        return str(row["result"])
    if record.state in (State.REJECTED, State.EXPIRED):
        if p.amount_received or p.status == "succeeded":
            return "late"
        return str(row["result"])
    if p.amount_overpaid or p.amount_received > p.expected_amount:
        return "overpaid"
    if (p.amount_received and p.status in ("expired", "canceled")) or (
        p.status == "succeeded"
        and p.expires_at <= time.time()
        and record.state != State.SETTLED
    ):
        return "late"
    if row["received_rial"] and p.amount_received < row["received_rial"]:
        return "mismatch"
    if p.status == "succeeded" and (
        p.amount_received != p.expected_amount
        or p.amount_shortfall
        or p.amount_remaining
        or p.amount_received < p.amount
    ):
        return "mismatch"
    if record.state == State.SETTLED and p.status != "succeeded":
        return "mismatch"
    if p.status == "partially_paid" and (
        not p.amount_received or not p.amount_remaining
    ):
        return "mismatch"
    if p.status == "requires_payment" and p.amount_received:
        return "mismatch"
    return p.status


_HOLD = {"late", "mismatch", "overpaid", "requires_review", "duplicate_transfer"}


class BezanCard:
    """Durable claims separate the database transaction from the provider call."""

    def __init__(
        self, engine: AsyncEngine, key: SecretStr, origin: str, contract: bbc.Contract
    ):
        self.engine = engine
        self.data = PrivateData(key)
        self.origin = origin
        self.contract = contract

    async def enabled(self, a: CustomerAction) -> bool:
        row = await provider(a.db, "gateway")
        return bool(
            Method.GATEWAY in a.policy.rules.methods
            and row["enabled"]
            and row["last_test_result"] == "ok"
            and not row["throttled"]
            and row["owner_id"] == a.profile.user_id
            and row["return_id"]
            and row["webhook_id"]
            and row["gateway"].get("environment") == "sandbox"
        )

    async def reserve(self, a: CustomerAction, key: UUID, amount: int) -> Deposit:
        if not await self.enabled(a):
            raise PermissionError
        row = await provider(a.db, "gateway")
        config = GatewayConfig.model_validate(row["gateway"])
        body = bbc.payload(config, self.origin, key, amount)
        record = await invoice(a, key, Method.GATEWAY, amount, sandbox=True)
        await a.db.execute(
            text("""
            INSERT INTO shop.payments(operation,key_id,return_id,webhook_id,revision,merchant,environment,
                    path,api_version,request,idempotency_key)
            VALUES (:id,:key,:rid,:wid,:rev,:merchant,'sandbox','/v1/payments',:version,:body,:dedupe)
            ON CONFLICT(operation) DO NOTHING
        """),
            {
                "id": key,
                "key": row["key_id"],
                "rid": row["return_id"],
                "wid": row["webhook_id"],
                "rev": row["revision"],
                "merchant": config.merchant,
                "version": bbc._VERSION,
                "body": self.data.encrypt_bytes(
                    body, purpose=f"order:{key}", user_id=record.user_id
                ),
                "dedupe": uuid4(),
            },
        )
        return record

    async def payment(self, a: CustomerAction, key: UUID) -> Payment | None:
        record = await get_deposit(a, key)
        if not record.sandbox:
            return None
        row = await _details(a.db, key)
        url = ""
        if (
            row["checkout"]
            and row["result"] == "requires_payment"
            and not row["busy"]
            and not row["received_rial"]
            and row["expires_at"].timestamp() > time.time()
            and await self.enabled(a)
        ):
            url = self.data.decrypt(
                row["checkout"], purpose=f"checkout:{key}", user_id=record.user_id
            )
            if not bbc._checkout(url):
                raise ValueError("Invalid checkout")
        return Payment(
            url,
            row["expected_rial"] or record.amount * 10,
            record.amount,
            row["result"],
            row["received_rial"] or 0,
            row["remaining_rial"] or 0,
        )

    async def dispatch(self, key: UUID) -> State:
        return await self._process(key, create=True)

    async def reconcile(self, key: UUID) -> State:
        return await self._process(key, create=False, refresh=True)

    async def _process(
        self, key: UUID, *, create: bool, refresh: bool = False
    ) -> State:
        claim = uuid4()
        async with self.engine.begin() as db:
            a, record = await _load(db, key, bound=True)
            row = await _details(db, key)
            if not record.sandbox or row["owner_id"] != record.user_id:
                raise ConflictError
            if row["busy"] or row["throttled"] or (not row["due"] and not refresh):
                return record.state
            if row["flagged"] and not row["payment_id"]:
                if row["due"]:
                    await db.execute(
                        text(
                            "UPDATE shop.payments SET next_check=NULL WHERE operation=:id"
                        ),
                        {"id": key},
                    )
                return record.state
            if create != (record.state == State.OPEN):
                return record.state
            current = await provider(db, "gateway")
            if current["key_id"] == row["key_id"] and current["throttled"]:
                await db.execute(
                    text("UPDATE shop.payments SET next_check=:at WHERE operation=:id"),
                    {"at": current["retry_at"], "id": key},
                )
                return record.state
            if create:
                if (
                    not await self.enabled(a)
                    or current["key_id"] != row["key_id"]
                    or current["revision"] != row["revision"]
                ):
                    await _save(db, row, "canceled")
                    return await _move(db, key, State.REJECTED)
                await _move(db, key, State.SENDING)
            await db.execute(
                text("""
                UPDATE shop.payments SET checking=:claim,lease_until=clock_timestamp()+interval '55 seconds',
                    next_check=NULL,checks=checks+1 WHERE operation=:key
            """),
                {"claim": claim, "key": key},
            )
        secret = decrypt_key(
            self.data, "gateway", row["key_id"], row["owner_id"], row["encrypted"]
        )
        if create:
            body = self.data.decrypt_bytes(
                row["request"], purpose=f"order:{key}", user_id=record.user_id
            )
            if row["path"] != "/v1/payments" or row["api_version"] != bbc._VERSION:
                raise ConflictError
            result = await self.contract.create(secret, row["idempotency_key"], body)
        elif row["payment_id"]:
            result = await self.contract.get(secret, row["payment_id"])
        else:
            result = await self.contract.search(secret, key)
            if result.status == "ok" and (
                candidate := bbc.parse(result.data, key, record.amount)
            ):
                result = await self.contract.get(secret, candidate.id)
                if result.status == "ok" and result.data.get("id") != candidate.id:
                    result = bbc.Result("ambiguous")
        async with self.engine.begin() as db:
            a, record = await _load(db, key, bound=True)
            row = await _details(db, key)
            if row["checking"] != claim:
                return record.state
            return await self._finish(a, record, row, result, create)

    async def _finish(
        self,
        a: CustomerAction,
        record: Deposit,
        row: RowMapping,
        result: bbc.Result,
        create: bool,
    ) -> State:
        db, key = a.db, record.id
        state = record.state
        p = (
            bbc.parse(result.data, key, record.amount, row["payment_id"])
            if result.status == "ok"
            else None
        )
        if state == State.SENDING:
            if create and result.status in (
                "validation_error",
                "unauthenticated",
                "forbidden",
            ):
                await _save(db, row, "canceled", result)
                return await _move(db, key, State.REJECTED)
            state = await _move(db, key, State.UNKNOWN)
        if not p:
            if result.status in ("ok", "ambiguous", "idempotency_key_reused"):
                await _save(db, row, "mismatch", result)
            else:
                delay = max(
                    result.retry_after, min(900, 10 * 2 ** min(row["checks"], 7))
                )
                # A stale unpaid response must not offer another payment after a timeout.
                label = (
                    "unknown" if row["result"] == "requires_payment" else row["result"]
                )
                await _save(db, row, label, result, delay=delay)
            return state
        await db.execute(
            text("SELECT pg_advisory_xact_lock(:id)"),
            {
                "id": int.from_bytes(
                    hashlib.sha256(p.id.encode()).digest()[:8], signed=True
                )
            },
        )
        if await db.scalar(
            text(
                "SELECT 1 FROM shop.payments WHERE payment_id=:pid AND operation<>:key"
            ),
            {"pid": p.id, "key": key},
        ):
            await _save(db, row, "duplicate_transfer", result)
            return state
        await db.execute(
            text("""
            UPDATE shop.payments SET payment_id=:pid,checkout=:url,expected_rial=:expected,
                received_rial=:received,remaining_rial=:remaining,expires_at=to_timestamp(:expires)
            WHERE operation=:key
        """),
            {
                "key": key,
                "pid": p.id,
                "url": self.data.encrypt(
                    p.checkout_url, purpose=f"checkout:{key}", user_id=record.user_id
                ),
                "expected": p.expected_amount,
                "received": p.amount_received,
                "remaining": p.amount_remaining,
                "expires": p.expires_at,
            },
        )
        label = _status(p, row, record)
        delay_next: int | None = None
        if create and label not in _HOLD:
            # Even a successful POST is never evidence of settlement.
            if label not in ("requires_payment", "partially_paid"):
                label = "processing"
            delay_next = 5
        elif state == State.UNKNOWN and label == "succeeded":
            try:
                state = await _post(
                    a,
                    record,
                    hashlib.sha256(p.id.encode()).hexdigest(),
                    None,
                    "gateway_verified",
                )
            except DuplicateTransfer:
                label = "duplicate_transfer"
        elif state == State.UNKNOWN and label in ("expired", "canceled"):
            state = await _move(
                db, key, State.EXPIRED if label == "expired" else State.REJECTED
            )
        elif label in ("requires_payment", "processing", "partially_paid"):
            delay_next = min(180, 10 * 2 ** min(row["checks"], 5))
        await _save(db, row, label, result, delay=delay_next)
        return state

    async def recover_one(self) -> bool:
        async with self.engine.connect() as db:
            entry = (
                await db.execute(
                    text("""
                SELECT operation,d.state FROM shop.payments p JOIN shop.deposits d ON d.id=p.operation
                WHERE (next_check<=clock_timestamp() OR lease_until<=clock_timestamp())
                    AND (retry_at IS NULL OR retry_at<=clock_timestamp())
                    AND (lease_until IS NULL OR lease_until<=clock_timestamp())
                ORDER BY coalesce(next_check,lease_until) LIMIT 1
            """)
                )
            ).first()
        if not entry:
            return False
        await self._process(entry.operation, create=entry.state == "open")
        return True

    async def run(self) -> None:
        while True:
            try:
                busy = await self.recover_one()
            except Exception as exc:  # noqa: BLE001 - Lease expiry retries failed jobs.
                logging.getLogger(__name__).error(
                    "payment_worker error=%s", type(exc).__name__
                )
                busy = False
            await asyncio.sleep(0.5 if busy else 5)


async def _save(
    db: AsyncConnection,
    row: RowMapping,
    label: str,
    result: bbc.Result | None = None,
    *,
    delay: int | None = None,
) -> None:
    error = result.status if result and result.status != "ok" else ""
    await db.execute(
        text("""
        WITH updated AS (
            UPDATE shop.payments SET checking=NULL,lease_until=NULL,result=:label,flagged=flagged OR :flagged,
                next_check=least(CASE WHEN checking IS NOT NULL THEN next_check END,clock_timestamp()+make_interval(secs=>CAST(:delay AS integer))),
                retry_at=clock_timestamp()+make_interval(secs=>CAST(:retry AS integer))
            WHERE operation=:id RETURNING operation,expected_rial,received_rial
        )
        INSERT INTO shop.payment_checks(operation,result,request_id,expected_rial,received_rial)
        SELECT operation,:code,:rid,expected_rial,received_rial FROM updated
    """),
        {
            "id": row["operation"],
            "label": label,
            "flagged": label in _HOLD,
            "delay": delay,
            "retry": max(2, result.retry_after) if result else None,
            "code": error or label,
            "rid": result.request_id if result else None,
        },
    )
    await operation(
        db,
        "gateway",
        row["revision"],
        error or label,
        retry=(result.retry_after if result else 0) or 60,
    )
