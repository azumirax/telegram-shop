"""تنها ورودی تغییر حالت فروش، از پایانه خصوصی و بدون دریافت یا چاپ راز."""

import asyncio
import json
import sys
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from app.access import _validate_user_id
from app.cards import destination
from app.config import Settings
from app.fragment_policy import LIVE_WALLET, current
from app.fragment_provider import ServiceKind, product_status
from app.providers import GatewayConfig, _limits, _load, connection_issues, endpoints
from app.rules import Method, Rules, load_policy
from app.sales_mode import control
from app.shop import ConflictError, Shop
from app.ton_sales import inventory


class Report(BaseModel):
    reasons: list[str]
    products: dict[ServiceKind, tuple[str, ...]] = {}
    policy_revision: int = 0
    checks: dict[str, bool] = {}
    blockers: dict[str, list[str]] = {}

    @property
    def ready(self) -> set[ServiceKind]:
        if self.reasons:
            return set()
        return {k for k, errors in self.products.items() if not errors}


class Change(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", hide_input_in_errors=True)
    action: Literal["set"]
    revision: int = Field(gt=0)
    mode: Literal["stopped", "test", "limited", "public"]
    grant_manager: bool
    audience: list[int] = Field(max_length=100)
    confirmed: bool
    products: list[ServiceKind] = Field(default_factory=list, max_length=2)
    policy_revision: int | None = Field(default=None, ge=0)


async def _funding(
    db: AsyncConnection, settings: Settings, rules: Rules
) -> dict[str, list[str]]:
    phone = connection_issues(await _load(db, "sms"))
    if not settings.phone_ready:
        phone.append("environment")
    if not rules.sms.template_id:
        phone.append("template")

    ceiling = max(rules.phone_limit, rules.full_limit)
    limits = bool(rules.minimum and rules.maximum and rules.minimum <= ceiling)
    card = []
    if Method.CARD not in rules.methods:
        card.append("disabled")
    elif not (await destination(db, settings.data_key)).ready:
        card.append("card")
    if not limits:
        card.append("limits")

    # A selected sandbox account never proves a production key or webhook.
    row = await _load(db, "gateway")
    selected = row["gateway"].get("environment") == "production"
    if not selected:
        row = await _load(db, "gateway", standby=True)
    gateway = connection_issues(row)
    if not selected:
        gateway.append("environment")
    if Method.GATEWAY not in rules.methods and "disabled" not in gateway:
        gateway.append("disabled")
    if not row["gateway"].get("merchant"):
        gateway.append("merchant")
    if not row["return_id"]:
        gateway.append("return_key")
    if not row["webhook_id"]:
        gateway.append("webhook")
    if not _limits(rules) or not limits or ceiling < 1000:
        gateway.append("limits")
    try:
        config = GatewayConfig.model_validate(row["gateway"])
        valid = endpoints(config, settings.panel_origin) == config
    except ValueError:
        valid = False
    if not valid:
        gateway.append("https")

    return {
        "phone": phone,
        "card": card,
        "gateway": gateway,
        "deposit": ["method"] if card and gateway else [],
    }


async def issues(shop: Shop, settings: Settings) -> Report:
    errors = []
    if not shop.production_allowed:
        errors.append("production")
    if not settings.data_key.get_secret_value():
        return Report(reasons=["data_key"])
    async with shop.engine.begin() as db:
        if (await control(db)).quarantine:
            return Report(reasons=["quarantine"])
        policy = (await load_policy(db)).rules
        blockers = await _funding(db, settings, policy)
        errors.extend(name for name in ("phone", "deposit") if blockers[name])
        version = await current(db, sandbox=False)
        stock = await inventory(db, LIVE_WALLET)
        if stock.nano <= stock.held or not stock.cost:
            errors.append("inventory")
    return Report(
        reasons=errors,
        checks={name: not missing for name, missing in blockers.items()},
        blockers=blockers,
        policy_revision=version.revision,
        products=await product_status(shop, settings.data_key, version),
    )


async def command(
    shop: Shop, settings: Settings, request: dict[str, object]
) -> dict[str, object]:
    change = (
        None
        if request in ({"action": "status"}, {"action": "control"})
        else Change.model_validate(request)
    )
    live = change and change.mode in ("limited", "public")
    # توقف و سلب مجوز حتی هنگام قطعی تأمین منتظر شبکه نمی‌مانند.
    report = (
        await issues(shop, settings)
        if live or request == {"action": "status"}
        else Report(reasons=["unchecked"])
    )
    ok = True
    async with shop.engine.begin() as db:
        state = await control(db, update=change is not None)
        if change:
            if change.revision != state.revision:
                raise ConflictError
            if (
                not change.confirmed
                or state.quarantine
                or bool(change.audience) != (change.mode == "limited")
                or len(set(change.audience)) != len(change.audience)
                or (
                    change.grant_manager
                    and (change.mode != "test" or not shop.manager_id)
                )
            ):
                raise PermissionError
            for uid in change.audience:
                _validate_user_id(uid)
            if live:
                targets = set(change.products)
                if (
                    not report.ready
                    or len(targets) != len(change.products)
                    or targets != report.ready
                    or change.policy_revision != report.policy_revision
                    or (await current(db, lock=True, sandbox=False)).revision
                    != report.policy_revision
                ):
                    ok = False
                    if report.ready:
                        report.reasons.append("changed")
            elif change.products or change.policy_revision is not None:
                raise PermissionError
            if ok:
                await db.execute(
                    text("""UPDATE shop.sales_control SET mode=:mode,
                    manager_id=:manager,audience=:audience,revision=revision+1 WHERE singleton"""),
                    {
                        "mode": change.mode,
                        "manager": shop.manager_id if change.grant_manager else None,
                        "audience": change.audience,
                    },
                )
                state = await control(db)
        if state.quarantine:
            report = Report(reasons=["quarantine"])
        counts = (
            await db.execute(
                text("""SELECT count(*) FILTER (WHERE state='reserved'),
            count(*) FILTER (WHERE state='unknown') FROM shop.orders WHERE state IN ('reserved','unknown')""")
            )
        ).one()
        return {
            "ok": ok,
            "mode": state.mode,
            "revision": state.revision,
            "quarantine": state.quarantine,
            "grant_manager": bool(
                state.manager_id and state.manager_id == shop.manager_id
            ),
            "audience_count": len(state.audience),
            **report.model_dump(mode="json"),
            "ready": bool(report.ready),
            "queued": counts[0],
            "pending": counts[1],
            "schema": await db.scalar(text("SELECT version_num FROM alembic_version")),
        }


async def main() -> dict[str, object]:
    settings = Settings()
    engine = settings.engine()
    try:
        shop = settings.shop(engine)
        if not shop:
            raise PermissionError
        return await command(shop, settings, json.loads(sys.stdin.buffer.read(8192)))
    finally:
        await engine.dispose()


if __name__ == "__main__":
    try:
        print(json.dumps(asyncio.run(main()), ensure_ascii=False))
    except Exception:  # noqa: BLE001 - هرگز اطلاعات ورودی یا اتصال را به کنسول منتقل نکن
        print('{"ok":false}')
        raise SystemExit(1) from None
