"""Only on an isolated newly migrated database. No external calls."""

import asyncio

from pydantic import SecretStr
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from app.config import Settings
from app.ops_private import Command, execute
from app.shop import ConflictError


async def exercise(engine: AsyncEngine) -> None:
    settings = Settings().model_copy(
        update={
            "owner_id": 3091,
            "data_key": SecretStr("d" * 64),
            "panel_origin": "http://127.0.0.1:8765",
        }
    )
    assert settings.environment == "test"
    shop = settings.shop(engine)
    assert shop is not None
    for field, token in (
        ("api_key", "sk_test_demo"),
        ("webhook_secret", "whsec_demo"),
        ("return_secret", "rds_demo"),
    ):
        selector = {"service": "gateway", "field": field, "environment": "sandbox"}
        current = await execute(
            settings, shop, Command.model_validate({**selector, "action": "status"})
        )
        assert not current["configured"]
        assert isinstance(current["revision"], int)
        command = Command.model_validate(
            {
                **selector,
                "action": "replace",
                "confirmed": True,
                "value": token,
                "revision": current["revision"],
            }
        )
        results = await asyncio.gather(
            execute(settings, shop, command),
            execute(settings, shop, command),
            return_exceptions=True,
        )
        assert sum(isinstance(x, ConflictError) for x in results) == 1
        rev = current["revision"] + 1
        assert {"revision": rev, "enabled": False, "configured": True} in results
        second = await execute(
            settings,
            shop,
            command.model_copy(
                update={"revision": rev, "value": SecretStr(token + "_second")}
            ),
        )
        assert second == {"configured": True, "revision": rev + 1, "enabled": False}
        revoked = await execute(
            settings,
            shop,
            Command.model_validate(
                {**selector, "revision": rev + 1, "confirmed": True, "action": "revoke"}
            ),
        )
        assert revoked == {"configured": False, "revision": rev + 2, "enabled": False}
        async with engine.connect() as db:
            history = await db.scalar(
                text("SELECT jsonb_agg(to_jsonb(c))::text FROM shop.provider_changes c")
            )
            assert token not in history
