"""فقط برای پایگاه داده موقت و عملیات ساختگی، بدون بانک و تلگرام واقعی."""

import asyncio
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, patch
from uuid import UUID, uuid4

from aiogram import Bot
from pydantic import SecretStr
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine

from app.customers import Customers, MembershipRequired
from app.gateway import Result, Verification, dispatch, reconcile, unresolved
from app.notifications import process
from app.operations import Report, report
from app.receipts import Photo, image
from app.rules import Channel, Method, Rules, change_policy
from app.shop import ConflictError, Shop
from app.wallet import (
    Deposit,
    DuplicateTransfer,
    LimitExceeded,
    State,
    Statement,
    cancel_invoice,
    discrepancy,
    follow_up,
    get_deposit,
    history,
    invoice,
    manual_credit,
    recent,
    review,
    statement,
    submit_receipt,
)

OWNER, MANAGER = 23001, 23002
A, B, C, D = 23003, 23004, 23005, 23006


@contextmanager
def fails(error: type[Exception]) -> Iterator[None]:
    try:
        yield
    except error:
        return
    raise AssertionError(f"Expected {error.__name__}")


class FakeGateway:
    def __init__(self) -> None:
        self.calls = 0
        self.result = Result.PENDING
        self.timeout = False
        self.stop = False
        self.amount = 500_000
        self.transfer: str | None = None
        self.wrong_key = False

    async def create(self, operation: UUID, amount_rial: int) -> None:
        self.calls += 1
        assert amount_rial == 500_000
        if self.stop:
            raise RuntimeError("simulate interruption")
        if self.timeout:
            raise TimeoutError

    async def verify(self, operation: UUID) -> Verification:
        return Verification(
            uuid4() if self.wrong_key else operation,
            self.amount,
            self.result,
            self.transfer,
        )


async def exercise(engine: AsyncEngine) -> None:
    async with engine.begin() as db:
        await db.execute(
            text("UPDATE shop.sales_control SET mode='public',revision=revision+1")
        )
    shop = Shop(engine, OWNER, MANAGER, "مالک", "مدیر", production_allowed=True)
    bot = AsyncMock(spec=Bot)
    api = Customers(shop, bot)
    rules = Rules(
        phone_limit=650_000,
        full_limit=900_000,
        notify_reviewers=True,
        methods=tuple(Method),
        minimum=1,
        maximum=1_000_000,
    )
    with fails(PermissionError):
        await change_policy(shop, MANAGER, 0, rules, "test")
    await change_policy(shop, OWNER, 0, rules, "sample")
    with fails(ConflictError):
        await change_policy(shop, OWNER, 0, Rules(), "stale")

    async def balance(uid: int) -> Statement:
        async with api.action(uid) as action:
            return await statement(action)

    async def open_invoice(
        uid: int, amount: int, method: Method = Method.CARD, key: UUID | None = None
    ) -> Deposit:
        async with api.action(uid) as action:
            return await invoice(action, key or uuid4(), method, amount)

    data_key = SecretStr("ab" * 32)

    def sample(mid: int) -> Photo:
        return Photo(
            mid,
            f"file-{mid}",
            f"unique-{mid}",
            b"\xff\xd8\xff" + str(mid).encode() + b"\xff\xd9",
        )

    async def submit(record: Deposit, mid: int) -> State:
        async with api.action(record.user_id) as action:
            return await submit_receipt(action, record.id, sample(mid), data_key)

    async def decide(
        record: Deposit, transfer: str | None = "TEST1234", actor: int = OWNER
    ) -> State:
        return await review(
            shop,
            actor,
            record.user_id,
            record.id,
            amount=record.amount,
            revision=3 if record.id == first_id else 1,
            bank_amount=record.amount if transfer else None,
            matched=bool(transfer),
            resolved=not transfer,
            transfer=transfer,
            reason="checked",
        )

    async def manual(
        uid: int, key: UUID, reference: str, amount: int = 400_000
    ) -> State:
        return await manual_credit(shop, OWNER, uid, key, amount, reference, "checked")

    for uid in (A, B, C, D):
        assert (await balance(uid)).balance == 0
    with fails(PermissionError):
        await open_invoice(A, 100)
    with fails(PermissionError):
        await manual_credit(shop, MANAGER, A, uuid4(), 1, "TEST333", "test")
    async with engine.begin() as db:
        for uid in (A, B, C, D):
            await db.execute(
                text("""
              UPDATE shop.customers SET phone_digest=:digest,phone_suffix='0000',verified_at=now(),
                full_at=CASE WHEN user_id=:full THEN now() END WHERE user_id=:uid
            """),
                {"uid": uid, "digest": uid.to_bytes(32), "full": D},
            )

    # Concurrent requests with the same operation must return the original result.
    key = uuid4()
    assert set(
        await asyncio.gather(*(manual(A, key, "TEST001") for _ in range(5)))
    ) == {State.SETTLED}
    with fails(ConflictError):
        await manual(A, key, "TEST001", 401_000)
    assert await balance(A) == Statement(400_000, 400_000, 400_000, 0, 250_000, 400_000)
    with fails(LimitExceeded):
        await open_invoice(A, 251_000)
    pair = await asyncio.gather(
        open_invoice(A, 200_000), open_invoice(A, 200_000), return_exceptions=True
    )
    assert sum(isinstance(x, LimitExceeded) for x in pair) == 1
    record = next(x for x in pair if isinstance(x, Deposit))
    first_id = record.id
    assert await open_invoice(A, 200_000, key=record.id) == record
    assert (await balance(A)).remaining == 50_000
    with fails(PermissionError):
        async with api.action(B) as action:
            await submit_receipt(action, record.id, sample(101), data_key)
    assert set(await asyncio.gather(submit(record, 101), submit(record, 101))) == {
        State.REVIEW
    }
    with fails(PermissionError):
        await decide(record, actor=MANAGER)
    with fails(DuplicateTransfer):
        await review(
            shop,
            OWNER,
            A,
            record.id,
            amount=record.amount,
            revision=1,
            matched=True,
            bank_amount=record.amount,
            resolved=False,
            transfer="test۰۰۱",
            reason="match",
        )
    assert await image(shop, OWNER, record.id, data_key) == sample(101).data
    with fails(PermissionError):
        await image(shop, MANAGER, record.id, data_key)
    assert (
        await discrepancy(
            shop,
            OWNER,
            A,
            record.id,
            amount=record.amount,
            revision=2,
            reason="checked",
            resolved=True,
        )
        == "resolved"
    )
    with fails(ConflictError):
        await review(
            shop,
            OWNER,
            A,
            record.id,
            amount=123,
            transfer="TEST1234",
            reason="wrong",
            revision=3,
            matched=True,
            bank_amount=123,
            resolved=False,
        )
    results = await asyncio.gather(
        *(decide(record) for _ in range(6)), return_exceptions=True
    )
    assert (
        results.count(State.SETTLED) == 1
        and sum(isinstance(v, ConflictError) for v in results) == 5
    )
    with fails(ConflictError):
        await decide(record, None)
    assert await balance(A) == Statement(600_000, 600_000, 600_000, 0, 50_000, 600_000)
    last = await open_invoice(A, 50_000)
    with fails(ConflictError):
        await submit(last, 101)
    assert await submit(last, 102) == State.REVIEW
    replies = AsyncMock(spec=Bot)
    replies.send_rich_message.side_effect = TimeoutError
    assert await process(shop, replies)
    replies.send_rich_message.side_effect = None
    while await process(shop, replies):
        pass
    assert replies.copy_message.await_count == 0
    assert replies.send_rich_message.await_count == 2
    async with engine.connect() as db:
        assert (
            await db.scalar(
                text("SELECT count(*) FROM shop.notifications WHERE state='unknown'")
            )
            == 1
        )
    assert await decide(last, None) == State.REJECTED
    assert (await balance(A)).remaining == 50_000
    async with api.action(A) as action:
        await follow_up(action, last.id)
        with fails(ConflictError):
            await follow_up(action, last.id)
        assert (await get_deposit(action, last.id)).issue
    assert (await balance(A)).remaining == 50_000
    with fails(PermissionError):
        async with api.action(B) as action:
            await get_deposit(action, last.id)
    queue = await report(shop, OWNER, Report.DEPOSITS, 1, 5, str(last.id), "queue")
    assert queue["total"] == 1 and isinstance(queue["items"], list)
    assert queue["items"][0]["history"][0]["event"] == "claim"

    # Same bank transfer cannot be applied to two accounts. Losing transaction rolls back.
    bank_results = await asyncio.gather(
        manual(B, uuid4(), "SAME123", 1),
        manual(C, uuid4(), "SAME123", 1),
        return_exceptions=True,
    )
    assert bank_results.count(State.SETTLED) == 1
    assert sum(isinstance(x, DuplicateTransfer) for x in bank_results) == 1
    assert (await balance(B)).balance + (await balance(C)).balance == 1
    before = await balance(B)
    with fails(RuntimeError):
        async with api.action(B) as action:
            await invoice(action, uuid4(), Method.CARD, 1)
            raise RuntimeError("rollback")
    assert await balance(B) == before
    outstanding = await open_invoice(B, 10)
    with patch("app.wallet._now", return_value=datetime.now(UTC) + timedelta(days=10)):
        async with api.action(B) as action:
            assert (await get_deposit(action, outstanding.id)).state == State.OPEN
            assert (await statement(action)).reserved == 10
    async with api.action(B) as action:
        assert await cancel_invoice(action, outstanding.id) == State.REJECTED
    assert await balance(B) == before
    for _ in range(12):
        closed = await open_invoice(B, 1)
        async with api.action(B) as action:
            await cancel_invoice(action, closed.id)
    async with api.action(B) as action:
        older, more = await history(action, 2, 6)
        assert len(older) == 6 and more
    assert await submit(outstanding, 301) == State.REJECTED
    assert await balance(B) == before
    assert await image(shop, OWNER, outstanding.id, data_key) == sample(301).data
    cancelled = await open_invoice(B, 1)
    async with api.action(B) as action:
        assert (await recent(action))[0].id == cancelled.id
        assert await cancel_invoice(action, cancelled.id) == State.REJECTED
    assert await balance(B) == before
    await provider_checks(engine, api)
    assert await balance(D) == Statement(100_000, 100_000, 100_000, 0, 800_000, 100_000)

    for kind in Report:
        with fails(PermissionError):
            await report(shop, MANAGER, kind, 1, 1)
        data = await report(shop, OWNER, kind, 1, 1)
        assert data["items"] and "phone_digest" not in str(data)
    listed = await report(shop, OWNER, Report.CUSTOMERS, 1, 10, str(A))
    assert listed["total"] == 1 and isinstance(listed["items"], list)
    assert listed["items"][0]["remaining"] == 50_000

    # Existing commitments settle even if membership or the settings change.
    pending = await open_invoice(A, 50_000)
    await submit(pending, 104)
    channel = Channel(chat_id=-111, title="test", url="https://t.me/sample_channel")
    check = AsyncMock()
    await change_policy(
        shop, OWNER, 1, Rules(channels=(channel,)), "disable", check_channels=check
    )
    check.assert_awaited_once_with((channel,))
    bot.get_chat_member.side_effect = TimeoutError
    with fails(MembershipRequired):
        await balance(A)
    assert await decide(pending, "FINAL001") == State.SETTLED
    await change_policy(shop, OWNER, 2, Rules(), "restore")
    assert await balance(A) == Statement(650_000, 650_000, 650_000, 0, 0, 650_000)

    async with engine.connect() as db:
        assert await db.scalar(text("SELECT count(*) FROM shop.journal")) == 6
        assert (
            await db.scalar(
                text("SELECT count(*) FROM shop.deposits WHERE state='settled'")
            )
            == 6
        )
        assert (
            await db.scalar(
                text("SELECT count(*) FROM shop.deposits WHERE state='open'")
            )
            == 0
        )
    for sql in [
        "UPDATE shop.customers SET verified_at=NULL WHERE verified_at IS NOT NULL",
        "UPDATE shop.customers SET phone_suffix='5555' WHERE verified_at IS NOT NULL",
        "DELETE FROM shop.receipt_history",
        "UPDATE shop.journal SET balance_after=-1",
        "DELETE FROM shop.journal",
        "TRUNCATE shop.journal",
        "UPDATE shop.deposits SET amount=1 WHERE state='settled'",
        "UPDATE shop.deposit_events SET reason='rewrite'",
        "INSERT INTO shop.journal(user_id,deposit_id,amount,balance_after) SELECT user_id,id,-1,-1 FROM shop.deposits WHERE state='rejected'",
    ]:
        with fails(IntegrityError):
            async with engine.begin() as db:
                await db.execute(text(sql))

    async with engine.begin() as db:
        await db.execute(
            text("UPDATE shop.sales_control SET mode='test',revision=revision+1")
        )


async def provider_checks(engine: AsyncEngine, api: Customers) -> None:
    async def create() -> UUID:
        async with api.action(D) as action:
            return (await invoice(action, uuid4(), Method.GATEWAY, 50_000)).id

    provider = FakeGateway()
    provider.timeout = True
    key = await create()
    await asyncio.gather(*(dispatch(engine, provider, key) for _ in range(4)))
    assert provider.calls == 1 and await unresolved(engine) == [key]
    assert await unresolved(engine, key) == []
    provider.timeout = False
    provider.result = Result.PAID
    provider.transfer = "REF0001"
    provider.wrong_key = True
    assert await reconcile(engine, provider, key) == State.UNKNOWN
    provider.wrong_key = False
    provider.amount = 499_999
    assert await reconcile(engine, provider, key) == State.UNKNOWN
    provider.amount = 500_000
    with patch("app.wallet._now", return_value=datetime.now(UTC) + timedelta(days=2)):
        async with api.action(D) as action:
            assert (await statement(action)).reserved == 50_000
    assert set(
        await asyncio.gather(*(reconcile(engine, provider, key) for _ in range(3)))
    ) == {State.SETTLED}
    assert provider.calls == 1

    key = await create()
    provider.stop = True
    with fails(RuntimeError):
        await dispatch(engine, provider, key)
    assert await dispatch(engine, provider, key) == State.SENDING
    assert await unresolved(engine) == [key]
    with fails(DuplicateTransfer):
        await reconcile(engine, provider, key)
    provider.transfer = "REF0002"
    assert await reconcile(engine, provider, key) == State.SETTLED
    provider.stop = False
    provider.result = Result.FAILED
    provider.transfer = None
    assert await dispatch(engine, provider, await create()) == State.REJECTED
    assert provider.calls == 3 and not await unresolved(engine)
