import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from redis.asyncio import Redis
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine
from starlette.middleware.base import RequestResponseEndpoint
from starlette.responses import Response

from app.config import Settings

logger = logging.getLogger("uvicorn.error")


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    settings = Settings()
    engine = settings.engine()
    try:
        async with Redis(
            host="redis",
            password=settings.redis_password.get_secret_value(),
            max_connections=5,
            socket_timeout=settings.timeout,
        ) as cache:
            app.state.engine = engine
            app.state.cache = cache
            app.state.timeout = settings.timeout
            logger.info("startup environment=%s", settings.environment)
            yield
    finally:
        await engine.dispose()


app = FastAPI(lifespan=lifespan, openapi_url=None)


@app.middleware("http")
async def handle_errors(
    request: Request, call_next: RequestResponseEndpoint
) -> Response:
    try:
        return await call_next(request)
    except Exception as exc:  # noqa: BLE001 - مرز ثبت امن خطا
        logger.error("request_failed type=%s", type(exc).__name__)
        return JSONResponse({"status": "error"}, status_code=500)


@app.get("/live")
async def live() -> dict[str, str]:
    return {"status": "ok"}


async def check_database(engine: AsyncEngine) -> bool:
    async with engine.connect() as conn:
        return bool(
            await conn.scalar(text("SELECT version_num FROM alembic_version")) == "0001"
        )


@app.get("/ready")
async def ready(request: Request) -> JSONResponse:
    state = request.app.state
    try:
        async with asyncio.timeout(state.timeout):
            cache, database = await asyncio.gather(
                state.cache.ping(), check_database(state.engine), return_exceptions=True
            )
    except TimeoutError:
        logger.warning("readiness_timeout")
    else:
        if database is True and cache is True:
            return JSONResponse({"status": "ready"})
        logger.warning(
            "readiness_failed postgres=%s redis=%s", database is True, cache is True
        )
    return JSONResponse({"status": "unavailable"}, status_code=503)
