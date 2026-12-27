"""مرور سفارش‌ها و توقف فروش شبیه‌ساز. پیگیری فقط سابقه همان سفارش را می‌خواند."""

from dataclasses import dataclass
from datetime import datetime
from typing import get_args
from uuid import UUID

from aiogram.types import Message
from pydantic import SecretStr
from sqlalchemy import text

from app.appearance import Appearance
from app.bot.dialog import Dialog, rows
from app.bot.payment_views import DIGITS, heading, line, money, phrase, table
from app.bot.ton_customer import _time
from app.bot.views import View, choice
from app.orders import Stage
from app.service_sales import committed, price_for_units
from app.service_settings import (
    Service,
    Versioned,
    change_settings,
    load_settings,
    settings_for,
    trial_owner,
)
from app.shop import ConflictError, Shop, Snapshot, _clean
from app.wallet import _now

_SERVICES: dict[str, Service] = {"sa_" + k: k for k in get_args(Service)}
_LIST = {"sa_orders": None, "sa_pending": "unknown", "sa_failed": "failed"}
_BACK = "service_admin_back"
_CANCEL = "service_admin_cancel"


def back(d: Dialog) -> None:
    step = d.service_admin
    if not d.service_admin_key:
        d.start("manage")
    elif step in {"home", "done"}:
        d.start("service_admin")
    else:
        d.service_admin = (
            step.removeprefix("detail:") if step.startswith("detail:") else "home"
        )
        d.service_admin_reason = ""
        d.service_admin_revision = 0
        d.service_admin_id = None


def _keys(
    view: View, app: Appearance, *keys: str, url: str = "", code: str = ""
) -> View:
    buttons = [*keys]
    if code:
        buttons.append("sa_copy")
    if url:
        buttons.append("sa_web")
    for row in rows(app, [k for k in buttons if app.buttons[k].visible]):
        view.keys.append(
            [
                choice(
                    app.buttons[k],
                    k,
                    url=url if k == "sa_web" else "",
                    copy_value=code if k == "sa_copy" else "",
                )
                for k in row
            ]
        )
    return view


def _number(value: int) -> str:
    return f"{value:,}".translate(DIGITS)


def _units(app: Appearance, service: Service, value: int) -> str:
    key = {
        "premium": "sa_months",
        "reaction": "sv_quantity_stars",
    }.get(service, "sv_quantity_" + service)
    return phrase(app, key, number=_number(value)).plain


def _provider(app: Appearance, name: str) -> str:
    key = {"trial-a": "sa_first", "trial-b": "sa_second"}.get(name)
    if not key:
        raise ValueError("Unknown provider")
    return phrase(app, key).plain


@dataclass(frozen=True)
class Overview:
    current: Versioned
    available: int
    held: int
    delivered: int
    unknown: int
    failed: int
    at: datetime


async def _overview(shop: Shop, actor: int, service: Service) -> Overview:
    async with shop.engine.begin() as db:
        await trial_owner(shop, db, actor)
        current = await load_settings(db, service)
        used = await committed(db, service)
        row = (
            await db.execute(
                text("""
            SELECT coalesce(sum(s.units) FILTER (WHERE o.state='delivered'),0) AS sold,
                   count(*) FILTER (WHERE o.state='unknown') AS pending,
                   count(*) FILTER (WHERE o.state='failed') AS errors
            FROM shop.service_sales s JOIN shop.orders o ON o.id=s.order_id
            WHERE s.service=:service AND o.sandbox
        """),
                {"service": service},
            )
        ).one()
        sold = int(row.sold)
        return Overview(
            current,
            max(0, current.value.stock - used),
            used - sold,
            sold,
            row.pending,
            row.errors,
            await _now(db),
        )


def _summary(
    app: Appearance,
    name: str,
    service: Service,
    info: Overview,
    url: str,
    details: bool,
) -> View:
    policy = info.current.value
    available = _units(app, service, info.available)
    if not details:
        view = heading(app, "sa_header", title=name)
        table(
            view,
            app,
            ("sa_sale", phrase(app, "sa_on" if policy.enabled else "sa_off").plain),
            ("sa_provider", _provider(app, policy.provider)),
            ("sa_available", available),
            ("sa_wait", phrase(app, "sa_count", count=_number(info.unknown)).plain),
            ("sa_errors", phrase(app, "sa_count", count=_number(info.failed)).plain),
        )
        keys = ["sa_orders", "sa_stock", "service_admin_editor"]
        if policy.enabled:
            keys.append("service_admin_pause")
        return _keys(view, app, *keys, _BACK, url=url)

    view = heading(app, "sa_stock")
    table(
        view,
        app,
        ("sa_service", name),
        ("sa_capacity", _units(app, service, policy.stock)),
        ("sa_sold", _units(app, service, info.delivered)),
        ("sa_held", _units(app, service, info.held)),
        ("sa_available", available),
        ("sa_unit", money(policy.unit_cost, app)),
        ("sa_fee", money(policy.fee, app)),
    )
    if policy.enabled:
        units = policy.min_units
        if service == "premium":
            units = next(n for n in (3, 6, 12) if units <= n <= policy.max_units)
        if units > info.available:
            line(view, app, "sa_short")
        else:
            try:
                total = price_for_units(service, units, policy)
            except ValueError:
                line(view, app, "sa_no_price")
            else:
                table(
                    view,
                    app,
                    ("sa_example", _units(app, service, units)),
                    ("sa_price", money(total, app)),
                )
    table(view, app, ("sa_at", _time(info.at)))
    return _keys(view, app, _BACK, url=url)


@dataclass(frozen=True)
class Entry:
    id: UUID
    state: str
    created_at: datetime
    at: datetime
    total: int
    units: int
    revision: int
    provider: str
    reason: str


async def _entry(
    shop: Shop,
    actor: int,
    service: Service,
    state: str | None,
    page: int,
    key: UUID | None,
) -> tuple[Entry | None, bool]:
    async with shop.engine.begin() as db:
        await trial_owner(shop, db, actor)
        items = (
            (
                await db.execute(
                    text("""
            SELECT o.id,o.state,o.created_at,e.at,o.total,s.units,s.revision,
                   p.value->>'provider' AS provider,e.reason
            FROM shop.service_sales s JOIN shop.orders o ON o.id=s.order_id
            JOIN shop.service_settings p ON p.service=s.service AND p.revision=s.revision
            JOIN shop.order_events e ON e.order_id=o.id AND e.state=o.state
            WHERE s.service=:service AND o.sandbox
              AND (CAST(:state AS text) IS NULL OR o.state=:state)
              AND (CAST(:id AS uuid) IS NULL OR o.id=:id)
            ORDER BY o.created_at DESC,o.id DESC LIMIT 2 OFFSET :offset
        """),
                    {"service": service, "state": state, "id": key, "offset": page - 1},
                )
            )
            .mappings()
            .all()
        )
        return (Entry(**items[0]), len(items) > 1) if items else (None, False)


async def _orders(
    shop: Shop,
    actor: int,
    d: Dialog,
    app: Appearance,
    name: str,
    service: Service,
    action: str,
    msg: Message | None,
    url: str,
) -> View:
    if action in _LIST:
        d.service_admin = action
        d.service_admin_page = 1
        d.service_admin_id = None
    elif action == "sa_find":
        d.service_admin = "find"
        d.service_admin_id = None
    if d.service_admin == "find":
        if msg is None:
            return _keys(heading(app, "sa_query"), app, _BACK)
        try:
            key = UUID((msg.text or "").strip())
        except ValueError:
            return _keys(heading(app, "sa_invalid"), app, _BACK)
        d.service_admin_id = key
        d.service_admin_page = 1
        d.service_admin = "detail:sa_orders"
    elif action == "sa_detail" and d.service_admin in _LIST:
        d.service_admin = "detail:" + d.service_admin
    elif action == "sa_next":
        d.service_admin_page += 1
    elif action == "sa_prev":
        d.service_admin_page = max(1, d.service_admin_page - 1)

    detail = d.service_admin.startswith("detail:")
    if detail and d.service_admin_id is None:
        raise ValueError("Missing order")
    if detail:
        item, more = await _entry(shop, actor, service, None, 1, d.service_admin_id)
        view = heading(app, "sa_lookup")
        buttons = []
    else:
        item, more = await _entry(
            shop, actor, service, _LIST[d.service_admin], d.service_admin_page, None
        )
        view = heading(app, "sa_list", title=name)
        if d.service_admin != "sa_orders":
            table(view, app, ("sa_filtered", phrase(app, d.service_admin).plain))
        buttons = [k for k in _LIST if k != d.service_admin]
        buttons.append("sa_find")
        if d.service_admin_page > 1:
            buttons.append("sa_prev")
        if more:
            buttons.append("sa_next")
    d.service_admin_id = item.id if item else None
    if item is None:
        line(view, app, "sa_empty")
        if detail:
            d.service_admin = "find"
            line(view, app, "sa_query")
        return _keys(view, app, *buttons, _BACK)
    state = Stage(item.state)
    status = "sa_failed_state" if state == Stage.FAILED else "sa_" + state
    units = _units(app, service, item.units)
    table(
        view,
        app,
        ("sv_code", str(item.id)),
        ("sa_state", phrase(app, status).plain),
        ("sa_product", units),
        ("sa_when", _time(item.created_at)),
    )
    if detail:
        held = state in {Stage.RESERVED, Stage.UNKNOWN}
        table(
            view,
            app,
            ("sa_service", name),
            ("sa_provider", _provider(app, item.provider)),
            ("sa_revision", _number(item.revision)),
            ("sa_hold" if held else "sa_amount", money(item.total, app)),
            ("sa_updated", _time(item.at)),
        )
        if held:
            table(view, app, ("sa_held_units", units))
        if state == Stage.UNKNOWN:
            line(view, app, "sa_no_retry")
        elif state == Stage.FAILED:
            line(
                view,
                app,
                {"preflight_failed": "sa_preflight", "rejected": "sa_rejected"}.get(
                    item.reason, "sa_other_error"
                ),
            )
        if action == "sa_check":
            line(view, app, "sa_read")
        if held:
            buttons.append("sa_check")
    else:
        buttons.append("sa_detail")
    return _keys(
        view,
        app,
        *buttons,
        _BACK,
        url=url + "/orders" if url else "",
        code=str(item.id),
    )


async def _pause(
    shop: Shop,
    actor: int,
    d: Dialog,
    app: Appearance,
    name: str,
    service: Service,
    action: str,
    msg: Message | None,
    data_key: SecretStr,
) -> View:
    current = await settings_for(shop, actor, service)
    if (
        action == "service_admin_pause"
        and d.service_admin == "home"
        and current.value.enabled
    ):
        d.service_admin = "reason"
        d.service_admin_revision = current.revision
        d.service_admin_reason = ""
    if d.service_admin == "reason" and action != "service_admin_confirm":
        if msg is None:
            return _keys(heading(app, "sa_reason", "sa_warn", title=name), app, _CANCEL)
        try:
            reason = _clean(msg.text or "", 1, 160)
            if "trial_" in reason.lower():
                raise ValueError("Private data")
        except ValueError:
            return _keys(heading(app, "sa_bad_reason"), app, _CANCEL)
        d.service_admin_reason = reason
        d.service_admin = "confirm"
    if d.service_admin == "confirm" and action != "service_admin_confirm":
        view = heading(app, "sa_confirm", "sa_warn")
        table(
            view,
            app,
            ("sa_service", name),
            ("sa_revision", _number(d.service_admin_revision)),
            ("sa_why", d.service_admin_reason),
        )
        return _keys(view, app, "service_admin_confirm", _CANCEL)

    if (
        d.service_admin != "confirm"
        or not d.service_admin_reason
        or d.service_admin_revision != current.revision
        or not current.value.enabled
    ):
        raise ConflictError
    await change_settings(
        shop,
        actor,
        service,
        current.revision,
        current.value.model_copy(update={"enabled": False}),
        d.service_admin_reason,
        confirmed=True,
        data_key=data_key,
    )
    d.service_admin = "done"
    d.service_admin_reason = ""
    return _keys(
        heading(app, "sa_stopped", "sa_resume", title=name), app, "sa_pending", _BACK
    )


async def render(
    shop: Shop,
    actor: int,
    d: Dialog,
    snap: Snapshot,
    action: str,
    msg: Message | None,
    data_key: SecretStr,
    panel_url: str,
) -> View:
    app = snap.appearance
    url = panel_url + "#services" if panel_url.startswith("https://") else ""
    try:
        if (
            not actor
            or not actor
            == snap.policy.owner_id
            == snap.trial_owner_id
            == shop.trial_owner_id
        ):
            raise PermissionError
        if action in _SERVICES:
            d.start("service_admin")
            d.service_admin_key = action
            d.service_admin = "home"
        if d.service_admin_key not in _SERVICES:
            return _keys(
                heading(app, "sa_home", "sa_intro"),
                app,
                *_SERVICES,
                "service_admin_editor",
                _BACK,
                url=url,
            )
        service = _SERVICES[d.service_admin_key]
        name = phrase(app, "sv_name_" + service).plain
        if url:
            url += "/" + service
        if d.service_admin in {"reason", "confirm"} or action in {
            "service_admin_pause",
            "service_admin_confirm",
        }:
            return await _pause(
                shop, actor, d, app, name, service, action, msg, data_key
            )
        if (
            action in _LIST
            or d.service_admin.removeprefix("detail:") in _LIST
            or d.service_admin == "find"
        ):
            return await _orders(shop, actor, d, app, name, service, action, msg, url)
        if action == "sa_stock":
            d.service_admin = "stock"
        return _summary(
            app,
            name,
            service,
            await _overview(shop, actor, service),
            url,
            d.service_admin == "stock",
        )
    except ConflictError:
        result = "sa_conflict"
    except (ValueError, PermissionError):
        result = "sa_unavailable"
    d.start("service_admin")
    return _keys(heading(app, result), app, _BACK)
