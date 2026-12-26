"""عملیات روزانه مالک. بررسی وضعیت فقط از دفتر ثبت می‌خواند."""

import re
from dataclasses import replace

from aiogram.types import Message

from app import ton_admin
from app.appearance import Appearance
from app.bot.dialog import Dialog, rows
from app.bot.payment_views import DIGITS, heading, line, money, phrase, table
from app.bot.ton_customer import _quantity, _time
from app.bot.views import View, choice
from app.shop import ConflictError, Shop, Snapshot, _clean
from app.ton_reports import summary
from app.ton_runtime import SALE_WALLET, TonRuntime
from app.ton_settings import Versioned, change_settings, settings_for

_ORDERS = {"ta_orders", "ta_all", "ta_pending"}
_DEPOSITS = {"ta_issues", "ta_review", "ta_invoices"}
_STATUS = {
    "reserved": "ton_status_reserved",
    "delivered": "ton_status_delivered",
    "failed": "ton_status_failed",
    "unknown": "ton_status_unknown",
    "amount": "ta_wrong_amount",
}


def _keys(v: View, app: Appearance, *keys: str, url: str = "", **copies: str) -> View:
    for group in rows(app, [k for k in (*keys, *copies) if app.buttons[k].visible]):
        v.keys.append(
            [
                replace(
                    choice(app.buttons[k], k, url=url if k == "ta_web" else ""),
                    copy_text=copies.get(k, ""),
                )
                for k in group
            ]
        )
    return v


def _coins(app: Appearance, nano: int) -> str:
    return phrase(app, "ton_unit", number=_quantity(nano)).plain


def _state(app: Appearance, status: str) -> str:
    return phrase(app, _STATUS.get(status, "ta_" + status)).plain


def _pause(d: Dialog, app: Appearance, msg: Message | None) -> View:
    d.ton_admin = "reason"
    d.ton_admin_reason = ""
    if msg is not None:
        try:
            d.ton_admin_reason = _clean(msg.text or "", 1, 160)
        except ValueError:
            return _keys(heading(app, "ta_reason_bad"), app, "ta_cancel")
        d.ton_admin = "confirm"
        v = heading(app, "ta_verify", "ta_warning")
        table(v, app, ("ta_why", d.ton_admin_reason))
        return _keys(v, app, "ta_stop", "ta_cancel")
    return _keys(heading(app, "ta_reason", "ta_warning"), app, "ta_cancel")


async def _stop(shop: Shop, actor: int, d: Dialog, current: Versioned) -> str:
    if (
        d.ton_admin != "confirm"
        or not d.ton_admin_reason
        or current.revision != d.ton_admin_revision
        or not current.value.sale_enabled
    ):
        return "ta_conflict"
    try:
        await change_settings(
            shop,
            actor,
            current.revision,
            current.value.model_copy(update={"sale_enabled": False}),
            d.ton_admin_reason,
            confirmed=True,
        )
    except ConflictError:
        return "ta_conflict"
    return "ta_done"


async def _overview(
    shop: Shop,
    actor: int,
    app: Appearance,
    current: Versioned,
    runtime: TonRuntime | None,
    *,
    details: bool,
) -> View:
    s = current.value
    totals = await summary(shop, actor, SALE_WALLET)
    v = heading(app, "ta_stock" if details else "ta_header", "ta_demo")
    keys = []
    if details:
        table(
            v,
            app,
            ("ta_units", _coins(app, totals.stock.nano)),
            ("ta_held", _coins(app, totals.stock.held)),
            ("ta_buffer", _coins(app, s.reserve_nano)),
        )
    else:
        queue = await ton_admin.deposits(shop, actor, size=1, state="review")
        table(
            v,
            app,
            ("ta_sales", phrase(app, "ta_on" if s.sale_enabled else "ta_off").plain),
            (
                "ta_charge",
                phrase(app, "ta_on" if s.deposit_enabled else "ta_off").plain,
            ),
            ("ta_wait", str(totals.pending).translate(DIGITS)),
            ("ta_mismatch", str(queue.total).translate(DIGITS)),
        )
        keys.extend(["ta_orders", "ta_issues", "ta_stock", "ta_editor"])
    table(v, app, ("ta_sellable", _coins(app, totals.available)))
    if not totals.matches:
        line(v, app, "pay_mismatch")
    if totals.low_stock:
        line(v, app, "ta_short")
    rates = None
    if runtime and s.pricing:
        try:
            rates = runtime.sales.rates.current(s.pricing)
        except ValueError:
            rates = None
    if rates is None:
        line(v, app, "ta_no_rate")
    else:
        table(
            v,
            app,
            ("ta_latest", _time(min(rates.wallet.received_at, rates.swap.received_at))),
        )
        if details:
            table(
                v,
                app,
                (
                    "ta_wallet",
                    phrase(
                        app, "ta_usdt", number=format(rates.wallet.value, "f")
                    ).plain,
                ),
                (
                    "ta_tether",
                    phrase(
                        app,
                        "acct_unit",
                        number=format(rates.swap.value, ",f")
                        .translate(DIGITS)
                        .replace(".", "٫"),
                    ).plain,
                ),
            )
    if s.sale_enabled:
        keys.append("ta_pause")
    return _keys(v, app, *keys, "ta_back")


def _order(v: View, app: Appearance, item: ton_admin.OrderRow) -> dict[str, str]:
    table(
        v,
        app,
        ("ton_order_id", str(item.id)),
        ("ta_status", _state(app, item.state)),
        ("ta_when", _time(item.at)),
        ("ton_receive", _coins(app, item.nano)),
        ("ta_amount", money(item.total, app)),
    )
    copies = {"ta_copy": str(item.id)}
    if item.state == "unknown":
        line(v, app, "ta_no_send")
    if item.paid is not None:
        table(v, app, ("ton_paid", money(item.paid, app)))
    if item.cost is not None and item.fee is not None and item.profit is not None:
        table(
            v,
            app,
            ("ta_cost", money(item.cost, app)),
            ("ta_fee", money(item.fee, app)),
            ("ta_profit", money(item.profit, app)),
            details="ton_details",
        )
    if item.receipt:
        table(v, app, ("ton_tx_id", item.receipt))
        copies["ta_tx"] = item.receipt
    return copies


def _deposit(v: View, app: Appearance, item: ton_admin.DepositRow) -> dict[str, str]:
    table(v, app, ("ta_status", _state(app, item.state)), ("ta_when", _time(item.at)))
    copies = {}
    if item.invoice_id:
        table(v, app, ("ta_invoice", str(item.invoice_id)))
        copies["ta_copy"] = str(item.invoice_id)
    if item.tx:
        table(v, app, ("ton_tx_id", item.tx))
        copies["ta_tx"] = item.tx
    if item.expected_nano is not None:
        table(v, app, ("ta_expect", _coins(app, item.expected_nano)))
    if item.nano is not None:
        table(v, app, ("ton_received", _coins(app, item.nano)))
    if item.state == "credited" and item.amount is not None:
        table(v, app, ("gw_credit", money(item.amount, app)))
    elif item.state not in {"open", "expired"}:
        line(v, app, "ta_no_credit")
    return copies


async def _list(
    shop: Shop,
    actor: int,
    d: Dialog,
    app: Appearance,
    url: str,
    action: str,
    msg: Message | None,
) -> View:
    mode = d.ton_admin
    searching = mode.startswith("find:")
    group = mode.removeprefix("find:")
    order = group in _ORDERS
    if action == "ta_find" or searching:
        d.ton_admin = "find:" + group
        if not msg:
            return _keys(
                heading(app, "ta_search_order" if order else "ta_search_deposit"),
                app,
                "ta_back",
            )
        query = (msg.text or "").strip()
        if not re.fullmatch(
            r"[a-fA-F0-9]{8}-(?:[a-fA-F0-9]{4}-){3}[a-fA-F0-9]{12}|[a-fA-F0-9]{64}",
            query,
        ):
            return _keys(heading(app, "ta_bad_id"), app, "ta_back")
        d.ton_admin = group = "ta_all" if order else "ta_invoices"
        d.ton_admin_query = query
        d.ton_admin_page = 1
    if action == "ta_next":
        d.ton_admin_page += 1
    elif action == "ta_prev":
        d.ton_admin_page = max(1, d.ton_admin_page - 1)
    page, q = d.ton_admin_page, d.ton_admin_query
    if action == "ta_check" and d.ton_admin_current:
        page, q = 1, d.ton_admin_current
        group = "ta_all" if order else "ta_invoices"
    v = heading(app, group, "ta_demo")
    keys = ["ta_pending", "ta_all"] if order else ["ta_review", "ta_invoices"]
    copies = {}
    if order:
        orders = await ton_admin.orders(
            shop,
            actor,
            page=page,
            size=1,
            q=q,
            state="unknown" if group == "ta_pending" else "",
        )
        total = orders.total
        if orders.items:
            copies = _order(v, app, orders.items[0])
    else:
        deposits = await ton_admin.deposits(
            shop,
            actor,
            page=page,
            size=1,
            q=q,
            state="review" if group in {"ta_issues", "ta_review"} else "",
        )
        total = deposits.total
        if deposits.items:
            copies = _deposit(v, app, deposits.items[0])
    d.ton_admin_current = (
        copies.get("ta_copy", "")
        if order
        else copies.get("ta_tx") or copies.get("ta_copy", "")
    )
    if not copies:
        line(v, app, "ta_empty")
    else:
        if action == "ta_check":
            line(v, app, "ta_read")
        keys.append("ta_check")
        if url:
            keys.append("ta_web")
    if page > 1:
        keys.append("ta_prev")
    if page < total:
        keys.append("ta_next")
    return _keys(v, app, *keys, "ta_find", "ta_back", url=url, **copies)


async def render(
    shop: Shop,
    actor: int,
    d: Dialog,
    snap: Snapshot,
    action: str,
    msg: Message | None,
    runtime: TonRuntime | None,
    panel_url: str,
) -> View:
    app = snap.appearance
    if actor != snap.policy.owner_id or not actor or actor != shop.trial_owner_id:
        return _keys(heading(app, "ton_off"), app, "ta_back")
    url = panel_url + "#ton" if panel_url.startswith("https://") else ""
    try:
        current = await settings_for(shop, actor)
        if action == "ta_stop":
            result = await _stop(shop, actor, d, current)
            d.start("ton_admin")
            d.ton_admin = "result"
            return _keys(heading(app, result), app, "ta_back")
        if action == "ta_pause":
            d.ton_admin_revision = current.revision
            return _pause(d, app, None)
        if d.ton_admin in {"confirm", "reason"}:
            return _pause(d, app, msg)
        if action in _ORDERS | _DEPOSITS | {"ta_stock"}:
            d.start("ton_admin")
            d.ton_admin = action
        if d.ton_admin.removeprefix("find:") in _ORDERS | _DEPOSITS:
            return await _list(shop, actor, d, app, url, action, msg)
        return await _overview(
            shop, actor, app, current, runtime, details=d.ton_admin == "ta_stock"
        )
    except (ValueError, PermissionError, ConflictError):
        d.start("ton_admin")
        return _keys(heading(app, "ta_unavailable"), app, "ta_back")
