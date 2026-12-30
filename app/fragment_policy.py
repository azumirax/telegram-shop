"""سیاست خرید هر دامنه. یک قفل کوتاه برای مجموع تعهدات، بدون فراخوانی شبکه."""

import json
from dataclasses import dataclass
from datetime import datetime
from fractions import Fraction
from math import ceil
from typing import Literal, Self, cast, get_args
from uuid import UUID

from pydantic import Field, model_validator
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from app.fragment_source import Kind, Product
from app.rules import RuleModel
from app.shop import ConflictError, _clean
from app.ton_pricing import Nonnegative, Positive
from app.ton_queue import enqueue

PURCHASE_WALLET = UUID("af916ba5-62d6-49f2-a64b-1906b01bcb53")
LIVE_WALLET = UUID("0008cdf2-ffe1-4d80-bc34-448900f3ad9c")
KINDS: tuple[Kind, ...] = get_args(Kind)


class Limits(RuleModel):
    enabled: bool
    min_units: Nonnegative
    max_units: Nonnegative
    markup_bps: Nonnegative
    markup_toman: Nonnegative
    max_fee_toman: Nonnegative
    min_profit_toman: Nonnegative
    quote_seconds: int = Field(ge=0, lt=2**31)

    @model_validator(mode="after")
    def valid(self) -> Self:
        if self.enabled and not 0 < self.min_units <= self.max_units:
            raise ValueError("Invalid product limits")
        # این چهار مقدار فقط برای روش قدیم هستند. مسیر مشتری مهلت و فرمول مستقل دارد.
        if (
            self.enabled
            and any(
                (
                    self.quote_seconds,
                    self.markup_bps,
                    self.markup_toman,
                    self.min_profit_toman,
                )
            )
            and (
                not self.quote_seconds
                or bool(self.markup_bps) == bool(self.markup_toman)
            )
        ):
            raise ValueError("Incomplete pricing")
        return self

    def check_product(self, kind: Kind) -> None:
        if not self.enabled:
            return
        lo, hi = self.min_units, self.max_units
        if (
            (kind == "stars" and (lo < 50 or hi > 10_000_000))
            or (kind == "premium" and not any(lo <= n <= hi for n in (3, 6, 12)))
            or (kind == "giveaway_stars" and hi > 10_000)
            or (kind == "giveaway_premium" and hi > 24_000)
            or (kind.startswith("giveaway") and not self.quote_seconds)
        ):
            raise ValueError("Invalid range for product")


class Caps(RuleModel):
    order_nano: Positive
    auto_nano: Nonnegative
    minute_nano: Positive
    hour_nano: Positive
    day_nano: Positive

    @model_validator(mode="after")
    def ordered(self) -> Self:
        if (
            not self.auto_nano
            <= self.order_nano
            <= self.minute_nano
            <= self.hour_nano
            <= self.day_nano
        ):
            raise ValueError("Invalid caps")
        return self


class Drift(RuleModel):
    drift_bps: int = Field(ge=0, le=10000)


class Circuit(RuleModel):
    failures: int = Field(gt=0, lt=2**31)
    window_seconds: int = Field(gt=0, lt=2**31)
    warn_bps: int = Field(gt=0, le=10000)


class PriceRow(RuleModel):
    profit_bps: int = Field(ge=0, le=10000)
    floor_toman: Nonnegative
    buffer_bps: int = Field(ge=0, le=10000)


class Direct(RuleModel):
    """فقط سفارش مستقیم مشتری. قیمت در لحظه صدور، با یک بار گرد کردن."""

    refresh_minutes: int = Field(ge=1, le=1440)
    low_nano: Nonnegative
    reserve_nano: Nonnegative
    stars: PriceRow
    premium_3: PriceRow
    premium_6: PriceRow
    premium_12: PriceRow

    def price(self, kind: str, amount: int, cost: Fraction) -> int:
        if type(amount) is not int or type(cost) not in (int, Fraction) or cost <= 0:
            raise ValueError("Invalid customer quote")
        if kind == "stars" and 50 <= amount <= 10_000_000:
            row = self.stars
        elif kind == "premium" and amount in (3, 6, 12):
            row = {3: self.premium_3, 6: self.premium_6, 12: self.premium_12}[amount]
        else:
            raise ValueError("Invalid direct product")
        basis_point = Fraction(cost, 10000)
        profit = max(basis_point * row.profit_bps, Fraction(row.floor_toman))
        total = ceil(cost + profit + basis_point * row.buffer_bps)
        if total >= 2**63:
            raise ValueError("Customer price too large")
        return total


DEFAULT_DIRECT = Direct(
    refresh_minutes=5,
    low_nano=0,
    reserve_nano=0,
    stars=PriceRow(profit_bps=300, floor_toman=10_000, buffer_bps=50),
    premium_3=PriceRow(profit_bps=400, floor_toman=30_000, buffer_bps=50),
    premium_6=PriceRow(profit_bps=350, floor_toman=40_000, buffer_bps=50),
    premium_12=PriceRow(profit_bps=300, floor_toman=50_000, buffer_bps=50),
)
Section = Literal["limits", "drift", "circuit", "direct"] | Kind
Part = Caps | Drift | Circuit | Limits | Direct
GROUPS: dict[str, type[Part]] = {"limits": Caps, "drift": Drift, "circuit": Circuit}
OFF = Limits.model_validate(
    {k: False if k == "enabled" else 0 for k in Limits.model_fields}
)


class Policy(Caps, Drift, Circuit):
    # فقط برای مسیر پیشین. مقدار پیش‌فرض در نسخهٔ فاقد این بخش نوشته نمی‌شود.
    drift_bps: int = Field(default=0, ge=0, le=10000)
    products: dict[Kind, Limits]
    direct: Direct = DEFAULT_DIRECT

    @model_validator(mode="after")
    def valid(self) -> Self:
        if set(self.products) != set(KINDS):
            raise ValueError("Invalid coverage")
        return self

    def ready(self) -> bool:
        for kind, rule in self.products.items():
            rule.check_product(kind)
        return any(rule.enabled for rule in self.products.values())

    def limits(self, item: Product) -> Limits:
        rule = self.products[item.kind]
        units = item.winners or item.amount
        if not rule.enabled or not rule.min_units <= units <= rule.max_units:
            raise ConflictError
        return rule


class Draft(RuleModel):
    """نبودن کلید با صفر صریح فرق دارد. فقط نسخه ناقص در این قالب ذخیره می‌شود."""

    limits: Caps | None = None
    drift: Drift | None = None
    circuit: Circuit | None = None
    products: dict[Kind, Limits] = Field(default_factory=dict)
    direct: Direct = DEFAULT_DIRECT

    @classmethod
    def from_policy(cls, policy: Policy) -> Self:
        return cls.model_validate(
            {
                **{
                    name: policy.model_dump(include=set(model.model_fields))
                    for name, model in GROUPS.items()
                    if name != "drift" or "drift_bps" in policy.model_fields_set
                },
                "products": policy.products,
                **policy.model_dump(include={"direct"}, exclude_unset=True),
            }
        )

    def fields(self) -> dict[str, object]:
        fields: dict[str, object] = {k: 0 for k in Policy.model_fields}
        for part in (self.limits, self.drift, self.circuit):
            if part is not None:
                fields.update(part.model_dump())
        fields["products"] = {k: self.products.get(k, OFF).model_dump() for k in KINDS}
        fields["direct"] = self.direct.model_dump()
        return fields

    def completed(self) -> list[str]:
        return (
            [key for key in GROUPS if getattr(self, key) is not None]
            + [k for k in KINDS if self.products.get(k, OFF) != OFF]
            + (["direct"] if "direct" in self.model_fields_set else [])
        )

    def policy(self) -> Policy | None:
        if not (self.limits and self.circuit):
            return None
        fields = self.fields()
        if self.drift is None:
            if not (
                self.products.get("stars", OFF).enabled
                or self.products.get("premium", OFF).enabled
            ):
                return None
            del fields["drift_bps"]
        if "direct" not in self.model_fields_set:
            del fields["direct"]
        return Policy.model_validate(fields)

    def patch(self, section: Section, value: Part) -> Self:
        validate_part(section, value)
        if isinstance(value, Limits):
            return self.model_copy(
                update={"products": {**self.products, section: value}}
            )
        return self.model_copy(update={section: value})


def validate_part(section: Section, value: Part) -> None:
    expected = Direct if section == "direct" else GROUPS.get(section, Limits)
    if type(value) is not expected:
        raise ValueError("Invalid section")
    if isinstance(value, Limits):
        value.check_product(cast(Kind, section))


def unpack_policy(raw: dict[str, object]) -> Draft:
    if not raw:
        return Draft()
    if set(raw) == {"draft"}:
        return Draft.model_validate(raw["draft"])
    return Draft.from_policy(Policy.model_validate(raw))


@dataclass(frozen=True)
class Version:
    revision: int = 0
    value: Policy | None = None
    paused: bool = True
    cause: str = "unconfigured"
    at: datetime | None = None

    partial: Draft | None = None
    sandbox: bool = True

    def draft(self) -> Draft:
        return Draft.from_policy(self.value) if self.value else self.partial or Draft()

    def resume_cause(self) -> str:
        if not self.paused:
            raise ConflictError
        if self.value and self.value.ready():
            return ""
        if self.cause == "manual":
            return "unconfigured"  # رفع توقف دستی تون، بدون فعال شدن فرگمنت
        raise ConflictError

    async def accepts(
        self, db: AsyncConnection, revision: int, kind: Kind, *, customer: bool = False
    ) -> bool:
        """توقف و قید امنیتی میانی معتبرند. قیمت مشتری با نسخه صدور می‌ماند."""
        if self.paused or not self.value or not 0 < revision <= self.revision:
            return False
        if customer and (
            kind not in ("stars", "premium") or not self.value.products[kind].enabled
        ):
            return False
        if revision == self.revision:
            return True
        result = await db.scalar(
            text("""
            SELECT min(revision)=:first AND max(revision)=:last AND bool_and(
                NOT paused AND value - omit = snapshot - omit
                AND coalesce((value->'products'->CAST(:kind AS text)) - pricing =
                             (snapshot->'products'->CAST(:kind AS text)) - pricing, false))
            FROM shop.fragment_policy CROSS JOIN (SELECT CAST(:snapshot AS jsonb) AS snapshot) x
            CROSS JOIN (SELECT CAST(:omit AS text[]) AS omit, CAST(:pricing AS text[]) AS pricing) f
            WHERE sandbox=:sandbox AND revision BETWEEN :first AND :last
        """),
            {
                "sandbox": self.sandbox,
                "first": revision,
                "last": self.revision,
                "kind": kind,
                "snapshot": self.value.model_dump_json(exclude_unset=True),
                "omit": ["products", "direct"] + (["drift_bps"] if customer else []),
                "pricing": [
                    "markup_toman",
                    "markup_bps",
                    "min_profit_toman",
                    "quote_seconds",
                ]
                if customer
                else [],
            },
        )
        return result is True

    def active(self) -> Policy:
        if self.paused or not self.value:
            raise ConflictError
        return self.value


async def current(
    db: AsyncConnection, *, lock: bool = False, sandbox: bool = True
) -> Version:
    if lock:
        await db.execute(
            text("SELECT pg_advisory_xact_lock(hashtext('shop.fragment_policy'))")
        )
    row = (
        await db.execute(
            text(
                "SELECT * FROM shop.fragment_policy WHERE sandbox=:sandbox ORDER BY revision DESC LIMIT 1"
            ),
            {"sandbox": sandbox},
        )
    ).one_or_none()
    if not row:
        return Version(sandbox=sandbox)
    partial = unpack_policy(row.value) if "draft" in row.value else None
    policy = Policy.model_validate(row.value) if row.value and not partial else None
    if not row.paused and not policy:
        raise ConflictError
    return Version(
        row.revision, policy, row.paused, row.cause, row.at, partial, sandbox
    )


async def emergency(db: AsyncConnection) -> bool:
    v = await current(db)
    return v.paused and v.cause in ("manual", "security", "failures")


async def save(
    db: AsyncConnection,
    actor: int,
    version: Version,
    action: str,
    reason: str,
    *,
    section: Section | None = None,
    value: Part | None = None,
    change_id: UUID | None = None,
) -> None:
    if version != await current(db, lock=True, sandbox=version.sandbox):
        raise ConflictError
    draft = version.draft()
    policy = version.value
    if action == "configure" and section and value and change_id and change_id.int:
        draft = draft.patch(section, value)
        policy = draft.policy()
        cause = version.cause
        if not cause and not (policy and policy.ready()):
            cause = "unconfigured"
        action = f"configure:{section}:{change_id}"
    elif any(v is not None for v in (value, section, change_id)):
        raise ConflictError
    elif action == "resume":
        cause = version.resume_cause()
    elif action in ("manual", "security", "failures"):
        cause = action
    else:
        raise ConflictError
    raw = (
        policy.model_dump(exclude_unset=True)
        if policy
        else {"draft": draft.model_dump(exclude_none=True, exclude_unset=True)}
        if draft != Draft() or "direct" in draft.model_fields_set
        else {}
    )
    await db.execute(
        text("""
    INSERT INTO shop.fragment_policy(revision,actor,value,paused,cause,action,reason,sandbox)
    SELECT coalesce(max(revision),0)+1,:actor,CAST(:data AS jsonb),:paused,:cause,:action,:reason,:sandbox FROM shop.fragment_policy
    """),
        {
            "sandbox": version.sandbox,
            "actor": actor,
            "data": json.dumps(raw),
            "paused": bool(cause),
            "cause": cause,
            "action": action,
            "reason": _clean(reason, 1, 160),
        },
    )


async def used(
    db: AsyncConnection, *, wallet: UUID = PURCHASE_WALLET
) -> dict[str, int]:
    # تعهد نامعلوم حتی پس از یک روز آزاد نمی‌شود. پس از تسویه فقط برداشت واقعی می‌ماند.
    row = (
        await db.execute(
            text("""
    WITH limits AS (
      SELECT CASE WHEN o.state IN ('reserved','unknown') THEN s.nano+s.fee_reserve
        WHEN o.state='delivered' THEN s.nano+r.fee_units ELSE r.fee_units END amount,
        r.at FROM shop.fragment_sales s JOIN shop.orders o ON o.id=s.order_id
        LEFT JOIN shop.order_results r ON r.order_id=o.id
        WHERE s.wallet=:wallet AND o.state IN ('reserved','unknown','delivered','failed')
    ) SELECT COALESCE(sum(amount) FILTER (WHERE at IS NULL OR at>now()-interval '1 minute'),0),
      COALESCE(sum(amount) FILTER (WHERE at IS NULL OR at>now()-interval '1 hour'),0),
      COALESCE(sum(amount) FILTER (WHERE at IS NULL OR at>now()-interval '24 hours'),0) FROM limits
    """),
            {"wallet": wallet},
        )
    ).one()
    return dict(
        zip(("minute_nano", "hour_nano", "day_nano"), map(int, row), strict=True)
    )


async def audit(
    db: AsyncConnection,
    actor: int,
    key: UUID,
    reason: str,
    detail: dict[str, object] | None = None,
    *,
    alert: bool = False,
) -> None:
    await db.execute(
        text("""INSERT INTO shop.fragment_audit(order_id,actor,reason,detail)
        VALUES(:key,:actor,:reason,CAST(:detail AS jsonb))"""),
        {
            "key": key,
            "actor": actor,
            "reason": reason,
            "detail": json.dumps(detail or {}),
        },
    )
    if alert:
        await enqueue(db, actor, "fragment", str(key), f"fragment:{key}:{reason}")


async def fault(
    db: AsyncConnection, actor: int, key: UUID, *, security: bool = False
) -> None:
    sandbox = await db.scalar(
        text("SELECT sandbox FROM shop.fragment_sales WHERE order_id=:key"),
        {"key": key},
    )
    version = await current(db, lock=True, sandbox=sandbox is not False)
    cause = "security" if security else "failures"
    await audit(db, actor, key, cause, alert=True)
    rules = version.value
    if version.cause in ("manual", "security", "failures"):
        return
    if not security and rules:
        count = await db.scalar(
            text("""
            SELECT count(DISTINCT order_id) FROM shop.fragment_audit JOIN shop.fragment_sales USING(order_id) WHERE sandbox=:sandbox AND reason='failures'
            AND at>=COALESCE((SELECT max(at) FROM shop.fragment_policy WHERE sandbox=:sandbox AND action='resume'), '-infinity')
            AND at>clock_timestamp()-make_interval(secs=>:seconds)
            AND id>COALESCE((SELECT max(id) FROM shop.fragment_audit JOIN shop.fragment_sales USING(order_id) WHERE sandbox=:sandbox AND reason='delivered'),0)
        """),
            {"seconds": rules.window_seconds, "sandbox": version.sandbox},
        )
        if count < rules.failures:
            return
    await save(db, actor, version, cause, "توقف خودکار خرید و پرداخت")
