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
from app.providers import GatewayConfig, check_account, decrypt_key, operation
from app.providers import _load as provider
from app.rules import Method, load_policy
from app.sales_mode import control
from app.shop import ConflictError, Shop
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
    db: AsyncConnection, key: UUID, *, bound: bool = False, trial_owner_id: int = 0
) -> tuple[CustomerAction, Deposit]:
    uid = await db.scalar(
        text("SELECT user_id FROM shop.deposits WHERE id=:key AND method='gateway'"),
        {"key": key},
    )
    if uid is None:
        raise ValueError("Unknown operation")
    policy = await load_policy(db)
    action = CustomerAction(
        db, await locked_profile(db, uid, trial_owner_id=trial_owner_id), policy
    )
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


async def _details(db: AsyncConnection, key: UUID) -> RowMapping | None:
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
        .one_or_none()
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
        self,
        engine: AsyncEngine,
        key: SecretStr,
        origin: str,
        contract: bbc.Contract,
        *,
        owner_id: int = 0,
        trial_owner_id: int = 0,
        production_allowed: bool = False,
        shop: Shop | None = None,
    ):
        self.shop = shop
        self.engine = engine
        self.data = PrivateData(key)
        self.origin = origin
        self.contract = contract
        self.owner_id = owner_id
        self.trial_owner_id = trial_owner_id if trial_owner_id == owner_id else 0
        self.production_allowed = production_allowed

    def _mode(self, a: CustomerAction, row: RowMapping) -> bbc.Environment | None:
        if (
            Method.GATEWAY not in a.policy.rules.methods
            or not a.profile.eligible
            or not row["enabled"]
            or row["last_test_result"] != "ok"
            or row["throttled"]
            or not row["return_id"]
            or not row["webhook_id"]
            or not row["gateway"].get("merchant")
        ):
            return None
        env = row["gateway"].get("environment")
        if a.scope and (not a.scope.enabled or a.scope.sandbox != (env == "sandbox")):
            return None
        if env == "sandbox" and (
            a.profile.trial if a.scope else a.profile.user_id == self.owner_id
        ):
            return "sandbox"
        if env == "production" and self.production_allowed and not a.profile.trial:
            return "production"
        return None

    async def mode(self, a: CustomerAction) -> bbc.Environment | None:
        return self._mode(a, await provider(a.db, "gateway"))

    async def enabled(self, a: CustomerAction) -> bool:
        return await self.mode(a) is not None

    async def reserve(
        self,
        a: CustomerAction,
        key: UUID,
        amount: int,
        *,
        expected_mode: bbc.Environment = "sandbox",
    ) -> Deposit:
        row = await provider(a.db, "gateway")
        mode = self._mode(a, row)
        if not mode:
            raise PermissionError
        if mode != expected_mode:
            raise ConflictError
        config = GatewayConfig.model_validate(row["gateway"])
        body = bbc.payload(config, self.origin, key, amount)
        record = await invoice(
            a, key, Method.GATEWAY, amount, sandbox=mode == "sandbox"
        )
        await a.db.execute(
            text("""
            INSERT INTO shop.payments(operation,key_id,return_id,webhook_id,revision,merchant,environment,
                    path,api_version,request,idempotency_key,sales_revision)
            VALUES (:id,:key,:rid,:wid,:rev,:merchant,:environment,'/v1/payments',:version,:body,:dedupe,:sales_revision)
            ON CONFLICT(operation) DO NOTHING
        """),
            {
                "id": key,
                "key": row["key_id"],
                "rid": row["return_id"],
                "wid": row["webhook_id"],
                "rev": row["revision"],
                "merchant": config.merchant,
                "environment": mode,
                "version": bbc._VERSION,
                "body": self.data.encrypt_bytes(
                    body, purpose=f"order:{key}", user_id=record.user_id
                ),
                "dedupe": uuid4(),
                "sales_revision": a.scope.revision if a.scope else None,
            },
        )
        return record

    async def payment(self, a: CustomerAction, key: UUID) -> Payment | None:
        record = await get_deposit(a, key)
        if record.method != Method.GATEWAY:
            return None
        row = await _details(a.db, key)
        if row is None:
            return None  # Legacy orders have no checkout under the payments contract.
        current = await provider(a.db, "gateway")
        url = ""
        if (
            row["checkout"]
            and (not a.scope or a.scope.revision == row["sales_revision"])
            and row["result"] == "requires_payment"
            and not row["busy"]
            and not row["received_rial"]
            and row["expires_at"].timestamp() > time.time()
            and self._mode(a, current) == row["environment"]
            and current["key_id"] == row["key_id"]
            and current["gateway"].get("merchant") == row["merchant"]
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
            state = await control(db)
            if state.quarantine:
                raise PermissionError
            a, record = await _load(db, key, bound=True)
            row = await _details(db, key)
            if row is None:
                return record.state
            if row["sandbox"] != record.sandbox:
                raise ConflictError
            if not record.sandbox and not self.production_allowed:
                raise PermissionError
            if row["busy"] or row["throttled"] or (not row["due"] and not refresh):
                return record.state
            # An old status button must not restart polling a failed creation.
            # A signed event can still schedule an independent lookup.
            if (
                record.sandbox
                and record.state == State.REJECTED
                and not row["payment_id"]
                and not row["due"]
            ):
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
                if self.shop:
                    scope = state.scope(self.shop, record.user_id)
                    if (
                        row["sales_revision"] != scope.revision
                        or not scope.enabled
                        or record.sandbox != scope.sandbox
                    ):
                        await _save(db, row, "canceled")
                        return await _move(db, key, State.REJECTED)
                    a = CustomerAction(
                        db,
                        await locked_profile(
                            db,
                            record.user_id,
                            trial_owner_id=record.user_id if scope.sandbox else 0,
                        ),
                        a.policy,
                        scope,
                    )
                if (
                    self._mode(a, current) != row["environment"]
                    or current["key_id"] != row["key_id"]
                    or current["revision"] != row["revision"]
                ):
                    await _save(db, row, "canceled")
                    return await _move(db, key, State.REJECTED)
                await _move(db, key, State.SENDING)
            await db.execute(
                text("""
                UPDATE shop.payments SET checking=:claim,lease_until=clock_timestamp()+interval '75 seconds',
                    next_check=NULL,checks=checks+1 WHERE operation=:key
            """),
                {"claim": claim, "key": key},
            )
        secret = decrypt_key(
            self.data, "gateway", row["key_id"], row["owner_id"], row["encrypted"]
        )
        contract = self.contract.for_environment(row["environment"])
        if create:
            body = self.data.decrypt_bytes(
                row["request"], purpose=f"order:{key}", user_id=record.user_id
            )
            if row["path"] != "/v1/payments" or row["api_version"] != bbc._VERSION:
                raise ConflictError
            result = await contract.create(secret, row["idempotency_key"], body)
        elif row["payment_id"]:
            result = await contract.get(secret, row["payment_id"])
        else:
            result = await contract.search(secret, key)
            if result.status == "ok" and (
                candidate := bbc.parse(
                    result.data, key, record.amount, environment=row["environment"]
                )
            ):
                result = await contract.get(secret, candidate.id)
                if result.status == "ok" and result.data.get("id") != candidate.id:
                    result = bbc.Result("ambiguous")
        # No current settings are used to settle an old order. A credential's
        # account must still match the merchant captured when it was reserved.
        if (
            not create
            and result.status == "ok"
            and result.data.get("status") == "succeeded"
        ):
            account, _, retry = await check_account(
                contract.client,
                secret,
                GatewayConfig(environment=row["environment"], merchant=row["merchant"]),
            )
            if account != "ok":
                result = bbc.Result(
                    "ambiguous" if account == "validation_error" else account,
                    retry_after=retry,
                )
        async with self.engine.begin() as db:
            a, record = await _load(db, key, bound=True)
            row = await _details(db, key)
            if row is None or row["checking"] != claim:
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
            bbc.parse(
                result.data,
                key,
                record.amount,
                row["payment_id"],
                environment=row["environment"],
                previous_expected=None if create else row["expected_rial"],
            )
            if result.status == "ok"
            else None
        )
        if state == State.SENDING:
            no_destination = (
                result.status == "card_none_available"
                and record.sandbox
                and row["environment"] == "sandbox"
                and row["checks"] == 1
                and row["payment_id"] is None
                and row["next_check"] is None  # no callback during the POST
                and not row["flagged"]
            )
            if create and (
                no_destination
                or result.status in ("validation_error", "unauthenticated", "forbidden")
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
        # Retain the original sandbox digest for 0010 settlements. Production
        # payment ids live in a separate namespace even if the strings match.
        external_id = p.id if record.sandbox else "production:" + p.id
        digest = hashlib.sha256(external_id.encode()).digest()
        await db.execute(
            text("SELECT pg_advisory_xact_lock(:id)"),
            {"id": int.from_bytes(digest[:8], signed=True)},
        )
        if await db.scalar(
            text(
                "SELECT 1 FROM shop.payments WHERE environment=:env AND payment_id=:pid AND operation<>:key"
            ),
            {"pid": p.id, "key": key, "env": row["environment"]},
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
                    digest.hex(),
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
                    AND (p.sandbox OR :production)
                    AND (retry_at IS NULL OR retry_at<=clock_timestamp())
                    AND (lease_until IS NULL OR lease_until<=clock_timestamp())
                ORDER BY coalesce(next_check,lease_until) LIMIT 1
            """),
                    {"production": self.production_allowed},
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
