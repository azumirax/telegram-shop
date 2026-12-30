"""آزمون حساب مالک روی پایگاه موقت با داده ساختگی و بدون دسترسی شبکه."""

import asyncio
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any, cast
from unittest.mock import AsyncMock
from uuid import uuid4

from aiogram import Bot
from pydantic import SecretStr
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine

from app.config import Settings
from app.customers import TRIAL_LIMIT, Customers
from app.identity import Identity, current, decide, purge, queue
from app.operations import Report, credit_info, current_policy, report
from app.rules import Method, change_policy
from app.shop import Shop
from app.wallet import (
    Deposit,
    LimitExceeded,
    State,
    cancel_invoice,
    invoice,
    manual_credit,
    statement,
)

_OWNER = 98001
_OTHER = 98002


@contextmanager
def _rejects(error: type[Exception]) -> Iterator[None]:
    try:
        yield
    except error:
        return
    raise AssertionError("Expected rejection")


def _shop(
    engine: AsyncEngine, *, owner: int = _OWNER, production: bool = False
) -> Shop:
    settings = Settings.model_validate(
        {
            "environment": "production" if production else "staging",
            "db_password": "synthetic-password" * 2,
            "redis_password": "synthetic-redis" * 2,
            "production_allowed": production,
            "owner_id": owner,
            "trial_owner_id": _OWNER,
        }
    )
    shop = settings.shop(engine)
    assert shop is not None
    return shop


async def exercise(engine: AsyncEngine) -> None:
    shop = _shop(engine)
    api = Customers(shop, AsyncMock(spec=Bot))
    service = Identity(SecretStr("34" * 32), SecretStr("test" * 8))
    old = await current_policy(shop, _OWNER)
    rules = old.rules.model_copy(
        update={
            "methods": (Method.CARD, Method.MANUAL),
            "phone_limit": 40_000,
            "minimum": 1,
            "maximum": 900_000,
        }
    )
    policy = await change_policy(shop, _OWNER, old.revision, rules, "trial probe")
    assert TRIAL_LIMIT == 650_000

    async def page(kind: Report, actor: int = _OWNER) -> dict[str, Any]:
        return cast(dict[str, Any], await report(shop, actor, kind, 1, 5, str(_OWNER)))

    async with api.action(_OWNER) as a:
        assert a.profile.trial and a.profile.eligible and not a.profile.verified_at
        assert a.policy.rules.phone_limit == 40_000
        assert (await statement(a)).remaining == TRIAL_LIMIT
        draft = await service.begin(a)
        files: tuple[tuple[str, bytes | str], ...] = (
            ("card", b"\xff\xd8\xff-card-\xff\xd9"),
            ("pledge", b"\xff\xd8\xff-pledge-\xff\xd9"),
            ("video", b"\x00\x00\x00\x10ftypisom\x00\x00\x00\x00movie"),
            ("pan", "1234" * 3 + "1238"),
        )
        for mid, (kind, body) in enumerate(files, 1):
            draft = await service.save(a, draft.id, draft.revision, kind, body, mid)
        assert draft.state == "draft" and not draft.missing
        with _rejects(PermissionError):
            await service.submit(a, draft.id, draft.revision)

    # No client, reviewer or database state transition may turn the trial into an approval.
    assert not (await queue(shop, _OWNER, q=str(_OWNER)))["items"]
    with _rejects(PermissionError):
        await decide(
            shop,
            _OWNER,
            draft.id,
            draft.revision,
            policy.revision,
            "approved",
            None,
            [True] * 4,
            "trial",
        )
    with _rejects(IntegrityError):
        async with engine.begin() as db:
            await db.execute(
                text("""
                UPDATE shop.identity_cases SET submitted_at=now(),state='pending' WHERE id=:id
            """),
                {"id": draft.id},
            )
    for office, uid in (
        (shop, _OTHER),
        (_shop(engine, owner=_OTHER), _OWNER),
    ):
        async with Customers(office, api.bot).action(uid) as a:
            assert not a.profile.eligible and not a.profile.trial
            assert await current(a) is None
            with _rejects(PermissionError):
                await service.begin(a)
            with _rejects(PermissionError):
                await invoice(a, uuid4(), Method.CARD, 1)

    async with api.action(_OWNER) as a:
        assert await current(a) == draft
        await service.cancel(a, draft.id, draft.revision)
        expired = await service.begin(a)
    async with engine.begin() as db:
        await db.execute(
            text("UPDATE shop.identity_cases SET expires_at=now() WHERE id=:id"),
            {"id": expired.id},
        )
    await purge(engine)

    async def reserve(amount: int) -> Deposit:
        async with api.action(_OWNER) as a:
            return await invoice(a, uuid4(), Method.CARD, amount)

    with _rejects(LimitExceeded):
        await reserve(TRIAL_LIMIT + 1)
    competing = await asyncio.gather(
        reserve(TRIAL_LIMIT), reserve(TRIAL_LIMIT), return_exceptions=True
    )
    assert sum(isinstance(r, LimitExceeded) for r in competing) == 1
    deposit = next(r for r in competing if isinstance(r, Deposit))
    assert deposit.sandbox
    with _rejects(LimitExceeded):
        await reserve(1)
    assert (await page(Report.CUSTOMERS))["items"][0]["remaining"] == 0
    async with api.action(_OWNER) as a:
        assert (await statement(a)).reserved == TRIAL_LIMIT
        await cancel_invoice(a, deposit.id)
    manual = uuid4()
    for _ in range(2):
        assert (
            await manual_credit(
                shop, _OWNER, _OWNER, manual, 50_000, "TRIAL100", "probe"
            )
            == State.SETTLED
        )
    held = await reserve(100_000)
    with _rejects(LimitExceeded):
        await reserve(500_001)
    boundary = await reserve(500_000)
    async with api.action(_OWNER) as a:
        assert (await statement(a)).remaining == 0
        await cancel_invoice(a, boundary.id)
        await cancel_invoice(a, held.id)
        total = await statement(a)
        assert total.matches and total.balance == 50_000 and total.remaining == 600_000
        assert (await statement(a, sandbox=False)).balance == 0
    customer = (await page(Report.CUSTOMERS))["items"][0]
    info = cast(dict[str, Any], (await credit_info(shop, _OWNER, _OWNER))["customer"])
    for item in (customer, info):
        assert (
            item["trial"] and item["balance"] == 50_000 and item["remaining"] == 600_000
        )
        assert item["verified_at"] is item["phone_suffix"] is None
    assert not (await page(Report.JOURNAL))["items"]
    assert (await page(Report.RECONCILIATION))["items"][0]["balance"] == 0
    assert all(
        d["sandbox"] and d["level"] == 1 for d in (await page(Report.DEPOSITS))["items"]
    )
    # تغییر نام محیط هویت صاحب جاری مجوز آزمون را عوض نمی‌کند.
    for office, uid in (
        (_shop(engine, production=True), _OWNER),
        (_shop(engine, owner=_OTHER), _OTHER),
    ):
        async with Customers(office, api.bot).action(uid) as a:
            assert a.profile.trial and not a.profile.verified_at
            assert (await statement(a, sandbox=False)).balance == 0
    with _rejects(PermissionError):
        await manual_credit(
            _shop(engine, owner=_OTHER), _OTHER, _OWNER, uuid4(), 1, "TRIAL104", "trial"
        )
    async with engine.connect() as db:
        assert await db.scalar(
            text("""
            SELECT verified_at IS NULL AND full_at IS NULL AND phone_digest IS NULL
                AND phone_encrypted IS NULL AND phone_suffix IS NULL
                AND NOT EXISTS(SELECT FROM shop.phone_challenges WHERE user_id=:uid)
                AND NOT EXISTS(SELECT FROM shop.level_changes WHERE user_id=:uid)
                AND NOT EXISTS(SELECT FROM shop.journal WHERE user_id=:uid AND NOT sandbox)
                AND NOT EXISTS(SELECT FROM shop.identity_files f JOIN shop.identity_cases c
                    ON f.case_id=c.id WHERE c.user_id=:uid)
                AND NOT EXISTS(SELECT FROM shop.identity_notices n JOIN shop.identity_log l
                    ON n.event_id=l.id JOIN shop.identity_cases c ON c.id=l.case_id WHERE c.user_id=:uid)
            FROM shop.customers WHERE user_id=:uid
        """),
            {"uid": _OWNER},
        )
    await change_policy(shop, _OWNER, policy.revision, old.rules, "restore")
