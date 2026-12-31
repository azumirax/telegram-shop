"""فرمان‌های خصوصی و فرایندهای بدون درگاه عمومی."""

import asyncio
import logging
import os
import sys
import time
from pathlib import Path

from deploy.fragment_live import PREMIUM_REVIEW


def command(args: list[str]) -> str:
    if args == PREMIUM_REVIEW.split():
        return PREMIUM_REVIEW
    if len(args) != 1 or args[0] in ("review-premium3", PREMIUM_REVIEW):
        return ""
    return args[0]


async def run(action: str) -> int:
    if not action:
        print("stopped review_config invalid_arguments", file=sys.stderr)
        return 2
    if action == "health":
        stamp = Path("/tmp/monitor")
        return int(
            not 0 <= time.time() - (await asyncio.to_thread(stamp.stat)).st_mtime < 90
        )
    if action in ("status", "inspect"):
        reader, writer = await asyncio.open_unix_connection("/state/control.sock")
        writer.write(action.encode() + b"\n")
        await writer.drain()
        line = await asyncio.wait_for(
            reader.readline(), 95 if action == "inspect" else 4
        )
        writer.close()
        await writer.wait_closed()
        if action == "inspect":
            import json

            kind, value = json.loads(line)
            if kind != "ok":
                return 1
            print(json.dumps(json.loads(value), allow_nan=False, separators=(",", ":")))
        else:
            print(line.decode().strip())
        return 0
    if action in (
        "inspect-user",
        "login",
        "refresh",
        "review",
        "lookup",
        "review2",
        "lookup2",
        PREMIUM_REVIEW,
        "revoke",
        "check",
    ):
        from deploy.fragment_live.console import client

        return await client(action)
    if action not in ("monitor", "notify"):
        return 2
    from sqlalchemy import URL, text
    from sqlalchemy.ext.asyncio import create_async_engine

    from app.shop import Shop
    from deploy.fragment_live.profile import credential

    owner = int(await asyncio.to_thread(credential, "owner"))
    engine = create_async_engine(
        URL.create(
            "postgresql+asyncpg",
            username=action,
            password=await asyncio.to_thread(credential, "password"),
            host="postgres",
            database="shop",
        ),
        hide_parameters=True,
        pool_pre_ping=True,
        connect_args={"timeout": 5, "command_timeout": 12},
    )
    try:
        shop = Shop(engine, owner, None, "مالک", "همکار", trial_owner_id=owner)
        async with engine.connect() as db:
            if await db.scalar(
                text("SELECT has_table_privilege(current_user,'shop.orders','INSERT')")
            ):
                raise PermissionError
        if action == "monitor":
            from deploy.fragment_live.runtime import monitor

            await monitor(shop)
        else:
            from aiogram import Bot

            from app.ton_notices import deliver_next

            async with Bot(await asyncio.to_thread(credential, "bot")) as bot:
                while True:
                    await deliver_next(shop, bot, "")
                    await asyncio.to_thread(Path("/tmp/monitor").touch)
                    await asyncio.sleep(10)
    finally:
        await engine.dispose()
    return 0


if __name__ == "__main__":
    logging.disable(logging.CRITICAL)
    os.umask(0o077)
    try:
        raise SystemExit(asyncio.run(run(command(sys.argv[1:]))))
    except (KeyboardInterrupt, Exception):  # noqa: BLE001 - خطای فرایند نباید داده خصوصی را افشا کند
        print("stopped", file=sys.stderr)
        raise SystemExit(1) from None
