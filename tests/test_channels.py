import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram import Bot
from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import GetChatMember
from redis.asyncio import Redis

from app.channels import ChannelError, inspect_channels, request_check
from app.customers import MembershipRequired, verify_channels
from app.rules import Channel

PUBLIC = Channel(chat_id=-110, title="اول", url="https://t.me/FiRsT_example")
PRIVATE = Channel(chat_id=-220, title="دوم", url="https://t.me/+test12345678")
OFF = PUBLIC.model_copy(update={"active": False, "chat_id": -330})


def telegram(role: str = "administrator") -> AsyncMock:
    bot = AsyncMock(spec=Bot)
    bot.id = 500
    bot.get_me.return_value = SimpleNamespace(id=500, is_bot=True)
    bot.get_chat.side_effect = lambda chat, request_timeout: SimpleNamespace(
        type="channel", id=chat, username="first_example", invite_link=PRIVATE.url
    )
    bot.get_chat_member.return_value = SimpleNamespace(
        user=SimpleNamespace(id=500), status=role
    )
    return bot


@pytest.mark.parametrize(
    "role", ["administrator", "creator", "member", "left", "kicked", "restricted"]
)
def test_both_channel_links_require_the_bot_itself_to_administer(role: str) -> None:
    bot = telegram(role)
    result = asyncio.run(inspect_channels(bot, (OFF, PUBLIC, PRIVATE)))
    assert result.error == (None if role in {"administrator", "creator"} else "admin")
    assert result.index == 2
    bot.get_me.assert_awaited_once()
    assert [c.args for c in bot.get_chat_member.await_args_list] == [
        (-110, 500),
        (-220, 500),
    ]
    bot.get_chat_member.return_value.user.id = 600
    assert asyncio.run(inspect_channels(bot, (PUBLIC,))).error == "admin"
    bot.get_me.return_value.id = 600
    assert asyncio.run(inspect_channels(bot, (PUBLIC,))).error == "down"


def test_wrong_destination_or_telegram_error_does_not_validate() -> None:
    bot = telegram()
    wrong = PRIVATE.model_copy(update={"url": "https://t.me/+test12345677"})
    result = asyncio.run(inspect_channels(bot, (PUBLIC, OFF, wrong)))
    assert result.index == 3 and result.error == "private"
    other = PUBLIC.model_copy(update={"url": "https://t.me/other_example"})
    assert asyncio.run(inspect_channels(bot, (other,))).error == "link"
    bot.get_chat.side_effect = None
    for kind, uid in (("supergroup", PUBLIC.chat_id), ("channel", -111)):
        bot.get_chat.return_value = SimpleNamespace(type=kind, id=uid)
        assert asyncio.run(inspect_channels(bot, (PUBLIC,))).error == "invalid"
    bot.get_chat.return_value = SimpleNamespace(type="channel", id=PUBLIC.chat_id)
    bot.get_chat_member.side_effect = TelegramBadRequest(
        method=GetChatMember(chat_id=PUBLIC.chat_id, user_id=500),
        message="member list is inaccessible",
    )
    assert asyncio.run(inspect_channels(bot, (PUBLIC,))).error == "admin"
    bot.get_me.side_effect = TimeoutError
    assert asyncio.run(inspect_channels(bot, (PUBLIC,))).error == "down"


def test_membership_after_leaving_or_bot_demotion_is_not_cached() -> None:
    bot = telegram()
    roles = {
        (-110, 500): "administrator",
        (-220, 500): "creator",
        (-110, 101): "member",
        (-220, 101): "member",
    }

    def member(chat: int, uid: int, request_timeout: int) -> SimpleNamespace:
        return SimpleNamespace(user=SimpleNamespace(id=uid), status=roles[chat, uid])

    bot.get_chat_member.side_effect = member

    async def exercise() -> None:
        channels = (OFF, PUBLIC, PRIVATE)
        await verify_channels(bot, 101, channels)
        roles[-220, 101] = "left"
        with pytest.raises(MembershipRequired) as left:
            await verify_channels(bot, 101, channels)
        assert left.value.missing == (PRIVATE,) and not left.value.unavailable
        roles[-220, 101] = "member"
        await verify_channels(bot, 101, channels)
        roles[-110, 500] = "member"
        with pytest.raises(MembershipRequired) as demoted:
            await verify_channels(bot, 101, channels)
        assert demoted.value.unavailable

    asyncio.run(exercise())


def test_no_reply_or_ambiguous_subscription_means_no_save() -> None:
    cache = AsyncMock(spec=Redis)
    for count in [0, 2]:
        cache.publish = AsyncMock(return_value=count)
        subscription = cache.pubsub.return_value.__aenter__.return_value
        subscription.subscribe = AsyncMock()
        subscription.get_message = AsyncMock(return_value={"type": "subscribe"})
        with pytest.raises(ChannelError) as exc:
            asyncio.run(request_check(cache, (OFF, PUBLIC)))
        assert (exc.value.index, exc.value.reason) == (2, "down")
