import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from redis.asyncio import Redis
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncEngine
from starlette.middleware.base import RequestResponseEndpoint
from starlette.responses import Response

from app.auth import Auth
from app.bezanbecard import Contract
from app.config import Settings
from app.finance_api import router as finance_router
from app.fragment_api import router as sales_router
from app.gateway import BezanCard
from app.identity_api import router as identity_router
from app.owner_device import DeviceStore
from app.owner_device import router as device_router
from app.owner_proof import OwnerProof
from app.panel import router
from app.payment_api import router as payment_router
from app.provider_api import router as provider_router
from app.service_api import router as service_router
from app.service_reports import router as service_reports_router
from app.shop import ConflictError
from app.swapwallet import SwapObserver
from app.ton_api import router as ton_router
from app.ton_market import run_display
from app.ton_operations import router as operations_router
from app.ton_risk import router as risk_router
from app.wallet import DuplicateTransfer, LimitExceeded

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
            app.state.ton_observer = SwapObserver()
            app.state.phone_ready = settings.phone_ready == "true"
            app.state.panel_origin = settings.panel_origin
            app.state.ton_trial_receiver = settings.ton_trial_receiver
            app.state.data_key = settings.data_key
            app.state.engine = engine
            app.state.cache = cache
            app.state.timeout = settings.timeout
            app.state.shop = settings.shop(engine)
            if app.state.shop:
                from app.sales_mode import require_running

                await require_running(app.state.shop)
            app.state.production_allowed = settings.production_allowed
            app.state.devices = DeviceStore(settings) if settings.device_store else None
            if app.state.devices:
                app.state.devices.current()
            app.state.auth = Auth(cache, settings.accounts(), settings.panel_origin)
            app.state.owner_proof = OwnerProof(cache, settings)
            app.state.bot_url = (
                f"https://t.me/{settings.bot_username}?start=appearance"
                if settings.bot_username
                else ""
            )
            logger.info("startup environment=%s", settings.environment)
            if not app.state.shop or not settings.data_key.get_secret_value():
                yield
            else:
                async with (
                    httpx.AsyncClient(
                        trust_env=False, follow_redirects=False
                    ) as client,
                    asyncio.TaskGroup() as tasks,
                ):
                    gateway = BezanCard(
                        engine,
                        settings.data_key,
                        settings.panel_origin,
                        Contract(client),
                        owner_id=settings.owner_id,
                        shop=app.state.shop,
                        trial_owner_id=app.state.shop.trial_owner_id
                        if app.state.shop
                        else 0,
                        production_allowed=settings.production_allowed,
                    )
                    display = None
                    if app.state.shop and app.state.shop.trial_owner_id:
                        display = tasks.create_task(
                            run_display(engine, app.state.ton_observer)
                        )
                    worker = tasks.create_task(gateway.run())
                    try:
                        yield
                    finally:
                        worker.cancel()
                        if display:
                            display.cancel()
    finally:
        await engine.dispose()


app = FastAPI(lifespan=lifespan, openapi_url=None)
app.include_router(router)
app.include_router(device_router)
app.include_router(finance_router)
app.include_router(identity_router)
app.include_router(provider_router)
app.include_router(sales_router)
app.include_router(service_router)
app.include_router(service_reports_router)
app.include_router(payment_router)
app.include_router(ton_router)
app.include_router(risk_router)
app.include_router(operations_router)
assets = Path(__file__).resolve().parent.parent / "frontend" / "dist"
if assets.is_dir():
    # Use the compiled panel typography without loading its application or session.
    styles = next((assets / "assets").glob("index-*.css"), None)
    if styles:
        app.state.return_style = "/admin/assets/" + styles.name
    app.mount("/admin", StaticFiles(directory=assets, html=True), name="admin")


@app.exception_handler(RequestValidationError)
async def invalid_input(request: Request, exc: Exception) -> JSONResponse:
    return JSONResponse({"detail": "invalid_input"}, status_code=422)


@app.middleware("http")
async def handle_errors(
    request: Request, call_next: RequestResponseEndpoint
) -> Response:
    try:
        if request.url.path.startswith("/api/") and request.method == "POST":
            length = request.headers.get("content-length", "")
            if not length.isdecimal() or len(length) > 5 or int(length) > 8192:
                return JSONResponse({"detail": "invalid_size"}, status_code=413)
        result = await call_next(request)
    except (ValueError, PermissionError, ConflictError, SQLAlchemyError) as error:
        if isinstance(error, DuplicateTransfer):
            result = JSONResponse({"detail": "duplicate_transfer"}, status_code=409)
        elif isinstance(error, LimitExceeded):
            result = JSONResponse(
                {"detail": "limit_exceeded", "remaining": error.remaining},
                status_code=422,
            )
        elif isinstance(error, ConflictError):
            result = JSONResponse({"detail": "stale"}, status_code=409)
        elif isinstance(error, PermissionError):
            result = JSONResponse({"detail": "forbidden"}, status_code=403)
        elif isinstance(error, ValueError):
            result = JSONResponse({"detail": "invalid_input"}, status_code=422)
        else:
            logger.error("database_unavailable")
            result = JSONResponse({"detail": "unavailable"}, status_code=503)
    except Exception as exc:  # noqa: BLE001 - مرز ثبت امن خطا
        logger.error("request_failed type=%s", type(exc).__name__)
        result = JSONResponse({"status": "error"}, status_code=500)
    result.headers["Cache-Control"] = "no-store"
    result.headers["X-Content-Type-Options"] = "nosniff"
    result.headers["Referrer-Policy"] = "no-referrer"
    result.headers["Content-Security-Policy"] = (
        "default-src 'self'; img-src 'self' blob:; media-src 'self' blob:; frame-ancestors 'none'; object-src 'none'; base-uri 'self'; form-action 'self'"
    )
    return result


@app.get("/live")
async def live() -> dict[str, str]:
    return {"status": "ok"}


async def check_database(engine: AsyncEngine) -> bool:
    async with engine.connect() as conn:
        return bool(
            await conn.scalar(text("SELECT version_num FROM alembic_version")) == "0022"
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
