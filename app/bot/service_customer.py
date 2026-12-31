"""پنج خدمت آزمایشی روی یک مسیر سفارش. هیچ ورودی به شبکه فرستاده نمی‌شود."""

from dataclasses import dataclass, replace
from datetime import datetime
from decimal import Decimal
from typing import cast, get_args
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

from aiogram.types import Message

from app import orders, service_reports, wallet
from app.appearance import Appearance
from app.bot.dialog import Dialog, rows
from app.bot.payment_views import (
    DIGITS,
    heading,
    line,
    money,
    parse_amount,
    phrase,
    table,
)
from app.bot.views import Option, View, choice
from app.customers import CustomerAction
from app.orders import Stage
from app.service_sales import Sale, Selection, TrialSales, price
from app.service_settings import Service, ServiceSettings, load_settings

FORMS = {"choose", "target", "history", "channel", "winners"}
_USER = 123456789
_CHANNEL = -1000000000042
_PRESETS = {
    "stars": (100, 250, 500),
    "premium": (3, 6, 12),
    "gift": (1, 2, 3),
    "boost": (1, 2, 5),
    "reaction": (10, 25, 50),
}


def _sample(service: str) -> str:
    return {"boost": "@demo_channel", "reaction": "t.me/demo_channel/42"}.get(
        service, "@demo_friend"
    )


def _at(value: datetime) -> str:
    return (
        value.astimezone(ZoneInfo("Asia/Tehran"))
        .strftime("%Y/%m/%d · %H:%M:%S")
        .translate(DIGITS)
    )


def matched_balance(total: int, record: dict[str, object]) -> int | None:
    """اثر خصوصی تسویه باید با سند برداشت همین سفارش منطبق باشد."""
    receipt, after = record["receipt"], record["balance_after"]
    if (
        not isinstance(receipt, bytes)
        or len(receipt) != 32
        or not any(receipt)
        or record["paid"] != total
        or type(after) is not int
    ):
        return None
    return after


def receipt_summary(
    v: View, app: Appearance, total: int, record: dict[str, object]
) -> bool:
    after = matched_balance(total, record)
    if after is None:
        return False
    table(v, app, ("sv_paid", money(total, app)), ("sv_after", money(after, app)))
    return True


def _buttons(v: View, app: Appearance, *keys: str, **copies: str) -> View:
    for group in rows(app, (k for k in (*keys, *copies) if app.buttons[k].visible)):
        v.keys.append(
            [choice(app.buttons[k], k, copy_value=copies.get(k, "")) for k in group]
        )
    return v


def _option(v: View, app: Appearance, key: str, cmd: str, suffix: str) -> None:
    if app.buttons[key].visible:
        b = choice(app.buttons[key], cmd)
        v.keys.append(
            [replace(b, title=b.title + suffix, fallback=b.fallback + suffix)]
        )


async def menu_rows(
    a: CustomerAction, app: Appearance, page: str
) -> list[list[Option]]:
    """همان منوی اصلی قبلی، با ورودی خدمت‌های فعال و تاریخچه مستقل از توقف فروش."""
    if page == "orders":
        ids = ["sv_history"] if (await service_reports.history(a, 1))[0] else []
    else:
        ids = [
            "sv_buy_" + key
            for key in get_args(Service)
            if (await load_settings(a.db, key)).value.enabled
        ]
    return _buttons(View(""), app, *ids).keys if ids else []


def return_to_quote(app: Appearance, v: View) -> None:
    v.keys = [
        [item for item in row if item.action != "ton_buy_again"] for row in v.keys
    ]
    v.keys = [row for row in v.keys if row]
    _buttons(v, app, "sv_resume")


def navigate(d: Dialog, cmd: str) -> None:
    if cmd in {"orders", "services", "home"}:
        d.start(cmd)
    elif cmd.startswith("sv_buy_"):
        d.start("services")
        d.goto("services_trial")
        d.service_key = cmd.removeprefix("sv_buy_")
        d.service_step = "choose"
    elif cmd == "sv_resume" and d.ton_step == "credited":
        key = d.service_id
        d.start("services")
        d.goto("services_trial")
        d.service_id = key
        d.service_step = "resume"
    elif cmd == "sv_history":
        d.start("orders")
        d.goto("services_trial")
        d.service_step = "history"
    elif cmd.startswith("sv."):
        d.service_id = UUID(cmd[3:])
        d.service_step = "track"
    elif cmd in {"sv_prev", "sv_next"}:
        d.service_page = max(1, d.service_page + (1 if cmd == "sv_next" else -1))
    elif cmd in {"cancel", "sv_cancel"}:
        if d.service_id:
            d.service_step = "cancel"
        else:
            d.start("services")
    elif cmd in {"sv_back", "back"}:
        if d.service_step in {"choose", "blocked", "history"}:
            d.back()
        else:
            d.service_step = {
                "target": "choose",
                "verify": "target",
                "short": "edit_target",
                "edit": "quote",
                "credit": "renew",
            }.get(d.service_step, "history")
    elif cmd in {
        "sv_edit_product",
        "sv_edit_target",
        "sv_edit",
        "sv_credit",
        "sv_renew",
    }:
        d.service_step = cmd.removeprefix("sv_")


def unavailable(app: Appearance, key: str = "sv_problem") -> View:
    return _buttons(heading(app, key), app, "orders", "services")


@dataclass
class Flow:
    a: CustomerAction
    d: Dialog
    app: Appearance
    sales: TrialSales

    def product(self, item: Selection) -> str:
        if item.gift:
            return phrase(self.app, "sv_gift_" + str(item.gift)).plain
        return phrase(
            self.app,
            "sv_quantity_" + item.service,
            number=str(item.units).translate(DIGITS),
        ).plain

    def destination(self, item: Selection) -> str:
        if item.peer == self.a.profile.user_id:
            return phrase(self.app, "sv_target_self").plain
        return _sample(item.service)

    def selection(self, k: Service, n: int) -> Selection:
        channel = k in {"boost", "reaction"}
        user = (
            self.a.profile.user_id
            if self.d.service_self
            else _USER + int(self.a.profile.user_id == _USER)
        )
        return Selection(
            service=k,
            units=1 if k == "gift" else n,
            peer=_CHANNEL if channel else user,
            post=42 if k == "reaction" else None,
            gift=n if k == "gift" else None,
        )

    def choose(
        self, k: Service, p: ServiceSettings, funds: int, cmd: str, raw: str | None
    ) -> View | None:
        app, d = self.app, self.d
        if cmd.startswith("sv_pick_") or raw is not None:
            n = parse_amount(
                cmd.removeprefix("sv_pick_")
                if cmd.startswith("sv_pick_")
                else raw or ""
            )
            if k in {"premium", "gift"} and (n not in _PRESETS[k] or raw is not None):
                d.hint = "sv_invalid_units"
            elif p.min_units <= (1 if k == "gift" else n) <= p.max_units:
                selected = self.selection(k, n)
                d.service_units, d.service_gift = selected.units, selected.gift
                d.service_step = "target"
                return None
            else:
                d.hint = "sv_invalid_units"
        v = heading(app, "sv_buy_" + k, "sv_select_" + k)
        table(v, app, ("ton_available", money(funds, app)))
        if k not in {"premium", "gift"}:
            line(
                v,
                app,
                "sv_limits",
                minimum=str(p.min_units).translate(DIGITS),
                maximum=str(p.max_units).translate(DIGITS),
            )
        line(v, app, "sv_trial", footer=True)
        for value in _PRESETS[k]:
            item = self.selection(k, value)
            if not p.min_units <= item.units <= p.max_units:
                continue
            try:
                total = price(item, p)
            except ValueError:
                continue
            _option(
                v,
                app,
                "sv_option",
                "sv_pick_" + str(value),
                " · " + self.product(item) + " · " + money(total, app),
            )
        if k in {"premium", "gift"} and not v.keys:
            return unavailable(app, "sv_fee_high")
        return _buttons(v, app, "sv_back")

    def verify(self, item: Selection, cmd: str, raw: str | None) -> View | None:
        app, d = self.app, self.d
        user = item.service not in {"boost", "reaction"}
        if d.service_step == "target":
            sample = _sample(item.service)
            if (cmd == "sv_self" and user) or raw == sample:
                d.service_self = cmd == "sv_self"
                item = self.selection(item.service, item.gift or item.units)
                d.service_step = "verify"
            else:
                if raw is not None:
                    d.hint = "sv_invalid_target"
                v = heading(app, "sv_pick_target")
                table(v, app, ("sv_product", self.product(item)))
                prompt = {"reaction": "post", "boost": "channel"}.get(
                    item.service, "user"
                )
                line(v, app, "sv_target_" + prompt, reference=sample)
                if user:
                    _buttons(v, app, "sv_self")
                return _buttons(v, app, "sv_back", "sv_cancel", sv_copy_target=sample)
        if d.service_step == "verify" and cmd != "sv_quote":
            v = heading(app, "sv_verify")
            table(
                v,
                app,
                ("sv_product", self.product(item)),
                ("sv_target", self.destination(item)),
            )
            return _buttons(v, app, "sv_quote", "sv_back", "sv_cancel")
        return None

    async def history(self, raw: str | None) -> View:
        d, app = self.d, self.app
        if raw is not None:
            try:
                d.service_id = UUID(raw)
                return await self.track()
            except (ValueError, PermissionError):
                d.service_id = None
                d.hint = "sv_missing"
        entries, more = await service_reports.history(self.a, d.service_page)
        v = heading(app, "sv_history", "sv_find" if entries else "sv_empty")
        for key, service, total, state in entries:
            line(
                v,
                app,
                "acct_entry",
                method=phrase(app, "sv_name_" + service).plain,
                amount=money(total, app),
                status=phrase(app, "ton_status_" + state).plain,
            )
            _option(v, app, "sv_open", "sv." + key.hex, " · " + key.hex[:8])
        pages = (["sv_prev"] if d.service_page > 1 else []) + (
            ["sv_next"] if more else []
        )
        return _buttons(v, app, *pages, "sv_back")

    async def track(self, *, accepted: bool = False) -> View:
        app, d = self.app, self.d
        if not d.service_id:
            raise PermissionError
        sale = await self.sales.read(self.a, d.service_id)
        order = sale.order
        if order.state not in {
            Stage.RESERVED,
            Stage.UNKNOWN,
            Stage.DELIVERED,
            Stage.FAILED,
        }:
            raise PermissionError
        record = await service_reports.tracking(self.a, d.service_id)
        if not isinstance(record["at"], datetime):
            return unavailable(app)
        step = {
            Stage.RESERVED: "saved" if accepted else "waiting",
            Stage.UNKNOWN: "unknown",
            Stage.DELIVERED: "receipt",
            Stage.FAILED: "failed",
        }[order.state]
        d.service_step = step
        v = heading(app, "sv_" + step)
        table(
            v,
            app,
            ("sv_product", self.product(sale.item)),
            ("sv_target", self.destination(sale.item)),
        )
        if step == "receipt" and not receipt_summary(v, app, order.total, record):
            return unavailable(app)
        table(v, app, ("sv_time", _at(record["at"])), ("sv_code", str(order.id)))
        if step == "failed":
            line(v, app, "sv_released")
        elif step != "receipt":
            table(v, app, ("ton_hold", money(order.total, app)))
            line(v, app, "sv_pending")
            _buttons(v, app, "sv_track" if accepted else "sv_check")
        _buttons(v, app, sv_copy_code=str(order.id), sv_copy_amount=str(order.total))
        return _buttons(v, app, "sv_history", "home")

    def quote(self, sale: Sale, funds: int) -> View:
        app, d = self.app, self.d
        order, p = sale.order, sale.policy
        if funds < order.total:
            d.service_step = "short"
            v = heading(app, "sv_short")
            table(
                v,
                app,
                ("sv_amount", money(order.total, app)),
                ("ton_available", money(funds, app)),
            )
            line(v, app, "sv_shortfall", amount=money(order.total - funds, app))
            return _buttons(v, app, "sv_credit", "sv_back", "sv_cancel")
        d.service_step = "quote"
        v = heading(
            app, "sv_invoice", title=phrase(app, "sv_name_" + sale.item.service).plain
        )
        # Round only the order total. Show the exact price per unit.
        scaled = p.unit_cost * (10_000 + p.markup_bps)
        unit = (
            format(Decimal(scaled) / 10_000, ",f").translate(DIGITS).replace(".", "٫")
        )
        table(
            v,
            app,
            ("sv_product", self.product(sale.item)),
            ("sv_target", self.destination(sale.item)),
            ("sv_unit", phrase(app, "acct_unit", number=unit).plain),
            *([("sv_markup", money(p.markup_toman, app))] if p.markup_toman else []),
            ("sv_fee", phrase(app, "sv_shop_fee").plain),
            ("sv_balance", money(funds - order.total, app)),
            ("sv_until", _at(order.expires_at)),
            ("sv_amount", money(order.total, app)),
        )
        line(v, app, "sv_explain", details="sv_details")
        line(v, app, "sv_trial", footer=True)
        _buttons(
            v,
            app,
            sv_copy_amount=str(order.total),
            sv_copy_target=self.destination(sale.item),
        )
        return _buttons(v, app, "sv_confirm", "sv_edit", "sv_cancel")

    async def process(self, cmd: str, msg: Message | None) -> View:
        d, app = self.d, self.app
        raw = (
            None
            if msg is None
            else (msg.text or "").strip()
            if not msg.forward_origin
            else ""
        )
        if d.service_step == "history":
            return await self.history(raw)
        if d.service_step in {
            "saved",
            "waiting",
            "track",
            "receipt",
            "failed",
            "unknown",
        }:
            return await self.track()
        sale = None
        if d.service_id:
            sale = await self.sales.read(self.a, d.service_id)
            if d.service_step == "resume":
                d.service_key = sale.item.service
                d.service_units, d.service_gift = sale.item.units, sale.item.gift
                d.service_self = sale.item.peer == self.a.profile.user_id
                d.service_step = "renew"
            if sale.item.service != d.service_key:
                raise PermissionError
            if sale.order.state not in {Stage.QUOTED, Stage.EXPIRED, Stage.CANCELLED}:
                return await self.track()
            if d.service_step in {"edit_product", "edit_target", "cancel", "renew"}:
                await orders.cancel(self.a, d.service_id)
                d.service_id = None
                sale = None
                if d.service_step == "cancel":
                    d.start("services")
                    return _buttons(
                        heading(app, "sv_cancelled"), app, "services", "home"
                    )
                if d.service_step != "renew":
                    d.service_step = (
                        "choose" if d.service_step == "edit_product" else "target"
                    )
        if d.service_key not in get_args(Service):
            raise PermissionError
        k = cast(Service, d.service_key)
        version = await load_settings(self.a.db, k)
        p = version.value
        if not p.enabled:
            return unavailable(app, "sv_blocked")
        statement = await wallet.statement(self.a, sandbox=True)
        if not statement.matches:
            return unavailable(app)
        funds = statement.available
        if d.service_step == "choose":
            chosen = self.choose(k, p, funds, cmd, raw)
            if chosen:
                return chosen
            raw = None
        item = self.selection(k, d.service_gift or d.service_units)
        if d.service_step in {"target", "verify"}:
            verify = self.verify(item, cmd, raw)
            if verify:
                return verify
        if d.service_step == "credit":
            return _buttons(
                heading(app, "pay_method", "sv_trial"),
                app,
                "ton_deposit",
                "ton_invoices",
                "sv_back",
            )
        if d.service_step == "edit":
            return _buttons(
                heading(app, "sv_edit_title"),
                app,
                "sv_edit_target",
                "sv_edit_product",
                "sv_back",
                "sv_cancel",
            )
        if sale is not None and sale.item != item:
            raise PermissionError
        if sale is None:
            if cmd != "sv_quote" and d.service_step != "renew":
                raise PermissionError
            try:
                sale = await self.sales.issue(self.a, uuid4(), item)
            except ValueError:
                return unavailable(app, "sv_fee_high")
            d.service_id = sale.order.id
        if (
            sale.order.state != Stage.QUOTED
            or await wallet._now(self.a.db) >= sale.order.expires_at
        ):
            if sale.order.state == Stage.QUOTED:
                await orders.expire(self.a, sale.order)
            return _buttons(heading(app, "sv_expired"), app, "sv_renew", "sv_cancel")
        if sale.revision != version.revision:
            return _buttons(heading(app, "sv_changed"), app, "sv_renew", "sv_cancel")
        if (
            cmd == "sv_confirm"
            and d.service_step == "quote"
            and funds >= sale.order.total
        ):
            result = await self.sales.confirm(self.a, sale.order.id)
            if result == Stage.EXPIRED:
                return _buttons(
                    heading(app, "sv_expired"), app, "sv_renew", "sv_cancel"
                )
            return await self.track(accepted=result == Stage.RESERVED)
        return self.quote(sale, funds)
