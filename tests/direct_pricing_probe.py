"""ثبت نسخه، جداسازی دامنه و اعتبار پیشنهاد در PostgreSQL آزمایشی خالی."""

import asyncio
import os
from uuid import uuid4

from sqlalchemy.ext.asyncio import AsyncEngine

from app.config import Settings
from app.fragment_api import Change, commit, report
from app.fragment_policy import DEFAULT_DIRECT, OFF, current, save
from app.shop import ConflictError, Shop


async def exercise(engine: AsyncEngine) -> None:
    owner = 7970001
    shop = Shop(engine, owner, None, "نمونه", "نمونه")
    snapshot = await report(shop, owner)
    assert snapshot["revision"] == "0" and snapshot["completed"] == []

    async def change(section: str, value: dict[str, object]) -> Change:
        nonlocal snapshot
        body = Change.model_validate(
            {
                "action": "configure",
                "section": section,
                "value": value,
                "confirmed": True,
                "reason": "آزمون سیاست",
                "change_id": uuid4(),
                "revision": snapshot["revision"],
                "sales_revision": snapshot["sales_revision"],
            }
        )
        await commit(shop, owner, body)
        snapshot = await report(shop, owner)
        return body

    async def switch(action: str) -> None:
        nonlocal snapshot
        await commit(
            shop,
            owner,
            Change.model_validate(
                {
                    "action": action,
                    "confirmed": True,
                    "reason": "توقف آزمایشی",
                    "revision": snapshot["revision"],
                    "sales_revision": snapshot["sales_revision"],
                }
            ),
        )
        snapshot = await report(shop, owner)

    caps = {
        "auto_nano": 10**9,
        "order_nano": 10**9,
        "minute_nano": 10**10,
        "hour_nano": 10**10,
        "day_nano": 10**10,
    }
    await change("limits", dict(caps))
    assert snapshot["completed"] == ["limits"]
    await change("circuit", {"failures": 2, "window_seconds": 300, "warn_bps": 9000})
    limits = {
        **OFF.model_dump(),
        "enabled": True,
        "min_units": 50,
        "max_units": 5000,
        "max_fee_toman": 3000,
    }
    await change("stars", limits)
    await switch("resume")
    assert snapshot["completed"] == ["limits", "circuit", "stars"]
    async with engine.begin() as db:
        initial = await current(db)
        assert initial.active().direct == DEFAULT_DIRECT
        assert "direct" not in initial.active().model_fields_set
    values = DEFAULT_DIRECT.model_dump()
    values["stars"]["buffer_bps"] = 0
    values.update(refresh_minutes=17, low_nano=9007199254740993, reserve_nano=1)
    first = await change("direct", values)
    history = snapshot["history"]
    assert isinstance(history, list)
    assert history[0]["section"] == "direct" and "direct" in history[0]["completed"]
    assert history[0]["value"]["direct"]["low_nano"] == "9007199254740993"
    assert history[1]["value"]["direct"]["stars"]["buffer_bps"] == "50"
    try:
        await commit(shop, owner, first)
    except ConflictError:
        pass
    else:
        raise AssertionError
    await change("drift", {"drift_bps": 99})
    await change("stars", {**limits, "markup_bps": 500, "quote_seconds": 90})
    async with engine.begin() as db:
        version = await current(db)
        assert version.active().direct.model_dump() == values
        assert (await current(db, sandbox=False)).revision == 0
        assert await version.accepts(db, initial.revision, "stars", customer=True)
        assert not await version.accepts(db, initial.revision, "stars")
    await change("limits", {**caps, "auto_nano": 1})
    await change("limits", dict(caps))
    async with engine.begin() as db:
        before = await current(db)
        assert not await before.accepts(db, initial.revision, "stars", customer=True)
    async with engine.begin() as db:
        await save(db, owner, before, "manual", "آزمون توقف")
    snapshot = await report(shop, owner)
    await switch("resume")
    async with engine.begin() as db:
        active = await current(db)
        assert not await active.accepts(db, before.revision, "stars", customer=True)
    print("direct pricing, owner history, stale revision, pause and limits verified")


async def main() -> None:
    if not __debug__ or os.getenv("SHOP_ENVIRONMENT") != "test":
        raise PermissionError
    engine = Settings().engine()
    try:
        await exercise(engine)
    finally:
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
