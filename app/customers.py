"""عضویت در هر اقدام به صورت زنده بررسی می‌شود."""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime

from aiogram import Bot
from aiogram.exceptions import TelegramAPIError
from aiogram.types import ChatMemberRestricted
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from app.access import _validate_user_id
from app.rules import Channel, Policy, load_policy
from app.shop import ConflictError, Shop


class MembershipRequired(PermissionError):
    def __init__(self, missing: tuple[Channel, ...], *, unavailable: bool):
        self.missing = missing
        self.unavailable = unavailable
        super().__init__("Membership not confirmed")


async def verify_channels(
    bot: Bot, user_id: int, channels: tuple[Channel, ...]
) -> None:
    _validate_user_id(user_id)
    active = tuple(c for c in channels if c.active)
    missing = []
    for channel in active:
        try:
            member = await bot.get_chat_member(
                channel.chat_id, user_id, request_timeout=5
            )
        except (TelegramAPIError, OSError):
            raise MembershipRequired(active, unavailable=True) from None
        eligible = member.status in {"member", "administrator", "creator"} or (
            isinstance(member, ChatMemberRestricted) and member.is_member
        )
        if member.user.id != user_id or not eligible:
            missing.append(channel)
    if missing:
        raise MembershipRequired(tuple(missing), unavailable=False)


@dataclass(frozen=True)
class Profile:
    user_id: int
    created_at: datetime
    phone_suffix: str | None
    verified_at: datetime | None
    full_at: datetime | None


async def locked_profile(db: AsyncConnection, user_id: int) -> Profile:
    _validate_user_id(user_id)
    profile = (
        (
            await db.execute(
                text("""
        SELECT user_id,created_at,phone_suffix,verified_at,full_at
        FROM shop.customers WHERE user_id=:id FOR UPDATE
    """),
                {"id": user_id},
            )
        )
        .mappings()
        .one_or_none()
    )
    if not profile:
        raise ValueError("Unknown account")
    return Profile(**profile)


@dataclass(frozen=True)
class CustomerAction:
    db: AsyncConnection
    profile: Profile
    policy: Policy


class Customers:
    def __init__(self, shop: Shop, bot: Bot) -> None:
        self.shop = shop
        self.bot = bot

    @asynccontextmanager
    async def action(self, user_id: int) -> AsyncIterator[CustomerAction]:
        async with self.shop.engine.connect() as db:
            policy = await load_policy(db)
        # No network requests while holding a database connection or a row lock.
        try:
            async with asyncio.timeout(12):
                await verify_channels(self.bot, user_id, policy.rules.channels)
        except TimeoutError:
            raise MembershipRequired(policy.rules.channels, unavailable=True) from None
        async with self.shop.engine.begin() as db:
            if (await load_policy(db)).revision != policy.revision:
                raise ConflictError
            await db.execute(
                text("""
                INSERT INTO shop.customers(user_id) VALUES (:id) ON CONFLICT DO NOTHING
            """),
                {"id": user_id},
            )
            yield CustomerAction(db, await locked_profile(db, user_id), policy)
