"""آزمون مقصد نسخه‌دار روی داده موقت، بدون ارسال پیام یا انتقال وجه."""

import asyncio
from unittest.mock import AsyncMock
from uuid import uuid4

from aiogram import Bot
from pydantic import SecretStr
from sqlalchemy.ext.asyncio import AsyncEngine

from app.cards import Card, CardChange, destination, import_legacy, settings
from app.customers import Customers
from app.rules import Method, change_policy, load_policy
from app.shop import ConflictError, Shop
from app.wallet import cancel_invoice, get_deposit, invoice, statement


async def exercise(engine: AsyncEngine) -> None:
    owner = 99001
    shop = Shop(engine, owner, 99002, "مالک", "مدیر", trial_owner_id=owner)
    api = Customers(shop, AsyncMock(spec=Bot))
    key = SecretStr("23" * 32)
    old = Card(SecretStr("4242" * 4), SecretStr("کارت قدیم"), SecretStr("test" * 8))
    async with engine.connect() as db:
        current = await load_policy(db)
    legacy = current.rules.model_copy(
        update={"minimum": 1, "maximum": 500_000, "methods": (Method.CARD,)}
    )
    enabled_old = await change_policy(shop, owner, current.revision, legacy, "legacy")
    incomplete = await settings(shop, owner, key)
    assert not incomplete["configured"] and not incomplete["enabled"]
    await change_policy(shop, owner, enabled_old.revision, current.rules, "restore")
    await asyncio.gather(*(import_legacy(shop, owner, key, old) for _ in range(2)))
    try:
        await settings(shop, 99002, key)
    except PermissionError:
        pass
    else:
        raise AssertionError("Manager read private settings")
    first = await settings(shop, owner, key)
    assert first["revision"] == 1 and not first["enabled"]
    setup = CardChange(
        revision=1,
        rules_revision=first["rules_revision"],
        enabled=True,
        minimum=1000,
        maximum=500_000,
        reason=SecretStr("شروع آزمایش"),
    )
    enabled = await settings(shop, owner, key, setup)
    async with api.action(owner) as a:
        assert (await destination(a.db, key)).fingerprint == old.fingerprint
        pending = await invoice(
            a, uuid4(), Method.CARD, 100_000, destination=old.fingerprint
        )
        assert pending.sandbox
    update = setup.model_copy(
        update={
            "revision": 2,
            "rules_revision": enabled["rules_revision"],
            "number": SecretStr("۴۱۱۱ ۱۱۱۱ ۱۱۱۱ ۱۱۱۱"),
            "holder": SecretStr("کارت تازه"),
        }
    )
    results = await asyncio.gather(
        *(settings(shop, owner, key, update) for _ in range(2)), return_exceptions=True
    )
    assert sum(isinstance(r, ConflictError) for r in results) == 1
    await import_legacy(shop, owner, key, old)
    fresh = await settings(shop, owner, key)
    assert fresh["revision"] == 3 and fresh["masked_number"].endswith("1111")
    assert all(
        v not in str(fresh) for v in ("41111111", "42424242", "کارت تازه", "کارت قدیم")
    )
    disable = setup.model_copy(
        update={
            "enabled": False,
            "revision": 3,
            "rules_revision": fresh["rules_revision"],
        }
    )
    off = await settings(shop, owner, key, disable)
    assert not off["enabled"] and len(off["history"]) == 4
    async with api.action(owner) as a:
        issued = await get_deposit(a, pending.id)
        assert (await destination(a.db, key, issued.destination)).number == old.number
        assert (await destination(a.db, key)).number != old.number
        assert not (await destination(a.db, key, b"x" * 32)).ready
        assert (await statement(a)).reserved == 100_000
        await cancel_invoice(a, pending.id)
        assert (await statement(a)).reserved == 0
