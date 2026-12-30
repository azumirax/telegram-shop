"""تنها ورودی تغییر حالت فروش، از پایانه خصوصی و بدون دریافت یا چاپ راز."""

import asyncio
import json
import sys
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text

from app.access import _validate_user_id
from app.cards import destination
from app.config import Settings
from app.fragment_policy import LIVE_WALLET, current
from app.fragment_provider import readiness
from app.providers import _load, sms_enabled
from app.rules import Method, load_policy
from app.sales_mode import control
from app.shop import ConflictError, Shop
from app.ton_sales import inventory

_ISSUES = {
    "broker": "کارگزار در دسترس نیست",
    "session": "نشست معتبر فرگمنت آماده نیست",
    "signer": "امضاکننده آماده نیست",
    "wallet": "وضعیت کیف تأمین تأیید نشده",
    "inventory": "تأمین کافی و منطبق نیست",
    "rate": "نرخ قابل تعهد تأیید نشده",
    "recipient": "تطبیق مستقل گیرنده آماده نیست",
    "delivery": "رسید مستقل تحویل آماده نیست",
    "policy": "سیاست فعال، سقف یا سود کافی نیست",
    "production": "محیط مجوز تولید ندارد",
}


class Change(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", hide_input_in_errors=True)
    action: Literal["set"]
    revision: int = Field(gt=0)
    mode: Literal["stopped", "test", "limited", "public"]
    grant_manager: bool
    audience: list[int] = Field(max_length=100)
    confirmed: bool


async def issues(shop: Shop, settings: Settings) -> list[str]:
    errors = []
    if not shop.production_allowed:
        return [_ISSUES["production"]]
    if not settings.data_key.get_secret_value():
        return ["کلید داده آماده نیست"]
    async with shop.engine.begin() as db:
        if (await control(db)).quarantine:
            return ["پایگاه در قرنطینه بازیابی است"]
        policy = (await load_policy(db)).rules
        if not (
            settings.phone_ready
            and policy.sms.template_id
            and await sms_enabled(db)
            and policy.phone_limit
        ):
            errors.append("احراز شماره یا سقف اعتبار آماده نیست")
        gateway = await _load(db, "gateway")
        if not (
            policy.minimum
            and policy.maximum
            and (
                (
                    Method.CARD in policy.methods
                    and (await destination(db, settings.data_key)).ready
                )
                or (
                    Method.GATEWAY in policy.methods
                    and gateway["enabled"]
                    and gateway["last_test_result"] == "ok"
                    and gateway["gateway"].get("environment") == "production"
                    and not gateway["throttled"]
                    and gateway["key_id"]
                    and gateway["return_id"]
                    and gateway["webhook_id"]
                    and settings.panel_origin.startswith("https://")
                )
            )
        ):
            errors.append("روش معتبر شارژ تومانی فعال نیست")
        version = await current(db, sandbox=False)
        rules = version.value
        if (
            version.paused
            or not rules
            or not rules.ready()
            or not rules.auto_nano
            or not any(rules.products[k].enabled for k in ("stars", "premium"))
        ):
            errors.append(_ISSUES["policy"])
        stock = await inventory(db, LIVE_WALLET)
        if stock.nano <= stock.held or not stock.cost:
            errors.append(_ISSUES["inventory"])
    errors.extend(
        _ISSUES[item]
        for item in await readiness(shop, settings.data_key, sandbox=False)
    )
    return list(dict.fromkeys(errors))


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
    errors = (
        await issues(shop, settings)
        if live or request == {"action": "status"}
        else ["برای بررسی آمادگی دوباره وضعیت را بخوانید"]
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
            if live and errors:
                ok = False
            else:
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
            errors = ["پایگاه در قرنطینه بازیابی است"]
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
            "reasons": errors,
            "ready": not errors,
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
