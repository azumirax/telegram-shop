import asyncio
import logging
from urllib.parse import urlsplit

import httpx
from redis.asyncio import Redis

from app.bezanbecard import Contract
from app.bot import run
from app.cards import Card, import_legacy
from app.config import Settings
from app.fragment_provider import build_market
from app.gateway import BezanCard
from app.identity import Identity
from app.phone import PhoneVerification
from app.providers import PanelSms
from app.sales_mode import require_running
from app.ton_simulation import build


async def main() -> None:
    settings = Settings()
    engine = settings.engine()
    try:
        shop = settings.shop(engine)
        token = settings.bot_token.get_secret_value()
        if not token or not shop:
            raise RuntimeError("Missing bot configuration")
        await require_running(shop)
        await import_legacy(
            shop,
            settings.owner_id,
            settings.data_key,
            Card(settings.card_number, settings.card_holder, settings.phone_secret),
        )
        origin = settings.panel_origin
        panel_url = origin + "/admin/" if urlsplit(origin).scheme == "https" else ""
        async with (
            Redis(
                host="redis",
                password=settings.redis_password.get_secret_value(),
                max_connections=5,
                socket_timeout=settings.timeout,
            ) as cache,
            httpx.AsyncClient(trust_env=False) as client,
        ):
            gateway = (
                BezanCard(
                    engine,
                    settings.data_key,
                    origin,
                    Contract(client),
                    owner_id=settings.owner_id,
                    shop=shop,
                    trial_owner_id=shop.trial_owner_id,
                    production_allowed=settings.production_allowed,
                )
                if settings.data_key.get_secret_value()
                else None
            )
            identity = None
            if (
                settings.data_key.get_secret_value()
                and settings.phone_secret.get_secret_value()
            ):
                identity = Identity(settings.data_key, settings.phone_secret)
            phone = None
            if (
                settings.phone_secret.get_secret_value()
                and settings.data_key.get_secret_value()
            ):
                phone = PhoneVerification(
                    engine,
                    settings.phone_secret,
                    PanelSms(engine, settings.data_key, client),
                    settings.data_key,
                )
            await run(
                shop,
                cache,
                token,
                panel_url,
                phone=phone,
                gateway=gateway,
                data_key=settings.data_key,
                identity=identity,
                ton=build(settings, shop),
                market=build_market(shop, settings.data_key, sandbox=True)
                if settings.data_key.get_secret_value()
                else None,
                live_market=build_market(shop, settings.data_key, sandbox=False)
                if settings.production_allowed and settings.data_key.get_secret_value()
                else None,
            )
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
