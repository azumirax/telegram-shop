"""درخواست محلی محدود به یک همتا و بدون ثبت دادهٔ ورودی یا خطاهای خصوصی."""

import asyncio
import json
import logging
import os
import stat
from collections.abc import Awaitable, Callable
from contextlib import suppress
from pathlib import Path

from pydantic import SecretStr
from sqlalchemy import URL
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import create_async_engine

from app.fragment_provider import APP_UID, peer, request
from app.fragment_source import account_id, decode_response, telegram_user_id
from app.private_data import PrivateData
from app.sales_mode import require_running
from app.shop import Shop

AUTHORITY = "/run/starino-authority/check.sock"
AUTH_UID = 10151
DEVICE = "/run/starino-device/sign.sock"
type Handler = Callable[[dict[str, object]], Awaitable[dict[str, object]]]


def production(role: str) -> tuple[Shop, PrivateData]:
    """اتصال به پایگاه مشتری حتی با فروش بسته، بدون اعطای مجوز مالی."""
    logging.disable(logging.CRITICAL)
    os.umask(0o077)
    environment = os.getenv("SHOP_ENVIRONMENT")
    allowed = os.getenv("SHOP_PRODUCTION_ALLOWED", "false")
    if (
        environment not in ("staging", "production")
        or allowed not in ("false", "true")
        or (allowed == "true" and environment != "production")
        or role not in ("market_broker", "market_authority")
        or os.geteuid() in (0, APP_UID)
        or (os.geteuid() == AUTH_UID) != (role == "market_authority")
    ):
        raise PermissionError
    owner = telegram_user_id(os.environ["SHOP_OWNER_ID"])
    manager = int(os.getenv("SHOP_MANAGER_ID", "0")) or None
    data = PrivateData(SecretStr(os.environ["SHOP_DATA_KEY"]))
    password = os.environ["SHOP_MARKET_DB_PASSWORD"]
    if len(password) < 24:
        raise PermissionError
    engine = create_async_engine(
        URL.create(
            "postgresql+asyncpg",
            username=role,
            password=password,
            host="postgres",
            database="shop",
        ),
        pool_pre_ping=True,
        pool_size=3,
        max_overflow=1,
        hide_parameters=True,
        connect_args={"timeout": 3, "command_timeout": 10},
    )
    return Shop(
        engine, owner, manager, "مالک", "مدیر", production_allowed=allowed == "true"
    ), data


async def purchase_wallet() -> tuple[str, bool]:
    """فقط نشانی عمومی کیف تطبیق‌یافته، از همتای خصوصی کارگزار."""
    result = await request(AUTHORITY, AUTH_UID, {"action": "wallet"}, seconds=12)
    address, enabled = result["address"], result["signing"]
    if (
        result.keys() != {"address", "signing"}
        or type(enabled) is not bool
        or not isinstance(address, str)
        or "0:" + account_id(address)[1:].hex() != address
    ):
        raise PermissionError
    return address, enabled


async def wait_database(shop: Shop) -> None:
    """پس از بوت فقط قطع اتصال پایگاه را دوباره بررسی کن، نه رد قرنطینه را."""
    for remaining in reversed(range(15)):
        try:
            await require_running(shop)
            return
        except PermissionError:
            raise
        except (OSError, DBAPIError):
            if not remaining:
                raise
            await asyncio.sleep(2)


async def reply(
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
    uid: int,
    handler: Handler,
) -> None:
    try:
        if peer(writer) != uid:
            raise PermissionError
        async with asyncio.timeout(3):
            message = decode_response(await reader.readline())
        async with asyncio.timeout(88):
            result = await handler(message)
            writer.write(json.dumps(result, allow_nan=False).encode() + b"\n")
            await writer.drain()
    except Exception:  # noqa: BLE001 - حتی خطای اعتبارسنجی ممکن است حاوی اطلاعات خصوصی باشد.
        return
    finally:
        writer.close()
        with suppress(OSError):
            await writer.wait_closed()


async def serve(path: str, uid: int, handler: Handler) -> None:
    """پوشهٔ اصلی متعلق به خدمت و فقط قابل عبور برای گروه مشتری است."""
    target = Path(path)
    root = await asyncio.to_thread(target.parent.lstat)
    if (
        not stat.S_ISDIR(root.st_mode)
        or root.st_uid != os.geteuid()
        or root.st_gid != uid
        or stat.S_IMODE(root.st_mode) != 0o710
        or uid in (0, root.st_uid)
    ):
        raise PermissionError

    async def process(
        reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        await reply(reader, writer, uid, handler)

    # مالکیت فرایند به کمک قفل پوشه در تمام عمر سوکت انحصاری است.
    import fcntl

    fd = os.open(target.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        server = await asyncio.start_unix_server(process, path, limit=16384, backlog=12)
        async with server:
            await asyncio.to_thread(os.chown, path, -1, uid)
            await asyncio.to_thread(target.chmod, 0o660)
            await server.serve_forever()
    finally:
        os.close(fd)
