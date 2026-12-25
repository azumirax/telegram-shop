"""قیمت وب به تومان. همهٔ تغییرات در تراکنش نویسندهٔ فراخواننده انجام می‌شوند."""

import json
import re
import sqlite3
from decimal import ROUND_CEILING, ROUND_DOWN, ROUND_HALF_UP, Decimal, localcontext
from typing import Any

from .errors import Problem

PACKAGES = (
    50,
    75,
    100,
    150,
    250,
    350,
    500,
    750,
    1000,
    1500,
    2500,
    5000,
    10000,
    25000,
    35000,
    50000,
    100000,
    150000,
    500000,
    1000000,
    5000000,
    10000000,
)
PERIODS = (3, 6, 12)
_ROUNDING = {"half_up": ROUND_HALF_UP, "up": ROUND_CEILING, "down": ROUND_DOWN}
_DIGITS = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")
_MAX_TOMAN = 2**53 - 1  # مجموعهٔ اعداد صحیح دقیق در مرورگر
SCHEMA = """
CREATE TABLE IF NOT EXISTS pricing (
    id INTEGER PRIMARY KEY CHECK(id = 1),
    data TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS pricing_history (
    id INTEGER PRIMARY KEY,
    version INTEGER NOT NULL, at INTEGER NOT NULL, actor TEXT NOT NULL,
    action TEXT NOT NULL, details TEXT NOT NULL
);
"""


def _invalid() -> Problem:
    return Problem(422, "pricing_setting", "مقدار تنظیم قیمت معتبر نیست.")


def parse_amount(product: str, raw: str | int) -> int:
    if product not in ("stars", "premium"):
        raise Problem(422, "product", "این خدمت قابل سفارش نیست.")
    if type(raw) is int:
        amount = raw
    elif (
        isinstance(raw, str)
        and len(raw) <= 64
        and re.fullmatch(r"[0-9]+", digits := raw.strip().translate(_DIGITS))
    ):
        amount = int(digits)
    else:
        raise Problem(422, "amount", "تعداد یا مدت را با عدد صحیح بنویسید.")
    if product == "stars" and not PACKAGES[0] <= amount <= PACKAGES[-1]:
        raise Problem(422, "amount", "تعداد استارز باید بین ۵۰ و ۱۰٬۰۰۰٬۰۰۰ باشد.")
    if product == "premium" and amount not in PERIODS:
        raise Problem(422, "amount", "اشتراک ۳، ۶ یا ۱۲ ماهه را انتخاب کنید.")
    return amount


def _decimal(value: object, *, allow_zero: bool = False) -> str:
    # نرخ، قیمت و سود در JSON به صورت رشتهٔ ده‌دهی ذخیره می‌شوند.
    if type(value) not in (str, int) or (
        isinstance(value, int) and not 0 <= value < 10**10
    ):
        raise _invalid()
    text = str(value).strip().translate(_DIGITS)
    if not re.fullmatch(r"[0-9]{1,10}(?:\.[0-9]{1,8})?", text):
        raise _invalid()
    if not allow_zero and Decimal(text) == 0:
        raise _invalid()
    return text


def settings(db: sqlite3.Connection) -> dict[str, Any]:
    row = db.execute("SELECT data FROM pricing WHERE id=1").fetchone()
    if row is None:
        raise RuntimeError("تنظیمات اولیهٔ قیمت ثبت نشده است.")
    data: dict[str, Any] = json.loads(row["data"])
    return data


def history(db: sqlite3.Connection, limit: int = 50) -> list[dict[str, Any]]:
    if type(limit) is not int or not 1 <= limit <= 500:
        raise _invalid()
    rows = db.execute(
        "SELECT * FROM pricing_history ORDER BY id DESC LIMIT ?", (limit,)
    )
    return [{**dict(row), "details": json.loads(row["details"])} for row in rows]


def _write(db: sqlite3.Connection, state: dict[str, Any]) -> None:
    db.execute("UPDATE pricing SET data=? WHERE id=1", (json.dumps(state),))


def _record(
    db: sqlite3.Connection,
    state: dict[str, Any],
    actor: str,
    now: int,
    action: str,
    details: dict[str, Any],
) -> None:
    if not actor.strip():
        raise _invalid()
    state["version"] += 1
    _write(db, state)
    db.execute(
        "INSERT INTO pricing_history(version,at,actor,action,details) VALUES (?,?,?,?,?)",
        (state["version"], now, actor, action, json.dumps(details)),
    )


def seed(db: sqlite3.Connection, now: int) -> None:
    if not db.execute(
        "INSERT OR IGNORE INTO pricing(id,data) VALUES (1,'{}')"
    ).rowcount:
        return
    defaults = {"profit": "3", "fee": 0, "rounding": "half_up", "enabled": True}
    state: dict[str, Any] = {
        "version": 0,
        "automatic": True,
        "interval": 300,
        "ttl": 600,
        "max_age": 900,
        "last_attempt": None,
        "attempt": 0,
        "connection": "idle",
        "rate": None,
        "source": None,
        "rate_at": None,
        "minimum": PACKAGES[0],
        "maximum": PACKAGES[-1],
        "packages": list(PACKAGES),
        "periods": list(PERIODS),
        "basis": "USD = USDT",
        "reference_date": "2026-12-25",
        "products": {
            "stars": {
                **defaults,
                "reference": "https://fragment.com/stars/buy",
                "base": "0.015",
                "overrides": {},
            },
            "premium": {
                **defaults,
                "reference": "https://fragment.com/premium/gift",
                "overrides": {
                    "3": {"base": "11.99"},
                    "6": {"base": "15.99"},
                    "12": {"base": "28.99"},
                },
            },
        },
    }
    _record(db, state, "system", now, "seed", state)


def configure(
    db: sqlite3.Connection, changes: dict[str, object], actor: str, now: int
) -> None:
    state = settings(db)
    if not changes:
        raise _invalid()
    for key, value in changes.items():
        if key in ("interval", "ttl", "max_age"):
            if type(value) is not int or not 1 <= value <= 86400:
                raise _invalid()
        elif key == "automatic":
            if type(value) is not bool:
                raise _invalid()
            if value != state[key]:
                state.update(
                    last_attempt=None, connection="idle" if value else "paused"
                )
        elif key in ("minimum", "maximum"):
            if type(value) is not int:
                raise _invalid()
            parse_amount("stars", value)
        elif key == "packages":
            if not isinstance(value, list) or not value:
                raise _invalid()
            for amount in value:
                if type(amount) is not int:
                    raise _invalid()
                parse_amount("stars", amount)
            if sorted(set(value)) != value:
                raise _invalid()
        else:
            raise _invalid()
        state[key] = value
    if state["minimum"] > state["maximum"]:
        raise _invalid()
    _record(db, state, actor, now, "configure", changes)


def set_product(
    db: sqlite3.Connection,
    product: str,
    changes: dict[str, object],
    actor: str,
    now: int,
    amount: int | None = None,
) -> None:
    state = settings(db)
    if product not in state["products"] or not changes:
        raise _invalid()
    rule = state["products"][product]
    if amount is not None:
        if type(amount) is not int or amount not in (
            state["packages"] if product == "stars" else PERIODS
        ):
            raise _invalid()
        rule = rule["overrides"].setdefault(str(amount), {})
    for key, value in changes.items():
        if key not in ("base", "profit", "fee", "rounding", "enabled"):
            raise _invalid()
        if (
            value is None
            and amount is not None
            and not (product == "premium" and key == "base")
        ):
            rule.pop(key, None)
            continue
        if key == "base":
            if product == "premium" and amount is None:
                raise _invalid()
            value = _decimal(value)
        elif key == "profit":
            value = _decimal(value, allow_zero=True)
        elif key == "fee":
            if type(value) is not int or not 0 <= value <= _MAX_TOMAN:
                raise _invalid()
        elif key == "rounding":
            if not isinstance(value, str) or value not in _ROUNDING:
                raise _invalid()
        elif type(value) is not bool:
            raise _invalid()
        rule[key] = value
    _record(
        db,
        state,
        actor,
        now,
        "product",
        {"product": product, "amount": amount, "changes": changes},
    )


def set_manual_rate(db: sqlite3.Connection, rate: str, actor: str, now: int) -> None:
    state = settings(db)
    state.update(
        rate=_decimal(rate),
        rate_at=now,
        source="manual",
        automatic=False,
        last_attempt=None,
        connection="manual",
    )
    _record(
        db, state, actor, now, "manual", {"rate": state["rate"], "automatic": False}
    )


def refresh_delay(state: dict[str, Any], now: int) -> int | None:
    if not state["automatic"]:
        return None
    last = state["last_attempt"]
    if last is None or last > now:
        return 0
    return max(0, int(state["interval"]) - (now - int(last)))


def claim_refresh(db: sqlite3.Connection, now: int) -> int | None:
    """ثبت تلاش قبل از آزاد کردن قفل برای درخواست شبکه."""
    state = settings(db)
    if refresh_delay(state, now) != 0:
        return None
    attempt = int(state["attempt"]) + 1
    state.update(last_attempt=now, connection="fetching", attempt=attempt)
    _write(db, state)
    return attempt


def finish_refresh(db: sqlite3.Connection, claim: int, value: object, now: int) -> bool:
    state = settings(db)
    # پاسخ دیررس نباید نرخ دستی یا نتیجهٔ درخواست جدیدتر را جایگزین کند.
    if state["attempt"] != claim or state["connection"] != "fetching":
        return False
    try:
        if not 0 <= now - state["last_attempt"] < state["max_age"]:
            raise _invalid()
        rate = _decimal(value)
    except Problem:
        state["connection"] = "error"
        _write(db, state)
        return False
    state.update(rate=rate, rate_at=now, source="swapwallet", connection="ok")
    _record(
        db, state, "system", now, "market", {"rate": rate, "source": state["source"]}
    )
    return True


def price(
    db: sqlite3.Connection, product: str, amount: int, now: int
) -> dict[str, Any]:
    return calculate(settings(db), product, amount, now)


def calculate(
    state: dict[str, Any], product: str, amount: int, now: int
) -> dict[str, Any]:
    """محاسبهٔ یک انتخاب از نسخهٔ واحد تنظیمات فهرست یا پیش‌فاکتور."""
    amount = parse_amount(product, amount)
    if product == "stars" and not state["minimum"] <= amount <= state["maximum"]:
        raise Problem(422, "amount", "این تعداد استارز در محدودهٔ فروش نیست.")
    rule = state["products"][product]
    override = rule["overrides"].get(str(amount), {})
    if product == "stars" and amount not in state["packages"]:
        override = {}
    if not rule["enabled"] or not override.get("enabled", True):
        raise Problem(409, "unavailable", "این گزینه در حال حاضر قابل خرید نیست.")
    rate_at = state["rate_at"]
    if rate_at is None or not 0 <= now - rate_at < state["max_age"]:
        raise Problem(
            503,
            "rate_unavailable",
            "قیمت معتبر در دسترس نیست. کمی بعد دوباره تلاش کنید.",
        )
    effective = rule | override
    units = amount if product == "stars" and "base" not in override else 1
    # دقت کافی برای ضرب کامل قیمت، تعداد، نرخ و سود پیش از تنها مرحلهٔ گرد کردن.
    with localcontext() as context:
        context.prec = 64
        base = Decimal(effective["base"]) * units
        converted = base * Decimal(state["rate"])
        cost = converted + effective["fee"]
        total = cost * (1 + Decimal(effective["profit"]) / 100)
        final = int(total.to_integral_value(rounding=_ROUNDING[effective["rounding"]]))
    if not 1 <= final <= _MAX_TOMAN:
        raise Problem(503, "price_unavailable", "امکان محاسبهٔ قیمت معتبر نیست.")
    return {
        "product": product,
        "amount": amount,
        "version": state["version"],
        "price": final,
        "ttl": state["ttl"],
        "quoted_at": now,
        "rate": state["rate"],
        "rate_at": rate_at,
        "source": state["source"],
        "basis": state["basis"],
        "base": format(base, "f"),
        "converted": format(converted, "f"),
        "fee": effective["fee"],
        "cost": format(cost, "f"),
        "profit": effective["profit"],
        "rounding": effective["rounding"],
        "total": format(total, "f"),
    }
