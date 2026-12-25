"""رابط مستقل مدیریت نمونه. هیچ کلیدی در سند مرورگر قرار نمی‌گیرد."""

import json
import re
import secrets
import sqlite3
from collections.abc import Callable
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Body, Depends, Header, Response
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator

from . import controls, orders, pricing
from .errors import Problem

Data = dict[str, Any]


class Form(BaseModel):
    model_config = ConfigDict(
        extra="forbid", strict=True, hide_input_in_errors=True, str_max_length=2048
    )


Username = Annotated[
    str, StringConstraints(pattern=r"^[A-Za-z][A-Za-z0-9_]{3,30}[A-Za-z0-9]$")
]
Description = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)
]
Future = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)
]


class Display(Form):
    brand: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=30)
    ]
    hero: Description
    stars: Description
    premium: Description
    channel: Username
    support: Username
    first: Literal["stars", "premium"]
    gift: Future
    boost: Future
    reaction: Future
    maintenance: bool

    @field_validator("brand", "hero", "stars", "premium", "gift", "boost", "reaction")
    @classmethod
    def plain_text(cls, value: str) -> str:
        if re.search(r"//|www\.|\bt\.me/|[a-z]+:", value, re.IGNORECASE):
            raise ValueError("پیوند در این فیلد مجاز نیست.")
        return value


class DisplayEdit(Form):
    version: int
    settings: Display
    reason: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=300)
    ]


DEFAULTS = Display(
    brand="استارینو",
    hero="برای خودتان یا هدیه به دیگران، فقط با نام کاربری تلگرام.",
    stars="برای خرید محتوای دیجیتال و حمایت از سازندگان در تلگرام.",
    premium="با پرمیوم، فایل‌های بزرگ‌تر بفرستید، صدا را به متن تبدیل کنید و از امکانات بیشتر چت استفاده کنید.",
    channel="Stariino",
    support="Starino_Ad",
    first="stars",
    gift="هدیه‌های دیجیتال برای دوستانتان",
    boost="ارتقای سطح کانال یا گروه",
    reaction="حمایت از محتوای دلخواهتان",
    maintenance=False,
)


def display(db: sqlite3.Connection) -> tuple[int, Display]:
    row = db.execute(
        "SELECT version,settings FROM site_display ORDER BY version DESC LIMIT 1"
    ).fetchone()
    if row is None:
        return 0, DEFAULTS
    return row[0], Display.model_validate_json(row[1])


def appearance(db: sqlite3.Connection) -> Data:
    version, settings = display(db)
    return {
        "version": version,
        "settings": settings.model_dump(),
        "history": [
            dict(r)
            for r in db.execute(
                "SELECT version,actor,changed,reason FROM site_display ORDER BY version DESC LIMIT 50"
            )
        ],
    }


class Edit(Form):
    version: int
    changes: dict[str, object]
    product: Literal["stars", "premium"] | None = None
    amount: int | None = None


class Control(Form):
    version: int
    enabled: bool
    reason: str = Field(max_length=300)


class Note(Form):
    text: str = Field(max_length=300)


class Decision(Form):
    stage: str
    expected_stage: str
    amount: int | None = None
    reference: str = ""
    reason: str = ""
    revision: int | None = None


class Article(Form):
    title: str = Field(min_length=1, max_length=100)
    intro: str = Field(min_length=1, max_length=500)
    sections: list[Annotated[list[str], Field(min_length=2, max_length=2)]] = Field(
        min_length=1, max_length=20
    )


def content(db: sqlite3.Connection) -> Data:
    return {
        r["slug"]: {"version": r["version"], "article": json.loads(r["data"])}
        for r in db.execute("SELECT * FROM site_copy")
    }


def check_version(version: int, current: int) -> None:
    if current != version:
        raise Problem(
            409, "outdated", "تغییر هم‌زمان ثبت شده است. اطلاعات را تازه کنید."
        )


def router(
    credentials: dict[str, str],
    clock: Callable[[], int],
    connection: Callable[..., Any],
    *,
    defaults: Data | None = None,
    locked: frozenset[str] = frozenset(),
) -> APIRouter:
    if (
        set(credentials) - {"owner", "reviewer"}
        or len(set(credentials.values())) != len(credentials)
        or any(len(token) < 32 or not token.isascii() for token in credentials.values())
    ):
        raise ValueError("کلیدهای دسترسی مدیریت باید مستقل و بلند باشند.")

    DB = Annotated[sqlite3.Connection, Depends(connection, scope="function")]

    def actor(db: DB, authorization: str = Header(default="")) -> str:
        for role, secret in credentials.items():
            if secrets.compare_digest(
                authorization.encode(), ("Bearer " + secret).encode()
            ):
                if role == "reviewer":
                    controls.require(db, "reviewer")
                return role
        raise Problem(403, "denied", "دسترسی ندارید.")

    def owner(role: Annotated[str, Depends(actor)]) -> str:
        if role != "owner":
            raise Problem(403, "denied", "این عملیات به مالک محدود است.")
        return role

    api = APIRouter(prefix="/api/manage", dependencies=[Depends(actor)])
    Owner = Annotated[str, Depends(owner)]
    Staff = Annotated[str, Depends(actor)]

    @api.get("/me")
    def me(role: Staff) -> Data:
        return {"role": role}

    @api.get("/pricing")
    def settings(role: Owner, db: DB) -> Data:
        return {"settings": pricing.settings(db), "history": pricing.history(db)}

    @api.put("/pricing")
    def edit(role: Owner, db: DB, form: Edit) -> Data:
        check_version(form.version, pricing.settings(db)["version"])
        if form.product:
            pricing.set_product(
                db, form.product, form.changes, role, clock(), form.amount
            )
        elif form.amount is not None:
            raise Problem(422, "product", "محصول را انتخاب کنید.")
        elif set(form.changes) == {"rate"} and isinstance(form.changes["rate"], str):
            pricing.set_manual_rate(db, form.changes["rate"], role, clock())
        else:
            pricing.configure(db, form.changes, role, clock())
        return pricing.settings(db)

    @api.get("/display")
    def read_display(role: Owner, db: DB) -> Data:
        return appearance(db)

    @api.put("/display")
    def write_display(role: Owner, db: DB, form: DisplayEdit) -> Data:
        check_version(form.version, display(db)[0])
        db.execute(
            "INSERT INTO site_display(version,actor,changed,reason,settings) VALUES(?,?,?,?,?)",
            (
                form.version + 1,
                role,
                clock(),
                form.reason,
                form.settings.model_dump_json(),
            ),
        )
        return appearance(db)

    @api.get("/content")
    def pages(role: Owner, db: DB) -> Data:
        return {
            "pages": (defaults or {}) | content(db),
            "history": [
                dict(r)
                for r in db.execute(
                    "SELECT * FROM site_history ORDER BY id DESC LIMIT 50"
                )
            ],
        }

    @api.put("/content/{slug}")
    def write(
        role: Owner,
        db: DB,
        slug: str,
        version: Annotated[int, Body(strict=True)],
        article: Article,
    ) -> Data:
        if slug not in {
            "about",
            "guide",
            "delivery",
            "refunds",
            "faq",
            "contact",
            "terms",
            "privacy",
        }:
            raise Problem(404, "page", "صفحه پیدا نشد.")
        check_version(version, content(db).get(slug, {}).get("version", 0))
        data = article.model_dump_json()
        db.execute(
            "INSERT INTO site_history(slug,version,actor,changed,data) VALUES(?,?,?,?,?)",
            (slug, version + 1, role, clock(), data),
        )
        db.execute(
            "INSERT OR REPLACE INTO site_copy VALUES(?,?,?)", (slug, data, version + 1)
        )
        return (defaults or {}) | content(db)

    @api.get("/orders")
    def queue(db: DB, stage: str = "", query: str = "") -> list[Data]:
        return [
            r
            for r in orders.queue(db)
            if (not stage or r["stage"] == stage)
            and any(
                query.lower() in r[k].lower() for k in ("user_id", "id", "recipient")
            )
        ]

    @api.get("/orders/{identifier}")
    def history(identifier: str, db: DB) -> list[Data]:
        return orders.history(db, identifier)

    @api.get("/orders/{identifier}/receipt")
    def image(
        identifier: str, role: Staff, db: DB, revision: int | None = None
    ) -> Response:
        row = db.execute(
            "SELECT user_id FROM shop_orders WHERE id=?", (identifier,)
        ).fetchone()
        if not row:
            raise Problem(404, "order", "سفارش پیدا نشد.")
        return Response(
            orders.receipt(db, row[0], identifier, revision, now=clock(), actor=role),
            media_type="image/jpeg",
        )

    @api.post("/orders/{identifier}")
    def decide(identifier: str, role: Staff, db: DB, form: Decision) -> Data:
        if role != "owner" and form.stage not in {"fix", "rejected", "mismatch"}:
            raise Problem(403, "denied", "تأیید پرداخت و تحویل با مالک است.")
        return orders.review(db, role, identifier, now=clock(), **form.model_dump())

    @api.get("/controls")
    def services(role: Owner, db: DB) -> Data:
        return {
            "services": {
                service: {
                    **controls.current(db, service),
                    "locked": service in locked,
                    **({"enabled": False} if service in locked else {}),
                }
                for service in controls.SERVICES
            },
            "history": [
                dict(r)
                for r in db.execute(
                    "SELECT * FROM control_history ORDER BY id DESC LIMIT 100"
                )
            ],
        }

    @api.put("/controls/{target}")
    def service(target: str, role: Owner, db: DB, form: Control) -> Data:
        if target in locked and form.enabled:
            raise Problem(409, "locked", "پیش‌نیازهای فعال‌سازی این سرویس تکمیل نشده‌اند.")
        return controls.change(db, target, actor=role, now=clock(), **form.model_dump())

    @api.get("/customers")
    def people(role: Owner, db: DB, query: str = "") -> list[Data]:
        return controls.customers(db, query)

    @api.put("/customers/{identifier}")
    def access(identifier: str, role: Owner, db: DB, form: Control) -> Data:
        return controls.change(
            db, "customer/" + identifier, actor=role, now=clock(), **form.model_dump()
        )

    @api.post("/orders/{identifier}/notes")
    def note(identifier: str, role: Staff, db: DB, form: Note) -> Data:
        controls.note(db, identifier, role, form.text, clock())
        return {"saved": True}

    return api
