"""Real panel authorization, Redis messages and PostgreSQL, synthetic Bot API."""

import asyncio
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock
from uuid import uuid4

from aiogram import Bot
from httpx import ASGITransport, AsyncClient
from redis.asyncio import Redis
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from app.auth import Account, Auth
from app.channels import _REQUEST, serve_checks
from app.config import Settings
from app.customers import Customers, MembershipRequired
from app.main import app
from app.passwords import hash_password
from app.shop import Shop


async def exercise(engine: AsyncEngine) -> None:
    config = Settings()
    assert config.environment == "test" and not config.production_allowed
    owner, manager, customer = 83101, 83102, 83103
    origin = "https://shop.example"
    password = uuid4().hex
    digest = hash_password(password)
    accounts = (Account(owner, "owner", digest), Account(manager, "manager", digest))
    shop = Shop(engine, owner, manager, "مالک", "مدیر")
    first = {
        "chat_id": -10011,
        "url": "https://t.me/first_test",
        "title": "اول",
        "active": True,
    }
    second = {
        "chat_id": -10022,
        "url": "https://t.me/second_test",
        "title": "دوم",
        "active": True,
    }
    roles = {
        (-10011, 500): "administrator",
        (-10022, 500): "member",
        (-10011, customer): "member",
        (-10022, customer): "member",
    }
    bot = AsyncMock(spec=Bot)
    bot.id = 500
    bot.get_me.return_value = SimpleNamespace(id=500, is_bot=True)
    bot.get_chat.side_effect = lambda cid, request_timeout: SimpleNamespace(
        id=cid,
        type="channel",
        username="first_test" if cid == -10011 else "second_test",
    )
    bot.get_chat_member.side_effect = lambda cid, uid, request_timeout: SimpleNamespace(
        user=SimpleNamespace(id=uid), status=roles[cid, uid]
    )
    users = Customers(shop, bot)
    async with (
        Redis(
            host="redis", password=config.redis_password.get_secret_value(), db=13
        ) as cache,
        AsyncClient(
            transport=ASGITransport(app=app),
            base_url=origin,
            headers={"origin": origin},
        ) as client,
    ):
        app.state.shop, app.state.cache, app.state.bot_url = shop, cache, ""
        app.state.auth = Auth(cache, accounts, origin)

        async def login(name: str) -> None:
            client.cookies.clear()
            result = await client.post(
                "/api/login", json={"username": name, "password": password}
            )
            assert result.status_code == 200
            client.headers["x-csrf-token"] = result.json()["csrf"]

        async def read() -> dict[str, Any]:
            result = await client.get("/api/rules")
            assert result.status_code == 200
            return dict(result.json())

        async def save(
            policy: dict[str, Any],
            channels: list[dict[str, Any]],
            status: int,
            detail: str = "",
        ) -> None:
            rules = {**policy["rules"], "channels": channels}
            response = await client.post(
                "/api/rules",
                json={
                    "rules": rules,
                    "reason": "test",
                    "revision": policy["revision"],
                    "confirmed": True,
                },
            )
            assert response.status_code == status
            if detail:
                assert response.json() == {"detail": detail}

        await login("owner")
        prior = await read()
        assert not prior["rules"]["channels"]
        await login("manager")
        await save(prior, [first], 403)
        await login("owner")
        await save(prior, [first], 422, "channel_down_1")
        async with asyncio.TaskGroup() as group:
            task = group.create_task(serve_checks(cache, bot))
            try:
                for _ in range(100):
                    if (await cache.pubsub_numsub(_REQUEST))[0][1]:
                        break
                    await asyncio.sleep(0.02)
                else:
                    raise AssertionError("The bot did not subscribe")
                await save(prior, [first, second], 422, "channel_admin_2")
                assert await read() == prior
                roles[-10022, 500] = "creator"
                await save(
                    prior,
                    [first, {**second, "url": first["url"]}],
                    422,
                    "channel_link_2",
                )
                assert await read() == prior
                await save(prior, [first, second], 200)
                active = await read()
                assert active["revision"] == prior["revision"] + 1
                await save(prior, [], 409)
                async with users.action(customer) as a:
                    assert len(a.policy.rules.channels) == 2
                roles[-10022, customer] = "left"
                try:
                    async with users.action(customer):
                        raise AssertionError("Unexpected access after leaving")
                except MembershipRequired as exc:
                    assert len(exc.missing) == 1 and exc.missing[0].chat_id == -10022
                roles[-10022, customer] = "member"
                async with users.action(customer) as a:
                    assert a.profile.user_id == customer
                bot.get_me.side_effect = TimeoutError
                await save(
                    active, [{**first, "title": "جدید"}, second], 422, "channel_down_1"
                )
                assert await read() == active
            finally:
                task.cancel()
        # Removing an obligation must not depend on an available polling process.
        await save(active, [first], 200)
        await save(await read(), [], 200)
        async with engine.connect() as db:
            history = await db.scalar(
                text(
                    "select jsonb_agg(current_value)::text from shop.rule_changes where actor_id=:id"
                ),
                {"id": owner},
            )
            assert history and "https://t.me/" not in history
