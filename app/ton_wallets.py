"""قفل تعویض، تثبیت نشانی فاکتور و پیگیری جداگانه مقصدهای قبلی."""

import asyncio
from collections.abc import Awaitable, Callable

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from app.customers import CustomerAction
from app.shop import ConflictError, Shop
from app.ton_deposits import (
    Cursor,
    Incoming,
    Invoice,
    TestWallet,
    _account,
    checkpoint,
    replay,
)
from app.ton_runtime import DEPOSIT_WALLET


async def lock_wallets(db: AsyncConnection, *, write: bool = False) -> None:
    await db.execute(
        text(
            "SELECT pg_advisory_xact_lock(hashtext('shop.ton_wallets'),1)"
            if write
            else "SELECT pg_advisory_xact_lock_shared(hashtext('shop.ton_wallets'),1)"
        )
    )


async def receivers(db: AsyncConnection, original: TestWallet) -> list[TestWallet]:
    """Active first. Reusing a historical address reuses its cursor."""
    rows = await db.execute(
        text("""
        SELECT w.id,w.address,w.account FROM shop.ton_wallets w
        LEFT JOIN shop.ton_wallet_changes c ON c.wallet=w.id WHERE w.role='receive'
        GROUP BY w.id ORDER BY max(c.revision) DESC NULLS LAST
    """)
    )
    items = []
    for r in rows:
        if _account(r.address) != r.account:
            raise ConflictError
        items.append(TestWallet(id=r.id, address=r.address))
    if not items:
        return [original]
    if original not in items:
        raise ConflictError
    return items


async def validate_legacy(
    db: AsyncConnection, actor: int, original: TestWallet
) -> None:
    if await db.scalar(
        text("""
        SELECT EXISTS(SELECT FROM shop.ton_invoices i
        LEFT JOIN shop.ton_wallets w ON w.id=i.wallet AND w.role='receive'
        WHERE i.sandbox AND i.user_id=:actor AND
          (CASE WHEN i.wallet=:id THEN i.account<>:account
                ELSE w.id IS NULL OR i.account<>w.account END))
    """),
        {"actor": actor, "id": original.id, "account": _account(original.address)},
    ):
        raise ConflictError


async def destination_for(action: CustomerAction, original: TestWallet) -> TestWallet:
    if not action.profile.trial or original.id != DEPOSIT_WALLET:
        raise PermissionError
    await lock_wallets(action.db)
    await validate_legacy(action.db, action.profile.user_id, original)
    return (await receivers(action.db, original))[0]


async def require_current(action: CustomerAction, destination: TestWallet) -> None:
    """Covers non-bot callers too. Never issue against a stale wallet snapshot."""
    db = action.db
    await lock_wallets(db)
    active = (
        await db.execute(
            text("""
        SELECT w.id,w.address,o.failed,o.checked_at>=clock_timestamp()-interval '5 minutes' AS recent
        FROM shop.ton_wallet_changes c JOIN shop.ton_wallets w ON w.id=c.wallet
        LEFT JOIN shop.ton_observations o ON o.wallet=w.id
        WHERE w.role='receive' ORDER BY c.revision DESC LIMIT 1
    """)
        )
    ).one_or_none()
    if active is not None:
        if (
            (active.id, active.address) != (destination.id, destination.address)
            or active.failed
            or not active.recent
        ):
            raise ConflictError
    elif destination.id == DEPOSIT_WALLET:
        await validate_legacy(db, action.profile.user_id, destination)


async def invoice_address(
    action: CustomerAction, record: Invoice, original: TestWallet
) -> str:
    if not action.profile.trial or action.profile.user_id != record.user_id:
        raise PermissionError
    address = await action.db.scalar(
        text("SELECT address FROM shop.ton_wallets WHERE id=:id AND role='receive'"),
        {"id": record.wallet},
    )
    if address is None and record.wallet == original.id:
        address = original.address
    if not isinstance(address, str) or _account(address) != record.account:
        raise PermissionError
    return address


Reader = Callable[[TestWallet, Cursor], Awaitable[list[Incoming]]]


async def observe(shop: Shop, original: TestWallet, reader: Reader) -> None:
    """One bounded pass supplied by the isolated reader, never called by Telegram."""
    if not shop.trial_owner_id or original.id != DEPOSIT_WALLET:
        raise PermissionError
    async with shop.engine.connect() as db:
        targets = await receivers(db, original)
    failed = False
    for target in targets:
        async with shop.engine.connect() as db:
            started = await db.scalar(text("SELECT clock_timestamp()"))
        error = False
        try:
            async with asyncio.timeout(20):
                rows = await reader(target, await checkpoint(shop, target))
            if any(_account(r.destination) != _account(target.address) for r in rows):
                raise ConflictError
            await replay(shop, target, rows)
        except (ValueError, OSError, ConflictError):
            failed = error = True
        async with shop.engine.begin() as db:
            await db.execute(
                text("""
                INSERT INTO shop.ton_observations(wallet,checked_at,failed)
                SELECT id,:stamp,:failed FROM shop.ton_wallets WHERE id=:id
                ON CONFLICT(wallet) DO UPDATE SET checked_at=EXCLUDED.checked_at,failed=EXCLUDED.failed
                WHERE shop.ton_observations.checked_at<EXCLUDED.checked_at
            """),
                {"id": target.id, "stamp": started, "failed": error},
            )
    if failed:
        raise ConflictError
