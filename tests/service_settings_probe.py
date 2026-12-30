"""رقابت ویرایش و گردش کلید ساختگی روی پایگاه موقت Compose."""

import asyncio
import secrets

from pydantic import SecretStr
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from app.private_data import PrivateData
from app.service_settings import (
    Versioned,
    _write_settings,
    change_settings,
    settings_for,
    settings_history,
)
from app.shop import ConflictError, Shop


async def exercise(engine: AsyncEngine) -> None:
    owner = 919591
    shop = Shop(engine, owner, None, "مالک", "مدیر", trial_owner_id=owner)
    first = await settings_for(shop, owner, "stars")
    assert not first.has_key
    other = await settings_for(shop, owner, "gift")
    key = SecretStr("trial_" + secrets.token_hex(16))
    data = SecretStr(secrets.token_hex(32))

    async def write() -> Versioned:
        return await _write_settings(
            shop,
            owner,
            "stars",
            first.revision,
            first.value,
            "آزمون تعویض کلید",
            confirmed=True,
            api_key=key,
            data_key=data,
        )

    results = await asyncio.gather(write(), write(), return_exceptions=True)
    assert sum(isinstance(r, ConflictError) for r in results) == 1
    second = next(r for r in results if isinstance(r, Versioned))
    assert second.revision == first.revision + 1 and second.has_key
    updated = second.value.model_copy(update={"enabled": not second.value.enabled})
    third = await change_settings(
        shop,
        owner,
        "stars",
        second.revision,
        updated,
        "تغییر وضعیت",
        confirmed=True,
        data_key=data,
    )
    async with engine.connect() as db:
        rows = (
            await db.execute(
                text("""
                SELECT revision, encrypted_key, value, reason
                FROM shop.service_settings WHERE service='stars' AND revision>:previous
                ORDER BY revision
            """),
                {"previous": first.revision},
            )
        ).all()
    assert len(rows) == 2 and rows[0].encrypted_key != rows[1].encrypted_key
    for row in rows:
        assert key.get_secret_value() not in str(row)
        assert (
            PrivateData(data).decrypt(
                row.encrypted_key,
                purpose=f"service:stars:{updated.provider}:{row.revision}",
                user_id=owner,
            )
            == key.get_secret_value()
        )
    switched = third.value.model_copy(
        update={
            "provider": "trial-b" if third.value.provider == "trial-a" else "trial-a",
            "min_units": 50,
            "max_units": 100,
        }
    )
    fourth = await change_settings(
        shop, owner, "stars", third.revision, switched, "تغییر اتصال", confirmed=True
    )
    assert not fourth.has_key
    restored = await change_settings(
        shop, owner, "stars", fourth.revision, first.value, "بازگشت", confirmed=True
    )
    assert restored == await settings_for(shop, owner, "stars")
    assert other == await settings_for(shop, owner, "gift")
    history = await settings_history(shop, owner, "stars", size=4)
    assert [row.settings for row in history] == [restored, fourth, third, second]
    assert key.get_secret_value() not in repr(history)
