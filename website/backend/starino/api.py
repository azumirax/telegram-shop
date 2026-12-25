"""فقط آزمایش خصوصی روی loopback. هیچ درگاه یا فرستنده زنده ندارد."""

import hmac
import re
import secrets
import sqlite3
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Annotated, Any

from fastapi import Body, Depends, FastAPI, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.middleware.base import RequestResponseEndpoint

from . import auth, controls, management, orders, pricing, public, quotes
from .errors import Problem
from .management import Form
from .storage import initialize, transaction

Data = dict[str, Any]


class Choice(Form):
    product: str
    amount: str | int


class Selection(Choice):
    recipient: str
    gift: bool


class Login(Form):
    mobile: str | None = None


class Check(Form):
    challenge: str
    code: str


class Profile(Form):
    first: str
    last: str


class Confirm(Form):
    id: str


def seconds() -> int:
    return int(time.time())


def create_app(
    path: Path,
    key: bytes,
    *,
    port: int,
    credentials: dict[str, str],
    clock: Callable[[], int] = seconds,
    outbox: dict[str, str] | None = None,
    sample_only: bool = False,
    html: Path | None = None,
) -> FastAPI:
    """ورودی اختیاری outbox فقط برای آزمون درون فرایند است."""
    if sample_only and outbox is not None:
        raise ValueError("دو روش آزمایشی ورود را هم‌زمان فعال نکنید.")
    initialize(path, key, clock())
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    origin = f"http://127.0.0.1:{port}"
    scope_cookie = "starino_browser"
    session_cookie = "starino_login"

    def cookie(res: Response, name: str, value: str) -> None:
        res.set_cookie(
            name, value, httponly=True, samesite="strict", max_age=auth.SESSION_TTL
        )

    @app.middleware("http")
    async def guard(req: Request, call_next: RequestResponseEndpoint) -> Response:
        writing = req.method not in {"GET", "HEAD"}
        maximum = orders.MAX_BYTES if req.url.path.endswith("/receipt") else 32768
        size = req.headers.get("content-length", "0")
        if str(req.base_url).rstrip("/") != origin or (
            writing
            and (
                req.headers.get("origin") != origin
                or req.headers.get("x-starino") != "1"
            )
        ):
            return Response(status_code=403)
        if (
            not size.isdecimal()
            or len(size) > 9
            or int(size) > maximum
            or "transfer-encoding" in req.headers
        ):
            return Response(status_code=413)
        response = await call_next(req)
        response.headers.update(
            {
                "Cache-Control": "no-store",
                "X-Content-Type-Options": "nosniff",
                "X-Robots-Tag": "noindex, nofollow",
                "Referrer-Policy": "no-referrer",
                "Content-Security-Policy": "frame-ancestors 'none'; object-src 'none'; base-uri 'none'",
            }
        )
        return response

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

    def connection(req: Request) -> Iterator[sqlite3.Connection]:
        write = req.method != "GET" or req.url.path.endswith("/receipt")
        with transaction(path, write=write) as db:
            yield db

    DB = Annotated[sqlite3.Connection, Depends(connection, scope="function")]

    def browser(req: Request) -> str:
        value = req.cookies.get(scope_cookie, "")
        if not re.fullmatch("[A-Za-z0-9_-]{43}", value):
            raise Problem(401, "scope", "صفحه را از نو باز کنید.")
        return value

    def scope(raw: str) -> bytes:
        return hmac.digest(key, b"quote/v1/" + raw.encode(), "sha256")

    def token(req: Request) -> str:
        return req.cookies.get(session_cookie, "")

    def customer(req: Request, db: DB) -> dict[str, str]:
        who = auth.user(db, key, token(req), clock())
        controls.require(db, "customer/" + who["id"])
        return who

    def account(db: DB, req: Request) -> Data:
        raw = browser(req)
        who = customer(req, db) if token(req) else None
        return {
            "customer": who,
            "draft": quotes.pending(db, scope(raw), who["id"] if who else None),
            "orders": orders.list_orders(db, who["id"]) if who else [],
        }

    @app.get("/health")
    def health(db: DB) -> Data:
        return {"demo": True, "schema": db.execute("PRAGMA user_version").fetchone()[0]}

    @app.get("/api/session")
    def state(req: Request, res: Response, db: DB) -> Data:
        try:
            return account(db, req)
        except Problem as exc:
            if exc.status != 401:
                raise
            cookie(res, scope_cookie, secrets.token_urlsafe(32))
            res.delete_cookie(session_cookie)
            return {"customer": None, "draft": None, "orders": []}

    @app.get("/api/catalog")
    def catalog(db: DB) -> Data:
        return {**quotes.catalog(db, clock()), "pages": management.content(db)}

    @app.post("/api/prices")
    def preview(db: DB, choice: Choice) -> Data:
        amount = pricing.parse_amount(choice.product, choice.amount)
        return {"price": pricing.price(db, choice.product, amount, clock())["price"]}

    @app.post("/api/quotes")
    def quote(req: Request, db: DB, form: Selection) -> Data:
        controls.require(db, "ordering")
        owner = customer(req, db)["id"] if token(req) else None
        return quotes.create(
            db, scope(browser(req)), owner, **form.model_dump(), now=clock()
        )

    @app.delete("/api/quotes")
    def discard(req: Request, db: DB, form: Confirm) -> Data:
        db.execute(
            "DELETE FROM quotes WHERE scope=? AND order_id IS NULL AND id=?",
            (scope(browser(req)), form.id),
        )
        return {}

    @app.post("/api/start")
    def start(req: Request, db: DB, form: Login) -> Data:
        controls.require(db, "login")
        if not sample_only and outbox is None:
            raise Problem(403, "login_off", "ورود در این نسخه غیرفعال است.")
        sample = form.mobile is None
        if not sample and outbox is None:
            raise Problem(
                422, "demo", "در این نمونه فقط از دکمهٔ شماره نمونه استفاده کنید."
            )
        challenge, code = auth.start(
            db,
            key,
            "09" + "0" * 9 if sample else str(form.mobile),
            req.client.host if req.client else "",
            browser(req),
            clock(),
        )
        if outbox is not None:
            try:
                outbox[challenge] = code
                delivered = outbox.get(challenge) == code
            except OSError:
                delivered = False
            if not delivered:
                db.execute(
                    "UPDATE auth_challenges SET mobile=NULL,code_tag=NULL WHERE id=?",
                    (challenge,),
                )
                raise Problem(
                    503,
                    "unknown_delivery",
                    "وضعیت ارسال مشخص نیست. پس از یک دقیقه دوباره تلاش کنید.",
                    persist=True,
                )
            return {"challenge": challenge}
        # Only the fixed dummy account ever reaches this local simulator.
        return {"challenge": challenge, "sample": code}

    @app.post("/api/verify")
    def verify(req: Request, res: Response, db: DB, form: Check) -> Data:
        controls.require(db, "login")
        if not sample_only and outbox is None:
            raise Problem(403, "login_off", "ورود در این نسخه غیرفعال است.")
        raw = browser(req)
        now = clock()
        session = auth.verify(db, key, form.challenge, form.code, raw, now)
        who = auth.user(db, key, session, now)
        if not controls.current(db, "customer/" + who["id"])["enabled"]:
            auth.logout(db, key, session)
            raise Problem(
                403, "access", "برای راهنمایی با پشتیبانی تماس بگیرید.", persist=True
            )
        if token(req):
            auth.logout(db, key, token(req))
        rotated = secrets.token_urlsafe(32)
        db.execute(
            "UPDATE quotes SET scope=?,owner=? WHERE scope=? AND owner IS NULL",
            (scope(rotated), who["id"], scope(raw)),
        )
        cookie(res, session_cookie, session)
        cookie(res, scope_cookie, rotated)
        return {
            "customer": who,
            "draft": quotes.pending(db, scope(rotated), who["id"]),
            "orders": orders.list_orders(db, who["id"]),
        }

    @app.post("/api/profile")
    def profile(req: Request, db: DB, form: Profile) -> Data:
        auth.profile(db, key, token(req), form.first, form.last, clock())
        return account(db, req)

    @app.post("/api/logout")
    def logout(req: Request, res: Response, db: DB) -> Data:
        auth.logout(db, key, token(req))
        res.delete_cookie(session_cookie)
        cookie(res, scope_cookie, secrets.token_urlsafe(32))
        return {}

    @app.post("/api/confirm")
    def confirm(req: Request, db: DB, form: Confirm) -> Data:
        who = customer(req, db)
        controls.require(db, "ordering")
        if not who["first"]:
            raise Problem(403, "profile", "نام و نام خانوادگی را وارد کنید.")
        return quotes.confirm(db, scope(browser(req)), who["id"], form.id, clock())

    @app.get("/api/orders/{identifier}")
    def order(req: Request, db: DB, identifier: str) -> Data:
        return orders.get(db, customer(req, db)["id"], identifier)

    @app.post("/api/orders/{identifier}/cancel")
    def cancel(req: Request, db: DB, identifier: str) -> Data:
        return orders.cancel(db, customer(req, db)["id"], identifier, clock())

    @app.post("/api/orders/{identifier}/upload")
    def upload(req: Request, db: DB, identifier: str) -> Data:
        return orders.begin_upload(db, customer(req, db)["id"], identifier, clock())

    @app.post("/api/orders/{identifier}/receipt")
    def attach(
        req: Request,
        db: DB,
        identifier: str,
        data: Annotated[bytes, Body(media_type="application/octet-stream")],
    ) -> Data:
        return orders.attach(db, customer(req, db)["id"], identifier, data, clock())

    @app.get("/api/orders/{identifier}/receipt")
    def image(
        req: Request, db: DB, identifier: str, revision: int | None = None
    ) -> Response:
        account_id = customer(req, db)["id"]
        return Response(
            orders.receipt(db, account_id, identifier, revision, now=clock()),
            media_type="image/jpeg",
        )

    app.include_router(management.router(credentials, clock, connection))
    if html is not None:
        app.include_router(public.router(path, html))
    return app
