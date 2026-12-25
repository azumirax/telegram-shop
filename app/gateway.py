"""مرز درگاه. بازگشت مرورگر و اعلان بیرونی فقط می‌توانند استعلام را آغاز کنند."""

import hashlib
import hmac
from dataclasses import dataclass
from enum import StrEnum
from typing import Protocol
from uuid import UUID, uuid4

from pydantic import SecretStr
from sqlalchemy import RowMapping, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from app import bezanbecard as bbc
from app.customers import CustomerAction, locked_profile
from app.private_data import PrivateData
from app.providers import GatewayConfig, decrypt_key, operation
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
            text("SELECT 1 FROM shop.gateway_orders WHERE operation=:id"), {"id": key}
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


async def _details(db: AsyncConnection, key: UUID) -> RowMapping:
    return (
        (
            await db.execute(
                text("""
        SELECT g.*,k.owner_id,k.encrypted,coalesce(g.next_check<=clock_timestamp(),false) AS due
        FROM shop.gateway_orders g JOIN shop.provider_keys k ON k.id=g.key_id AND k.service='gateway'
        WHERE g.operation=:id FOR UPDATE OF g
    """),
                {"id": key},
            )
        )
        .mappings()
        .one()
    )


async def _result(
    db: AsyncConnection, row: RowMapping, label: str, *, delay: int | None = None
) -> None:
    await db.execute(
        text("""
        UPDATE shop.gateway_orders SET result=:label,checking=NULL,
            next_check=clock_timestamp()+make_interval(secs=>CAST(:delay AS integer))
        WHERE operation=:id
    """),
        {"id": row["operation"], "label": label, "delay": delay},
    )
    await db.execute(
        text("""
        INSERT INTO shop.gateway_checks(operation,result) VALUES (:id,:label)
    """),
        {"id": row["operation"], "label": label},
    )
    await operation(db, "gateway", row["revision"], label)


class BezanCard:
    """فقط قرارداد ساختگی. هر سفارش به نسخه اتصال و کلید زمان رزرو وابسته است."""

    def __init__(
        self, engine: AsyncEngine, key: SecretStr, origin: str, contract: bbc.Contract
    ):
        self.engine = engine
        self.data = PrivateData(key)
        self.origin = origin
        self.contract = contract

    async def reserve(self, action: CustomerAction, key: UUID, amount: int) -> Deposit:
        db = action.db
        if await db.scalar(
            text("SELECT 1 FROM shop.gateway_orders WHERE operation=:key"), {"key": key}
        ):
            return await invoice(action, key, Method.GATEWAY, amount)
        row = (
            await db.execute(
                text("""
            SELECT revision,key_id,gateway FROM shop.providers
            WHERE name='gateway' AND enabled AND last_test_result='ok' FOR SHARE
        """)
            )
        ).one_or_none()
        if not row:
            raise PermissionError
        config = GatewayConfig.model_validate(row.gateway)
        body = bbc.payload(config, self.origin, key, amount)
        record = await invoice(action, key, Method.GATEWAY, amount)
        if record.state is not State.OPEN:
            raise ConflictError
        await db.execute(
            text("""
            INSERT INTO shop.gateway_orders(operation,key_id,revision,merchant,environment,
                        request,idempotency_key,result,next_check)
            VALUES (:id,:key,:rev,:merchant,:env,:body,:dedupe,'queued',clock_timestamp())
        """),
            {
                "id": key,
                "key": row.key_id,
                "rev": row.revision,
                "merchant": config.merchant,
                "env": config.environment,
                "dedupe": uuid4(),
                "body": self.data.encrypt_bytes(
                    body, purpose=f"order:{key}", user_id=record.user_id
                ),
            },
        )
        return record

    def _secret(self, row: RowMapping) -> SecretStr:
        return decrypt_key(
            self.data, "gateway", row["key_id"], row["owner_id"], row["encrypted"]
        )

    async def dispatch(self, key: UUID) -> State:
        async with self.engine.begin() as db:
            _, record = await _load(db, key, bound=True)
            if record.state is not State.OPEN:
                return record.state
            row = await _details(db, key)
            body = self.data.decrypt_bytes(
                row["request"], purpose=f"order:{key}", user_id=record.user_id
            )
            secret = self._secret(row)
            await _move(db, key, State.SENDING)
            await _result(db, row, "creating", delay=30)

        status, data = await self.contract.create(secret, row["idempotency_key"], body)
        reply = (
            bbc.created(data, key, record.amount, row["merchant"])
            if status == "ok"
            else None
        )
        async with self.engine.begin() as db:
            _, record = await _load(db, key, bound=True)
            if record.state is not State.SENDING:
                return record.state
            row = await _details(db, key)
            if reply:
                try:
                    async with db.begin_nested():
                        await db.execute(
                            text("""
                            UPDATE shop.gateway_orders SET order_id=:order,token_digest=:digest,
                                token=:token,payment_url=:url,unique_amount=:amount WHERE operation=:key
                        """),
                            {
                                "key": key,
                                "order": reply.order_id,
                                "amount": reply.unique_amount,
                                "digest": hashlib.sha256(
                                    reply.payment_token.encode()
                                ).digest(),
                                "token": self.data.encrypt(
                                    reply.payment_token,
                                    purpose=f"token:{key}",
                                    user_id=record.user_id,
                                ),
                                "url": self.data.encrypt(
                                    reply.payment_url,
                                    purpose=f"url:{key}",
                                    user_id=record.user_id,
                                ),
                            },
                        )
                except IntegrityError:
                    await _result(db, row, "duplicate_order")
                else:
                    label = "verify_payment" if reply.status == "paid" else reply.status
                    await _result(db, row, label, delay=0)
            else:
                await _result(db, row, "invalid_response" if status == "ok" else status)
            return await _move(db, key, State.UNKNOWN)

    async def payment(self, action: CustomerAction, key: UUID) -> Payment | None:
        record = await get_deposit(action, key)
        if record.method != Method.GATEWAY:
            raise PermissionError
        row = await _details(action.db, key)
        if (
            record.state is not State.UNKNOWN
            or row["result"] != "pending"
            or not row["token"]
        ):
            return None
        url = self.data.decrypt(
            row["payment_url"], purpose=f"url:{key}", user_id=record.user_id
        )
        return Payment(url, row["unique_amount"], record.amount)

    async def notify(self, key: UUID, token: str) -> None:
        # callback و بازگشت مرورگر هیچ وضعیت یا مبلغی را تعیین نمی‌کنند.
        if not token.isascii() or not 16 <= len(token) <= 128:
            return
        async with self.engine.connect() as db:
            digest = await db.scalar(
                text("""
                SELECT token_digest FROM shop.gateway_orders WHERE operation=:id
            """),
                {"id": key},
            )
        if digest and hmac.compare_digest(
            hashlib.sha256(token.encode()).digest(), digest
        ):
            await self.reconcile(key)

    async def reconcile(self, key: UUID) -> State:
        claim = uuid4()
        async with self.engine.begin() as db:
            _, record = await _load(db, key, bound=True)
            row = await _details(db, key)
            if not row["due"] or record.state not in (State.SENDING, State.UNKNOWN):
                return record.state
            if not row["token"]:
                # نتیجه ایجاد نامشخص است. تکرار خودکار فقط پس از تضمین رسمی مجاز می‌شود.
                await _result(db, row, "unknown_no_token")
                return (
                    await _move(db, key, State.UNKNOWN)
                    if record.state is State.SENDING
                    else record.state
                )
            secret = self._secret(row)
            order = bbc.Created(
                row["order_id"],
                self.data.decrypt(
                    row["token"], purpose=f"token:{key}", user_id=record.user_id
                ),
                self.data.decrypt(
                    row["payment_url"], purpose=f"url:{key}", user_id=record.user_id
                ),
                row["unique_amount"],
                row["result"],
            )
            await db.execute(
                text("""
                UPDATE shop.gateway_orders SET checking=:claim,checks=checks+1,
                    next_check=clock_timestamp()+interval '30 seconds' WHERE operation=:id
            """),
                {"id": key, "claim": claim},
            )

        status, data = await self.contract.query(secret, order.payment_token)
        proof = (
            bbc.verify(data, key, record.amount, row["merchant"], order)
            if status == "ok"
            else bbc.Proof(status)
        )
        async with self.engine.begin() as db:
            action, record = await _load(db, key, bound=True)
            row = await _details(db, key)
            if row["checking"] != claim or record.state is not State.UNKNOWN:
                return record.state
            label = proof.status
            held = await db.scalar(
                text("""
                SELECT 1 FROM shop.gateway_checks WHERE operation=:id AND result IN ('expired','mismatch','duplicate_transfer') LIMIT 1
            """),
                {"id": key},
            )
            if held and label in ("pending", "paid"):
                label = "needs_review"
            if label == "paid" and proof.reference:
                try:
                    state = await _post(
                        action, record, proof.reference, None, "gateway_verified"
                    )
                except DuplicateTransfer:
                    label = "duplicate_transfer"
                else:
                    await _result(db, row, "paid")
                    return state
            delay = min(3600, 60 * 2 ** min(6, row["checks"] - 1))
            await _result(db, row, label, delay=delay)
            return record.state

    async def recover_one(self) -> bool:
        async with self.engine.connect() as db:
            row = (
                await db.execute(
                    text("""
                SELECT operation,result FROM shop.gateway_orders WHERE next_check<=clock_timestamp()
                ORDER BY next_check LIMIT 1
            """)
                )
            ).one_or_none()
        if not row:
            return False
        if row.result == "queued":
            await self.dispatch(row.operation)
        else:
            await self.reconcile(row.operation)
        return True
