"""عضویت در هر اقدام به صورت زنده بررسی می‌شود."""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING
from uuid import UUID

from pydantic import ValidationError
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from app.access import _validate_user_id
from app.rules import Channel, Policy, load_policy
from app.sales_mode import Scope, control
from app.shop import ConflictError, Shop

if TYPE_CHECKING:
    from aiogram import Bot

TRIAL_LIMIT = 650_000


class MembershipRequired(PermissionError):
    def __init__(self, missing: tuple[Channel, ...], *, unavailable: bool):
        self.missing = missing
        self.unavailable = unavailable
        super().__init__("Membership not confirmed")


async def verify_channels(
    bot: "Bot", user_id: int, channels: tuple[Channel, ...]
) -> None:
    # The isolated market and signer use CustomerAction without a bot.
    from aiogram.exceptions import TelegramAPIError
    from aiogram.types import ChatMemberRestricted

    from app.channels import is_admin

    _validate_user_id(user_id)
    active = tuple(c for c in channels if c.active)

    async def check(channel: Channel) -> bool | None:
        try:
            if not await is_admin(bot, channel.chat_id, bot.id):
                return None
            member = await bot.get_chat_member(
                channel.chat_id, user_id, request_timeout=5
            )
        except (TelegramAPIError, OSError, ValidationError):
            return None
        eligible = member.status in {"member", "administrator", "creator"} or (
            isinstance(member, ChatMemberRestricted) and member.is_member
        )
        return member.user.id == user_id and eligible

    if active:
        results = await asyncio.gather(*(check(c) for c in active))
        if None in results:
            raise MembershipRequired(active, unavailable=True)
        missing = tuple(
            c for c, joined in zip(active, results, strict=True) if not joined
        )
        if missing:
            raise MembershipRequired(missing, unavailable=False)


@dataclass(frozen=True)
class Profile:
    user_id: int
    created_at: datetime
    phone_suffix: str | None
    verified_at: datetime | None
    full_at: datetime | None
    trial: bool = False

    @property
    def eligible(self) -> bool:
        return self.trial or self.verified_at is not None


async def locked_profile(
    db: AsyncConnection, user_id: int, *, trial_owner_id: int = 0
) -> Profile:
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
    # A trial never impersonates a phone verification or replaces an existing one.
    trial = user_id == trial_owner_id
    return Profile(**profile, trial=trial)


@dataclass(frozen=True)
class Confirmation:
    """زمان سمت سرور برای همان دکمهٔ معتبر، فقط در طول پردازش یک درخواست."""

    order_id: UUID
    received_at: datetime


@dataclass(frozen=True)
class CustomerAction:
    db: AsyncConnection
    profile: Profile
    policy: Policy
    scope: Scope | None = None
    confirmation: Confirmation | None = None


class Customers:
    def __init__(
        self, shop: Shop, bot: "Bot", *, confirmation: Confirmation | None = None
    ) -> None:
        self.shop = shop
        self.bot = bot
        self.confirmation = confirmation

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
            scope = (await control(db)).scope(self.shop, user_id)
            profile = await locked_profile(
                db, user_id, trial_owner_id=user_id if scope.sandbox else 0
            )
            yield CustomerAction(db, profile, policy, scope, self.confirmation)
