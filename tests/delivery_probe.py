"""پایگاه دورریختنی با تصویر و تلگرام ساختگی. بدون ارسال واقعی."""

import asyncio
from itertools import count
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

from aiogram import Bot
from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import SendPhoto
from pydantic import SecretStr
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from app.access import Permission
from app.customers import Customers
from app.notifications import process
from app.private_data import PrivateData
from app.receipt_delivery import process_receipt, send_receipt, sync_one
from app.receipts import Photo
from app.rules import Method, change_policy, load_policy
from app.shop import Shop
from app.wallet import State, discrepancy, invoice, review, submit_receipt

_OWNER, _MANAGER, _USER = 23001, 23002, 97001
_KEY = SecretStr("ab" * 32)
_AMOUNT = 10_000


async def exercise(engine: AsyncEngine) -> None:
    async with engine.begin() as db:
        await db.execute(
            text("UPDATE shop.sales_control SET mode='public',revision=revision+1")
        )
    shop = Shop(engine, _OWNER, _MANAGER, "مالک", "مدیر", production_allowed=True)
    bot = AsyncMock(spec=Bot)
    users = Customers(shop, bot)
    serial = count(1000)
    original = (await shop.snapshot()).policy.grants
    async with engine.begin() as db:
        previous = await load_policy(db)
        await db.execute(
            text("""
            INSERT INTO shop.customers(user_id,phone_digest,phone_encrypted,phone_suffix,verified_at)
            VALUES (:uid,:digest,:encrypted,'7001',clock_timestamp())
        """),
            {
                "uid": _USER,
                "digest": _USER.to_bytes(32),
                "encrypted": PrivateData(_KEY).encrypt(
                    "09000007001", purpose="phone", user_id=_USER
                ),
            },
        )

    async def grants(value: frozenset[Permission]) -> None:
        snap = await shop.snapshot()
        if snap.policy.grants != value:
            await shop.change_grants(_OWNER, snap.revision, value, "synthetic")

    async def create() -> UUID:
        mid = next(serial)
        data = b"\xff\xd8\xffdelivery" + str(mid).encode() + b"\xff\xd9"
        photo = Photo(mid, f"synthetic-{mid}", f"uid-{mid}", data)
        async with users.action(_USER) as action:
            record = await invoice(action, uuid4(), Method.CARD, _AMOUNT)
            assert await submit_receipt(action, record.id, photo, _KEY) == State.REVIEW
        return record.id

    async def decide(key: UUID, revision: int, approve: bool) -> State:
        return await review(
            shop,
            _OWNER,
            _USER,
            key,
            amount=_AMOUNT,
            revision=revision,
            bank_amount=_AMOUNT if approve else None,
            matched=approve,
            resolved=not approve,
            transfer="DELIVERY69001" if approve else None,
            reason="synthetic <notice>",
        )

    async def synchronize() -> None:
        while await sync_one(shop, bot):
            pass

    async def deliver() -> bool:
        return await process_receipt(shop, bot, _KEY)

    async def fake_send(**kwargs: Any) -> SimpleNamespace:
        assert kwargs["protect_content"] and kwargs["photo"].data.startswith(
            b"\xff\xd8\xff"
        )
        return SimpleNamespace(message_id=next(serial))

    bot.send_photo.side_effect = fake_send
    # Drain synthetic jobs from the wallet and provider probes before measuring.
    while await deliver():
        pass
    while await process(shop, bot):
        pass
    bot.reset_mock()
    rules = previous.rules.model_copy(
        update={
            "methods": (Method.CARD,),
            "minimum": 1,
            "maximum": 500_000,
            "notify_reviewers": True,
        }
    )
    changed = await change_policy(shop, _OWNER, previous.revision, rules, "synthetic")
    try:
        await grants(frozenset({Permission.REVIEW_RECEIPT}))
        key = await create()
        assert await deliver()  # expand only
        assert (await asyncio.gather(deliver(), deliver(), deliver())).count(True) == 2
        assert sorted(c.kwargs["chat_id"] for c in bot.send_photo.await_args_list) == [
            _OWNER,
            _MANAGER,
        ]
        for call in bot.send_photo.await_args_list:
            assert (
                str(_USER) in call.kwargs["caption"]
                and str(key) in call.kwargs["caption"]
            )
            buttons = [
                b for line in call.kwargs["reply_markup"].inline_keyboard for b in line
            ]
            assert {b.callback_data for b in buttons} == {
                f"rc:{key.hex}:1:{a}" for a in "ari"
            }
            assert {b.style for b in buttons} >= {"danger", "success"}
        await discrepancy(
            shop,
            _MANAGER,
            _USER,
            key,
            amount=_AMOUNT,
            revision=1,
            reason="verify",
            resolved=False,
        )
        await synchronize()
        edits = {
            c.kwargs["chat_id"]: c.kwargs["reply_markup"]
            for c in bot.edit_message_caption.await_args_list
        }
        assert edits[_MANAGER] is None
        assert edits[_OWNER].inline_keyboard[0][0].callback_data == f"rc:{key.hex}:2:x"
        await discrepancy(
            shop,
            _OWNER,
            _USER,
            key,
            amount=_AMOUNT,
            revision=2,
            reason="resolved",
            resolved=True,
        )
        await synchronize()
        bot.edit_message_caption.reset_mock()

        # A decision commits while another queue copy is in flight. The two
        # existing messages are synchronized before Telegram returns its ID.
        async def delayed(**kwargs: Any) -> SimpleNamespace:
            assert await decide(key, 3, True) == State.SETTLED
            await synchronize()
            return await fake_send(**kwargs)

        bot.send_photo.side_effect = delayed
        await send_receipt(shop, bot, _OWNER, key, _KEY)
        assert bot.edit_message_caption.await_count == 3
        for call in bot.edit_message_caption.await_args_list:
            assert call.kwargs["reply_markup"] is None
        async with engine.connect() as db:
            assert (
                await db.scalar(
                    text("""
                SELECT count(*) FROM shop.receipt_messages WHERE deposit_id=:key AND revision=4
            """),
                    {"key": key},
                )
                == 3
            )
        assert (await asyncio.gather(process(shop, bot), process(shop, bot))).count(
            True
        ) == 1
        assert str(key) in str(bot.send_rich_message.await_args.args[1])
        assert bot.send_rich_message.await_count == 1

        # Unknown delivery to one reviewer never authorizes a retry. A rejected
        # style for the other is retried in plain format once.
        key = await create()
        bot.reset_mock()

        async def fallback(**kwargs: Any) -> SimpleNamespace:
            if kwargs["chat_id"] == _OWNER:
                raise TimeoutError
            if kwargs["parse_mode"]:
                raise TelegramBadRequest(
                    method=SendPhoto(chat_id=_MANAGER, photo=kwargs["photo"]),
                    message="BUTTON_STYLE_INVALID",
                )
            assert "<code>" not in kwargs["caption"]
            assert all(
                b.style is None
                for line in kwargs["reply_markup"].inline_keyboard
                for b in line
            )
            return await fake_send(**kwargs)

        bot.send_photo.side_effect = fallback
        while await deliver():
            pass
        assert bot.send_photo.await_count == 3
        async with engine.connect() as db:
            result = await db.execute(
                text("""
                SELECT actor_id,state FROM shop.receipt_delivery WHERE deposit_id=:key
            """),
                {"key": key},
            )
            assert dict(result.tuples().all()) == {_OWNER: "unknown", _MANAGER: "sent"}
        assert await decide(key, 1, False) == State.REJECTED
        bot.edit_message_caption.side_effect = TimeoutError
        await synchronize()
        assert bot.edit_message_caption.await_count == 1
        async with engine.begin() as db:
            await db.execute(
                text("""
                UPDATE shop.receipt_messages SET available_at=now() WHERE deposit_id=:key
            """),
                {"key": key},
            )
        bot.edit_message_caption.side_effect = None
        await synchronize()
        assert bot.edit_message_caption.await_count == 2
        assert bot.edit_message_caption.await_args.kwargs["reply_markup"] is None
        assert await process(shop, bot)
        assert "synthetic <notice>" in str(bot.send_rich_message.await_args.args[1])

        # Revoke access between fan-out and dispatch. Old manager copies are
        # removed and neither the worker nor the direct queue can send again.
        key = await create()
        bot.send_photo.side_effect = fake_send
        bot.reset_mock()
        assert await deliver()
        await grants(frozenset())
        await synchronize()
        assert bot.delete_message.await_count == 2
        while await deliver():
            pass
        try:
            await send_receipt(shop, bot, _MANAGER, key, _KEY)
        except PermissionError:
            pass
        else:
            raise AssertionError("Stale reviewer retained access")
        assert bot.send_photo.await_count == 1
        assert bot.send_photo.await_args.kwargs["chat_id"] == _OWNER
        assert await decide(key, 1, False) == State.REJECTED
        await synchronize()
        assert await process(shop, bot)

        # Automatic alerts can be disabled without disabling manual queue access.
        changed = await change_policy(
            shop,
            _OWNER,
            changed.revision,
            rules.model_copy(update={"notify_reviewers": False}),
            "synthetic",
        )
        key = await create()
        assert not await deliver()
        # A format rejection does not authorize sending a plain photo after
        # the reviewer loses permission during the first network call.
        await grants(frozenset({Permission.REVIEW_RECEIPT}))

        async def revoke(**kwargs: Any) -> None:
            assert kwargs["chat_id"] == _MANAGER and kwargs["parse_mode"] == "HTML"
            await grants(frozenset())
            raise TelegramBadRequest(
                method=SendPhoto(chat_id=_MANAGER, photo=kwargs["photo"]),
                message="BUTTON_STYLE_INVALID",
            )

        bot.send_photo.reset_mock()
        bot.send_photo.side_effect = revoke
        try:
            await send_receipt(shop, bot, _MANAGER, key, _KEY)
        except PermissionError:
            pass
        else:
            raise AssertionError("Revoked reviewer received a fallback")
        assert bot.send_photo.await_count == 1
        bot.send_photo.side_effect = fake_send
        await send_receipt(shop, bot, _OWNER, key, _KEY)
        assert await decide(key, 1, False) == State.REJECTED
        await synchronize()
        assert await process(shop, bot)
    finally:
        await grants(original)
        await change_policy(shop, _OWNER, changed.revision, previous.rules, "restore")

    async with engine.begin() as db:
        await db.execute(
            text("UPDATE shop.sales_control SET mode='test',revision=revision+1")
        )
