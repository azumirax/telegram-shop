"""سایت عمومی فقط خواندنی و کنسول خصوصی روی دو شنونده و فرایند مستقل."""

import json
import logging
import re
import sqlite3
import threading
import time
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from starlette.middleware.base import RequestResponseEndpoint

from . import management, market, pricing, public, quotes
from .errors import Problem
from .storage import transaction

CLOSED = "فعلاً سامانه احراز هویت شماره تلفن فعال نیست."
BLOCKED = frozenset({"ordering", "login"})
ADMIN_ORIGIN = "http://127.0.0.1:4195"
ENAMAD_FILE = "56689577.txt"
Data = dict[str, Any]


class Choice(management.Form):
    product: str
    amount: str | int


def now() -> int:
    return int(time.time())


def protect(app: FastAPI, origin: str, *, private: bool) -> None:
    @app.exception_handler(Problem)
    async def failure(req: Request, exc: Problem) -> JSONResponse:
        return JSONResponse(
            {"error": exc.code, "message": exc.message}, status_code=exc.status
        )

    @app.exception_handler(RequestValidationError)
    async def invalid(req: Request, exc: RequestValidationError) -> JSONResponse:
        return JSONResponse(
            {"error": "input", "message": "اطلاعات واردشده معتبر نیست."},
            status_code=422,
        )

    @app.middleware("http")
    async def boundary(req: Request, call_next: RequestResponseEndpoint) -> Response:
        route = req.url.path
        method = req.method
        # Reject unavailable operations before parsing payloads, cookies or opening the database.
        host = req.headers.get("host", "")
        authority = origin.split("//", 1)[1]
        # A verifier may explicitly include the default HTTPS port in Host.
        verification_request = (
            not private
            and route in ("/", "/" + ENAMAD_FILE)
            and method in ("GET", "HEAD")
            and origin == public.BASE.rstrip("/")
            and host.lower() in (authority, authority + ":443")
        )
        if not verification_request and host != authority:
            return Response(status_code=400)
        if (
            not private
            and route.startswith("/api/")
            and route not in {"/api/catalog", "/api/prices"}
        ):
            return JSONResponse(
                {"error": "login_off", "message": CLOSED},
                status_code=403,
                headers={"Cache-Control": "no-store"},
            )
        if method not in ("GET", "HEAD"):
            if (
                req.headers.get("origin") != origin
                or req.headers.get("x-starino") != "1"
            ):
                return Response(status_code=403)
            length = req.headers.get("content-length", "")
            if (
                not length.isdecimal()
                or len(length) > 8
                or int(length) > (32768 if private else 512)
                or "transfer-encoding" in req.headers
            ):
                return Response(status_code=413)
        response = await call_next(req)
        response.headers.update(
            {
                "Referrer-Policy": "no-referrer",
                "X-Content-Type-Options": "nosniff",
                "X-Frame-Options": "DENY",
                "Content-Security-Policy": "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; img-src 'self' data: blob:; font-src 'self' data:; connect-src 'self'; base-uri 'none'; frame-ancestors 'none'; form-action 'none'",
                "Permissions-Policy": "camera=(), microphone=(), geolocation=()",
                "Cache-Control": "no-store"
                if private or route.startswith("/api/") or route == "/login"
                else "no-cache",
            }
        )
        if private or route.startswith("/api/") or route in ("/login", "/health"):
            response.headers["X-Robots-Tag"] = "noindex, nofollow"
        return response


def _available(db: sqlite3.Connection) -> management.Display:
    _, settings = management.display(db)
    if settings.maintenance:
        raise Problem(503, "maintenance", "فروشگاه در حال به‌روزرسانی است.")
    return settings


def storefront(
    path: Path,
    dist: Path,
    *,
    origin: str = "https://starino.top",
    refresh: bool = True,
    contact: Path | None = None,
) -> FastAPI:
    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        stop = threading.Event()
        thread = threading.Thread(target=market.worker, args=(path, stop), daemon=True)
        if refresh:
            thread.start()
        try:
            yield
        finally:
            if refresh:
                stop.set()
                thread.join(timeout=12)

    html = dist / "index.html"
    raw = html.read_text()
    if CLOSED not in raw or "starino.demo" in raw or "starino-private" in raw:
        raise RuntimeError("خروجی عمومی معتبر نیست.")
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)
    protect(app, origin, private=False)

    @app.get("/health")
    def health() -> Data:
        with transaction(path, write=False) as db:
            return {
                "schema": db.execute("PRAGMA user_version").fetchone()[0],
                "login_enabled": False,
                "ordering_enabled": False,
            }

    @app.get("/share.png")
    def share() -> Response:
        return FileResponse(dist / "share.png", media_type="image/png")

    @app.api_route("/" + ENAMAD_FILE, methods=["GET", "HEAD"], include_in_schema=False)
    def enamad(request: Request) -> Response:
        # A zero-byte verification file has no satisfiable byte ranges.
        response = Response(
            (dist / ENAMAD_FILE).read_bytes(),
            media_type="text/plain",
            headers={"X-Robots-Tag": "noindex", "Accept-Ranges": "none"},
        )
        logging.getLogger("uvicorn.error").info(
            "enamad-file method=%s range=%s status=%d",
            request.method,
            "range" in request.headers,
            response.status_code,
        )
        return response

    @app.get("/api/catalog")
    def catalog() -> Data:
        phone = contact.read_text().strip() if contact and contact.is_file() else ""
        with transaction(path, write=False) as db:
            return {
                "display": _available(db).model_dump(exclude={"maintenance"}),
                **quotes.catalog(db, now()),
                "pages": management.content(db),
                "login_enabled": False,
                "ordering_enabled": False,
                "phone": phone
                if re.fullmatch(r"(?:0|\+98)[1-9][0-9]{9}", phone)
                else None,
            }

    @app.post("/api/prices")
    def price(form: Choice) -> Data:
        amount = pricing.parse_amount(form.product, form.amount)
        with transaction(path, write=False) as db:
            _available(db)
            return {"price": pricing.price(db, form.product, amount, now())["price"]}

    app.include_router(public.router(path, html, live=True))
    return app


def console(
    path: Path, dist: Path, credentials: dict[str, str], *, origin: str = ADMIN_ORIGIN
) -> FastAPI:
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    protect(app, origin, private=True)
    articles = json.loads((dist / "pages.json").read_text())
    defaults = {
        k: {"version": 0, "article": {f: a[f] for f in ("title", "intro", "sections")}}
        for k, a in articles.items()
        if "sections" in a
    }

    def connection(req: Request) -> Iterator[sqlite3.Connection]:
        with transaction(
            path, write=req.method != "GET" or req.url.path.endswith("/receipt")
        ) as db:
            yield db

    @app.get("/")
    def index() -> Response:
        return FileResponse(
            dist / "console.html", media_type="text/html; charset=utf-8"
        )

    @app.get("/font.woff2")
    def font() -> Response:
        return FileResponse(dist / "font.woff2", media_type="font/woff2")

    app.include_router(
        management.router(
            credentials, now, connection, defaults=defaults, locked=BLOCKED
        )
    )
    return app
