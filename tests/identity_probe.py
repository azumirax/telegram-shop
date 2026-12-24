"""آزمون احراز در پایگاه موقت با داده ساختگی و بدون تماس با تلگرام."""

import asyncio
import hmac
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any
from unittest.mock import AsyncMock

from aiogram import Bot
from pydantic import SecretStr
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from app.access import Permission
from app.customers import Customers
from app.identity import Case, Identity, current, decide, media, purge, queue
from app.notifications import identity_notice
from app.private_data import PrivateData
from app.shop import ConflictError, Shop

OWNER, MANAGER = 23001, 23002
A, B, C, D = 23011, 23012, 23013, 23014
_KEY = SecretStr("ab" * 32)
_SECRET = SecretStr("mock" * 8)
_FILES = {
    "card": b"\xff\xd8\xff\xe0synthetic-card\xff\xd9",
    "pledge": b"\xff\xd8\xff\xe0synthetic-pledge\xff\xd9",
    "video": b"\x00\x00\x00\x10ftypisom\x00\x00\x00\x00synthetic-clip",
}
_PAN = {
    A: "1234" * 3 + "1238",
    B: "1234" * 3 + "1246",
    C: "1234" * 3 + "1253",
    D: "1234" * 3 + "1261",
}


@contextmanager
def _fails(*errors: type[Exception]) -> Iterator[None]:
    try:
        yield
    except errors:
        return
    raise AssertionError("Operation unexpectedly succeeded")


async def _verified(engine: AsyncEngine) -> None:
    private = PrivateData(_KEY)
    async with engine.begin() as db:
        for uid in (A, B, C, D):
            mobile = f"+989{uid:09}"
            await db.execute(
                text("""
                    INSERT INTO shop.customers
                        (user_id,phone_digest,phone_suffix,phone_encrypted,verified_at)
                    VALUES (:uid,:digest,:suffix,:encrypted,now())
                """),
                {
                    "uid": uid,
                    "digest": hmac.digest(
                        _SECRET.get_secret_value().encode(),
                        f"mobile:{mobile}".encode(),
                        "sha256",
                    ),
                    "suffix": mobile[-4:],
                    "encrypted": private.encrypt(mobile, purpose="phone", user_id=uid),
                },
            )


async def exercise(engine: AsyncEngine) -> None:
    shop = Shop(engine, OWNER, MANAGER, "مالک", "مدیر")
    api = Customers(shop, AsyncMock(spec=Bot))
    identity = Identity(_KEY, _SECRET)

    async def begin(uid: int) -> Case:
        async with api.action(uid) as action:
            return await identity.begin(action)

    async def lookup(uid: int) -> Case:
        async with api.action(uid) as action:
            result = await current(action)
            assert result is not None
            return result

    async def save(
        uid: int, case: Case, kind: str, data: str | bytes, mid: int
    ) -> Case:
        async with api.action(uid) as action:
            return await identity.save(action, case.id, case.revision, kind, data, mid)

    async def submit(uid: int, case: Case) -> Case:
        async with api.action(uid) as action:
            return await identity.submit(action, case.id, case.revision)

    async def cancel(uid: int, case: Case) -> Case:
        async with api.action(uid) as action:
            return await identity.cancel(action, case.id, case.revision)

    async def files(case: Case) -> dict[str, bytes]:
        async with engine.connect() as db:
            rows = await db.execute(
                text("SELECT kind,content FROM shop.identity_files WHERE case_id=:id"),
                {"id": case.id},
            )
            return {r.kind: r.content for r in rows}

    async def grants(value: frozenset[Permission]) -> None:
        snapshot = await shop.snapshot()
        if snapshot.policy.grants != value:
            await shop.change_grants(OWNER, snapshot.revision, value, "synthetic")

    async def read(actor: int, case: Case, kind: str) -> bytes:
        return await media(shop, actor, _KEY, case.id, case.revision, kind)

    async def entry(actor: int, case: Case) -> tuple[int, dict[str, Any]]:
        listing = await queue(shop, actor, state="pending")
        assert _PAN[A] not in str(listing) and f"+989{A:09}" not in str(listing)
        item = next(i for i in listing["items"] if i["id"] == case.id)
        assert item["revision"] == case.revision and item["events"]
        return listing["policy_revision"], item

    async def complete(uid: int) -> Case:
        case = await begin(uid)
        for mid, (kind, content) in enumerate(_FILES.items(), 1):
            case = await save(uid, case, kind, content, mid)
        case = await save(uid, case, "pan", _PAN[uid], 4)
        return await submit(uid, case)

    async def review(
        actor: int,
        case: Case,
        policy_revision: int,
        checks: list[bool],
        decision: str = "approved",
        correction: str | None = None,
        reason: str = "checked",
    ) -> str:
        return await decide(
            shop,
            actor,
            case.id,
            case.revision,
            policy_revision,
            decision,
            correction,
            checks,
            reason,
        )

    with _fails(PermissionError):
        await begin(23015)
    await _verified(engine)
    draft, other = await asyncio.gather(begin(A), begin(A))
    assert draft.id == other.id and draft.revision == other.revision
    assert draft.state == "draft" and draft.missing == (
        "card",
        "pledge",
        "video",
        "pan",
    )
    async with api.action(B) as action:
        assert await current(action) is None
    with _fails(PermissionError, ConflictError, ValueError):
        await save(B, draft, "card", _FILES["card"], 1)
    with _fails(PermissionError, ConflictError, ValueError):
        await cancel(B, draft)
    with _fails(ValueError, ConflictError):
        await submit(A, draft)
    with _fails(ValueError):
        await save(A, draft, "card", _FILES["video"], 1)
    with _fails(RuntimeError):
        async with api.action(A) as action:
            await identity.save(
                action, draft.id, draft.revision, "card", _FILES["card"], 1
            )
            raise RuntimeError("rollback")
    assert not await files(draft) and (await lookup(A)).revision == draft.revision

    # دو ورودی از یک نسخه باید فقط یک تغییر ثبت کنند.
    saves = await asyncio.gather(
        save(A, draft, "card", _FILES["card"], 2),
        save(A, draft, "card", _FILES["card"], 3),
        return_exceptions=True,
    )
    assert sum(isinstance(x, ConflictError) for x in saves) == 1
    case = next(x for x in saves if isinstance(x, Case))
    assert case.revision == draft.revision + 1 and case.missing == (
        "pledge",
        "video",
        "pan",
    )
    case = await save(A, case, "pledge", _FILES["pledge"], 4)
    with _fails(ConflictError):
        await save(A, case, "video", _FILES["video"], 4)
    case = await save(A, case, "video", _FILES["video"], 5)
    with _fails(ValueError):
        await save(A, case, "pan", "0" * 16, 6)
    case = await save(A, case, "pan", _PAN[A], 7)
    assert not case.missing and case.suffix == _PAN[A][-4:]
    encrypted = await files(case)
    assert set(encrypted) == {*_FILES, "pan"}
    for kind, raw in {**_FILES, "pan": _PAN[A].encode()}.items():
        assert raw not in encrypted[kind] and len(encrypted[kind]) > len(raw)
    with _fails(PermissionError, ConflictError, ValueError):
        await submit(B, case)
    submissions = await asyncio.gather(
        submit(A, case), submit(A, case), return_exceptions=True
    )
    assert sum(isinstance(x, ConflictError) for x in submissions) == 1
    pending = next(x for x in submissions if isinstance(x, Case))
    assert pending.state == "pending" and pending.revision == case.revision + 1
    with _fails(ConflictError, ValueError):
        await save(A, pending, "pan", _PAN[A], 8)

    original = (await shop.snapshot()).policy.grants
    try:
        await grants(frozenset())
        for actor in (MANAGER, B):
            with _fails(PermissionError):
                await queue(shop, actor)
            with _fails(PermissionError):
                await read(actor, pending, "card")
        await grants(frozenset({Permission.REVIEW_IDENTITY}))
        revision, item = await entry(OWNER, pending)
        assert item["user_id"] == A and item["phone_suffix"] == str(A)[-4:]
        assert item["suffix"] == _PAN[A][-4:]
        checks = [True] * len(item["checks"])
        assert checks
        with _fails(ValueError, PermissionError):
            await read(OWNER, pending, "pan")
        for kind, raw in _FILES.items():
            assert await read(OWNER, pending, kind) == raw
        with _fails(PermissionError, ValueError, ConflictError):
            await review(MANAGER, pending, revision, checks)
        with _fails(ValueError, PermissionError, ConflictError):
            await review(OWNER, pending, revision, [False] * len(checks))
        with _fails(ConflictError):
            await review(OWNER, pending, revision + 1, checks)

        # اصلاح یک مدرک، مجوز استفاده از بازبینی نسخه قبلی را باطل می‌کند.
        reason = "ویدیو واضح نیست"
        await review(OWNER, pending, revision, checks, "correction", "video", reason)
        correction = await lookup(A)
        assert correction.state == "correction" and correction.correction == "video"
        assert correction.reason == reason and correction.missing == ("video",)
        with _fails(ConflictError, PermissionError, ValueError):
            await read(OWNER, pending, "video")
        with _fails(ConflictError, PermissionError, ValueError):
            await save(A, correction, "card", _FILES["card"], 9)
        updated = _FILES["video"] + b"-new"
        repaired = await save(A, correction, "video", updated, 10)
        assert repaired.state == "draft" and not repaired.missing
        after = await files(repaired)
        for kind in ("card", "pledge", "pan"):
            assert after[kind] == encrypted[kind]
        assert after["video"] != encrypted["video"]
        ready = await submit(A, repaired)
        revision, item = await entry(MANAGER, ready)
        checks = [True] * len(item["checks"])

        with _fails(PermissionError, ConflictError, ValueError):
            await review(OWNER, ready, revision, checks)
        for actor in (OWNER, MANAGER):
            for kind, raw in {**_FILES, "video": updated}.items():
                assert await read(actor, ready, kind) == raw
        await grants(frozenset())
        with _fails(PermissionError):
            await read(MANAGER, ready, "card")
        with _fails(PermissionError):
            await review(MANAGER, ready, revision, checks)
        await grants(frozenset({Permission.REVIEW_IDENTITY}))

        # رقابت مالک و مدیر روی یک نسخه، فقط یک ارتقا و یک تصمیم معتبر.
        revision, _ = await entry(OWNER, ready)
        outcomes = await asyncio.gather(
            review(OWNER, ready, revision, checks),
            review(MANAGER, ready, revision, checks),
            return_exceptions=True,
        )
        assert sum(isinstance(x, ConflictError) for x in outcomes) == 1
        assert sum(isinstance(x, str) for x in outcomes) == 1
        async with api.action(A) as action:
            assert action.profile.full_at is not None
        async with engine.connect() as db:
            row = (
                await db.execute(
                    text("""
                SELECT state,revision FROM shop.identity_cases WHERE id=:id
            """),
                    {"id": ready.id},
                )
            ).one()
            assert row.state == "approved" and row.revision == ready.revision + 1
            assert (
                await db.scalar(
                    text(
                        "SELECT count(*) FROM shop.level_changes WHERE user_id=:uid AND upgraded"
                    ),
                    {"uid": A},
                )
                == 1
            )
    finally:
        await grants(original)

    rejected = await complete(B)
    revision, item = await entry(OWNER, rejected)
    await review(
        OWNER,
        rejected,
        revision,
        [False] * len(item["checks"]),
        "rejected",
        reason="مدرک ناخوانا",
    )
    async with api.action(B) as action:
        assert action.profile.full_at is None
    cancelled = await save(C, await begin(C), "card", _FILES["card"], 1)
    assert (await cancel(C, cancelled)).state == "cancelled"
    expiring = await save(D, await begin(D), "card", _FILES["card"], 1)

    # پیش از پایان مهلت، مدارک پرونده تایید یا رد شده حفظ می‌شوند.
    await purge(engine)
    assert await files(ready) and await files(rejected) and await files(expiring)
    assert not await files(cancelled)
    async with engine.begin() as db:
        await db.execute(
            text("""
            UPDATE shop.identity_cases SET expires_at=now()-interval '1 second'
            WHERE id IN (:a,:b,:d)
        """),
            {"a": ready.id, "b": rejected.id, "d": expiring.id},
        )
    await purge(engine)
    for record in (ready, rejected, expiring):
        assert not await files(record)
    async with engine.connect() as db:
        rows = await db.execute(
            text("""
            SELECT user_id,state FROM shop.identity_cases
            WHERE id IN (:a,:b,:d) AND purged_at IS NOT NULL
        """),
            {"a": ready.id, "b": rejected.id, "d": expiring.id},
        )
        assert {r.user_id: r.state for r in rows} == {
            A: "approved",
            B: "rejected",
            D: "expired",
        }
    async with api.action(A) as action:
        assert action.profile.full_at is not None

    # The correction notice was superseded and must never be delivered after approval.
    notifier = AsyncMock(spec=Bot)
    notifier.send_rich_message.return_value.message_id = 1
    while await identity_notice(shop, notifier):
        pass
    assert [call.args[0] for call in notifier.send_rich_message.await_args_list] == [
        A,
        B,
        D,
    ]
    assert not await identity_notice(shop, notifier)
