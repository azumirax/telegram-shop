import asyncio
import logging
from urllib.parse import urlsplit

from redis.asyncio import Redis

from app.bot import run
from app.config import Settings


async def main() -> None:
    settings = Settings()
    engine = settings.engine()
    try:
        shop = settings.shop(engine)
        token = settings.bot_token.get_secret_value()
        if not token or not shop:
            raise RuntimeError("Missing bot configuration")
        origin = settings.panel_origin
        panel_url = origin + "/admin/" if urlsplit(origin).scheme == "https" else ""
        async with Redis(
            host="redis",
            password=settings.redis_password.get_secret_value(),
            max_connections=5,
            socket_timeout=settings.timeout,
        ) as cache:
            await run(shop, cache, token, panel_url)
    finally:
        await engine.dispose()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
    except Exception as error:  # noqa: BLE001 - جلوگیری از افشای توکن در گزارش خطای فرایند
        logging.getLogger(__name__).error("bot_stopped type=%s", type(error).__name__)
        raise SystemExit(1) from None
