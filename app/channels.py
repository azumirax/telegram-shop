"""Live channel checks run in the bot. The web process never receives its token."""

import asyncio
import secrets
from typing import Literal

from aiogram import Bot
from aiogram.exceptions import (
    TelegramAPIError,
    TelegramBadRequest,
    TelegramForbiddenError,
)
from pydantic import BaseModel, Field, ValidationError
from redis.asyncio import Redis
from redis.exceptions import RedisError

from app.rules import Channel

_REQUEST = "shop:channel-check"
_ADMIN = {"creator", "administrator"}
Reason = Literal["admin", "invalid", "link", "private", "down"]


class Check(BaseModel):
    nonce: str = Field(pattern="^[0-9a-f]{32}$")
    channels: tuple[Channel, ...] = Field(min_length=1, max_length=10)


class Result(BaseModel):
    index: int = Field(ge=1, le=10, strict=True)
    error: Reason | None


class ChannelError(ValueError):
    def __init__(self, index: int, reason: Reason):
        self.index, self.reason = index, reason
        super().__init__("Channel verification failed")


async def is_admin(bot: Bot, chat: int, uid: int) -> bool:
    member = await bot.get_chat_member(chat, uid, request_timeout=4)
    return member.user.id == uid and member.status in _ADMIN


async def _inspect(bot: Bot, channel: Channel, uid: int) -> Reason | None:
    try:
        chat = await bot.get_chat(channel.chat_id, request_timeout=4)
        if chat.type != "channel" or chat.id != channel.chat_id:
            return "invalid"
        try:
            if not await is_admin(bot, chat.id, uid):
                return "admin"
        except TelegramBadRequest:
            return "admin"
        link = channel.url.removeprefix("https://t.me/")
        if link.startswith("+"):
            # Telegram exposes only the primary invite for this bot. Never
            # create/revoke invites or dereference a submitted URL to test it.
            return None if chat.invite_link == channel.url else "private"
        if not chat.username or chat.username.lower() != link.lower():
            return "link"
        return None
    except TelegramForbiddenError:
        return "admin"
    except TelegramBadRequest:
        return "invalid"
    except (TelegramAPIError, OSError, ValidationError):
        return "down"


async def inspect_channels(bot: Bot, channels: tuple[Channel, ...]) -> Result:
    active = [(i, c) for i, c in enumerate(channels, 1) if c.active]
    if not active:
        return Result(index=1, error=None)
    try:
        async with asyncio.timeout(11):
            me = await bot.get_me(request_timeout=4)
            if not me.is_bot or me.id != bot.id:
                return Result(index=active[0][0], error="down")
            errors = await asyncio.gather(*(_inspect(bot, c, me.id) for _, c in active))
    except (TelegramAPIError, OSError, ValidationError):
        return Result(index=active[0][0], error="down")
    for (i, _), error in zip(active, errors, strict=True):
        if error:
            return Result(index=i, error=error)
    return Result(index=active[0][0], error=None)


async def request_check(cache: Redis, channels: tuple[Channel, ...]) -> None:
    """No keys, durable jobs or cached success. One bot must answer this request."""
    first = next((i for i, c in enumerate(channels, 1) if c.active), None)
    if first is None:
        return
    check = Check(nonce=secrets.token_hex(16), channels=channels)
    reply = _REQUEST + ":" + check.nonce
    try:
        async with asyncio.timeout(14), cache.pubsub() as subscription:
            await subscription.subscribe(reply)
            # Wait for the Redis subscription acknowledgment on this connection.
            ack = await subscription.get_message(timeout=2)
            if not ack or ack["type"] != "subscribe":
                raise ChannelError(first, "down")
            if await cache.publish(_REQUEST, check.model_dump_json()) != 1:
                raise ChannelError(first, "down")
            while True:
                message = await subscription.get_message(timeout=1)
                if message and message["type"] == "message":
                    result = Result.model_validate_json(message["data"])
                    if result.error:
                        raise ChannelError(result.index, result.error)
                    return
    except (OSError, RedisError, ValidationError):
        raise ChannelError(first, "down") from None


async def serve_checks(cache: Redis, bot: Bot) -> None:
    """A lost subscription must neither stop polling nor allow an unchecked save."""
    while True:
        try:
            async with cache.pubsub() as subscription:
                await subscription.subscribe(_REQUEST)
                while True:
                    message = await subscription.get_message(timeout=1)
                    if not message or message["type"] != "message":
                        continue
                    try:
                        check = Check.model_validate_json(message["data"])
                    except ValidationError:
                        continue
                    result = await inspect_channels(bot, check.channels)
                    await cache.publish(
                        _REQUEST + ":" + check.nonce, result.model_dump_json()
                    )
        except (OSError, RedisError):
            await asyncio.sleep(1)
