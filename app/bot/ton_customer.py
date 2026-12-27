"""مراحل خرید و واریز آزمایشی. کنترل عضویت و قفل حساب در CustomerFlow است."""

from __future__ import annotations

import re
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from decimal import Decimal, localcontext
from fractions import Fraction
from html import escape
from math import ceil
from typing import TYPE_CHECKING
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

from aiogram.types import Message

from app import orders, ton_deposits, ton_history, ton_reports, wallet
from app.appearance import MESSAGES, Appearance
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
from app.bot.views import View, choice
from app.customers import CustomerAction
from app.orders import Stage
from app.shop import ConflictError, Snapshot
from app.ton_address import validate_destination
from app.ton_deposits import Outcome
from app.ton_pricing import NANO, Pricing, Quote, Rates, quote
from app.ton_sales import Sale
from app.ton_settings import load_settings
from app.ton_wallets import destination_for, invoice_address

if TYPE_CHECKING:
    from app.ton_runtime import TonRuntime

FORMS = {"amount", "budget", "address", "memo", "deposit"}
_TEHRAN = ZoneInfo("Asia/Tehran")
_INVOICE = {"invoice", "checking", "credited", "late", "review"}
_PURCHASE = {
    "quote",
    "edit",
    "saved",
    "sending",
    "receipt",
    "unknown",
    "failed",
    "track",
}


def parse_nano(text: str) -> int:
    value = text.strip().translate(
        str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩٫", "01234567890123456789.")
    )
    if not re.fullmatch(r"[0-9]{1,10}(?:\.[0-9]{1,9})?", value):
        return 0
    whole, _, fraction = value.partition(".")
    nano = int(whole) * NANO + int(fraction.ljust(9, "0"))
    return nano if 0 < nano < 2**63 else 0


def _quantity(nano: int) -> str:
    whole, part = divmod(nano, NANO)
    return f"{whole}.{part:09d}".rstrip("0").rstrip(".")


def _time(at: datetime) -> str:
    return at.astimezone(_TEHRAN).strftime("%Y/%m/%d · %H:%M:%S").translate(DIGITS)


def _back(d: Dialog) -> None:
    if d.ton_previous:
        d.ton_id, d.ton_previous = d.ton_previous, None
        d.ton_step = "quote"
        return
    if d.ton_step in {"buy", "deposit", "invoices", "blocked"}:
        d.back()
        return
    d.ton_step = {
        "amount": "buy",
        "budget": "buy",
        "summary": d.ton_mode,
        "short": d.ton_mode,
        "address": "summary",
        "memo": "address",
        "edit": "quote",
        "checking": "invoice",
        "invoice": "invoices",
        "late": "invoices",
        "review": "invoices",
    }.get(d.ton_step, "buy")


def navigate(d: Dialog, command: str) -> None:
    """Only called for the current private page, issued callback and nonce."""
    if command in {"home", "orders", "services", "topup"}:
        d.start(command)
    elif command == "ton_credit":
        d.goto("topup")
    elif command in {"ton_buy", "ton_buy_again"}:
        d.start("services")
        d.goto("ton")
        d.ton_step = "buy"
    elif command in {"ton_deposit", "ton_new", "ton_invoices"}:
        d.start("topup")
        d.goto("ton")
        d.ton_step = "invoices" if command == "ton_invoices" else "deposit"
        d.ton_id = uuid4()
    elif command in {"ton_amount", "ton_budget"}:
        d.ton_step = d.ton_mode = command.removeprefix("ton_")
        d.ton_id = uuid4()
        d.ton_address = ""
        d.ton_value = 0
    elif command == "ton_address":
        d.ton_step = "address"
    elif command in {"ton_prev", "ton_next"}:
        d.ton_page = max(1, d.ton_page + (1 if command == "ton_next" else -1))
    elif command.startswith(("to.", "ti.")):
        d.goto("ton")
        d.ton_id = UUID(command[3:])
        d.ton_step = "track" if command.startswith("to.") else "invoice"
    elif command in {"back", "ton_back"}:
        _back(d)
    elif command in {"cancel", "ton_cancel"}:
        if d.ton_previous or d.ton_step in {"quote", "edit"}:
            d.ton_step = "cancel"
        else:
            d.start(
                "topup"
                if d.ton_step in _INVOICE | {"deposit", "invoices"}
                else "services"
            )


def countdown(record: ton_deposits.Invoice, now: datetime) -> tuple[int, float]:
    """Round minutes up. Anchor updates to issuance even after a late wake or restart."""
    interval = timedelta(minutes=5)
    elapsed = max(now - record.created_at, timedelta(0))
    tick = record.created_at + (elapsed // interval + 1) * interval
    return (
        max(0, ceil((record.expires_at - now).total_seconds() / 60)),
        min(tick, record.expires_at).timestamp(),
    )


def _copies(v: View, app: Appearance, **values: str) -> None:
    buttons = [k for k, value in values.items() if value and app.buttons[k].visible]
    for row in rows(app, buttons):
        v.keys.append([choice(app.buttons[k], k, copy_value=values[k]) for k in row])


def _buttons(
    v: View,
    app: Appearance,
    *keys: str,
    suffix: str = "",
) -> View:
    visible = [
        k
        for k in keys
        if app.buttons[k].visible
        and (k.startswith("ton_") or app.buttons[k].group in {"main", "shared"})
    ]
    groups = dict.fromkeys(app.buttons[key].group for key in visible)
    for group in (
        row
        for family in groups
        for row in rows(
            app, (key for key in visible if app.buttons[key].group == family)
        )
    ):
        row = []
        for key in group:
            b = choice(app.buttons[key], key)
            if suffix:
                b = replace(b, title=b.title + suffix, fallback=b.fallback + suffix)
            row.append(b)
        v.keys.append(row)
    return v


class Interrupted(Exception):
    """Propagates through the account transaction so partial changes roll back."""

    def __init__(self, view: View):
        self.view = view
        super().__init__("TON request interrupted")


@dataclass
class _Flow:
    a: CustomerAction
    d: Dialog
    app: Appearance
    runtime: TonRuntime
    funds: int

    def buttons(self, v: View, *keys: str) -> View:
        return _buttons(v, self.app, *keys)

    def coins(self, nano: int) -> str:
        return phrase(self.app, "ton_unit", number=_quantity(nano)).plain

    def rate(self, value: Fraction) -> str:
        # Both rates are finite decimals with at most 30 digits each.
        with localcontext() as context:
            context.prec = 96
            number = format(Decimal(value.numerator) / Decimal(value.denominator), ",f")
        return phrase(
            self.app, "acct_unit", number=number.translate(DIGITS).replace(".", "٫")
        ).plain

    def _costs(self, v: View, p: Quote) -> None:
        items = []
        if p.budget is not None:
            items.append(("ton_budget_label", money(p.budget, self.app)))
        items.extend(
            [
                ("ton_receive", self.coins(p.nano)),
                ("ton_unit_price", self.rate(p.rates.selling_price(p.policy))),
            ]
        )
        if p.policy.markup_toman:
            items.append(("ton_fixed", money(p.policy.markup_toman, self.app)))
        table(v, self.app, *items, ("ton_total", money(p.total, self.app)))

    def _destination(self, v: View, sale: Sale) -> None:
        table(
            v,
            self.app,
            ("ton_target", sale.address),
            ("ton_memo", sale.memo or phrase(self.app, "ton_no_memo").plain),
        )
        _copies(v, self.app, ton_copy_address=sale.address, ton_copy_memo=sale.memo)

    def _short(self, total: int) -> View:
        self.d.ton_step = "short"
        v = heading(self.app, "ton_short")
        table(
            v,
            self.app,
            ("ton_total", money(total, self.app)),
            ("ton_available", money(self.funds, self.app)),
        )
        line(v, self.app, "ton_missing", amount=money(total - self.funds, self.app))
        return self.buttons(v, "ton_credit", "ton_back")

    async def listing(
        self, v: View, *, invoices: bool, other_orders: bool = False
    ) -> View:
        d, app = self.d, self.app
        source = self.runtime.receiver.id if invoices else self.runtime.sales.wallet
        entries, more = await ton_history.history(
            self.a, source, invoices=invoices, page=d.ton_page
        )
        if not entries and not other_orders:
            line(v, app, "ton_empty_invoices" if invoices else "ton_empty")
        link = "ton_open_invoice" if invoices else "ton_open_order"
        b = app.buttons[link]
        for row in entries:
            key = ("pay_" if invoices else "ton_status_") + row.state
            status = phrase(app, key).plain
            line(
                v,
                app,
                "acct_entry",
                method=self.coins(row.nano),
                amount=money(row.amount, app),
                status=status,
            )
            line(
                v,
                app,
                "ton_entry",
                reference=str(row.id)[:8],
                time=_time(row.at),
                footer=True,
            )
            if b.visible:
                suffix = " · " + str(row.id)[:8]
                item = choice(b, ("ti." if invoices else "to.") + row.id.hex)
                v.keys.append(
                    [
                        replace(
                            item,
                            title=item.title + suffix,
                            fallback=item.fallback + suffix,
                        )
                    ]
                )
        pages = (["ton_prev"] if d.ton_page > 1 else []) + (
            ["ton_next"] if more else []
        )
        if pages:
            self.buttons(v, *pages)
        if invoices:
            return self.buttons(v, "ton_new", "ton_back")
        return self.buttons(v, "services", "home")

    def _entry(self, policy: Pricing, rates: Rates, error: str = "") -> View:
        d, app = self.d, self.app
        v = heading(
            app, "ton_buy" if d.ton_step == "buy" else "ton_" + d.ton_step + "_title"
        )
        if error:
            line(v, app, error)
        line(v, app, "ton_" + d.ton_step + "_help")
        table(
            v,
            app,
            ("ton_unit_price", self.rate(rates.selling_price(policy))),
            ("ton_rate_time", _time(min(rates.wallet.as_of, rates.swap.as_of))),
            ("ton_available", money(self.funds, app)),
        )
        if policy.markup_toman:
            table(v, app, ("ton_fixed", money(policy.markup_toman, app)))
        line(v, app, "ton_test", footer=True)
        if d.ton_step == "buy":
            return self.buttons(v, "ton_amount", "ton_budget", "ton_back")
        line(
            v,
            app,
            "ton_bounds",
            minimum=self.coins(policy.min_nano),
            maximum=self.coins(min(policy.max_nano, rates.max_nano)),
        )
        return self.buttons(v, "ton_back", "ton_cancel")

    def _draft_address(self) -> str:
        return self.runtime.sales.data.decrypt(
            bytes.fromhex(self.d.ton_address),
            purpose=f"ton-draft:{self.d.ton_id}",
            user_id=self.a.profile.user_id,
        )

    def _destination_form(self, p: Quote, raw: str | None) -> View:
        d, app = self.d, self.app
        if d.ton_step == "address":
            if raw is not None:
                try:
                    validate_destination(raw, "", testnet=True)
                except ValueError:
                    d.hint = "ton_bad_address"
                else:
                    d.ton_address = self.runtime.sales.data.encrypt(
                        raw,
                        purpose=f"ton-draft:{d.ton_id}",
                        user_id=self.a.profile.user_id,
                    ).hex()
                    d.ton_step = "memo"
            if d.ton_step == "address":
                v = heading(app, "ton_target", "ton_target_help")
                table(v, app, ("ton_receive", self.coins(p.nano)))
                line(v, app, "ton_irreversible", footer=True)
                return self.buttons(v, "ton_back", "ton_cancel")
        v = heading(app, "ton_memo", "ton_memo_help")
        address = self._draft_address()
        table(v, app, ("ton_target", address))
        return self.buttons(v, "ton_skip", "ton_back", "ton_cancel")

    async def _issue(self, address: str, memo: str) -> View:
        d = self.d
        if d.ton_id is None:
            raise PermissionError
        sale = await self.runtime.sales.issue(
            self.a,
            d.ton_id,
            address=address,
            memo=memo,
            fee_nano=self.runtime.fee_nano,
            nano=d.ton_value if d.ton_mode == "amount" else None,
            budget=d.ton_value if d.ton_mode == "budget" else None,
        )
        if d.ton_previous and d.ton_previous != d.ton_id:
            old = await self.runtime.sales.read(self.a, d.ton_previous)
            if old.order.state == Stage.QUOTED:
                await orders.cancel(self.a, old.order.id)
            elif old.order.state not in {Stage.CANCELLED, Stage.EXPIRED}:
                raise ConflictError
        d.ton_previous = None
        d.ton_address = ""
        d.ton_step = "quote"
        return await self._approval(sale, "")

    async def buy(self, cmd: str, raw: str | None) -> View:
        d, app = self.d, self.app
        settings = (await load_settings(self.a.db)).value
        policy = settings.pricing
        if not settings.sale_enabled or not policy:
            raise PermissionError
        rates = self.runtime.sales.rates.current(policy)
        now = await wallet._now(self.a.db)
        rates.require_live(now, policy)
        if rates.max_nano < policy.min_nano:
            raise ConflictError
        if d.ton_step == "buy":
            return self._entry(policy, rates)
        if d.ton_step in {"amount", "budget"}:
            if raw is None:
                return self._entry(policy, rates)
            d.ton_value = (
                parse_nano(raw) if d.ton_mode == "amount" else parse_amount(raw)
            )
            if not d.ton_value:
                return self._entry(
                    policy,
                    rates,
                    "ton_bad_number" if d.ton_mode == "amount" else "ton_bad_budget",
                )
        if d.ton_mode not in {"amount", "budget"} or not d.ton_id:
            raise PermissionError
        if (
            d.ton_mode == "amount"
            and not policy.min_nano
            <= d.ton_value
            <= min(policy.max_nano, rates.max_nano)
        ) or (
            d.ton_mode == "budget"
            and (d.ton_value - policy.markup_toman) * NANO
            < policy.min_nano * rates.selling_price(policy)
        ):
            d.ton_step = d.ton_mode
            return self._entry(policy, rates, "ton_outside")
        try:
            p = quote(
                rates,
                policy,
                now,
                fee_nano=self.runtime.fee_nano,
                nano=d.ton_value if d.ton_mode == "amount" else None,
                budget=d.ton_value if d.ton_mode == "budget" else None,
            )
        except ValueError as error:
            if "Fee exceeds" in str(error) or "Insufficient profit" in str(error):
                raise
            d.ton_step = d.ton_mode
            return self._entry(policy, rates, "ton_outside")
        if p.total > self.funds:
            return self._short(p.total)
        if d.ton_step in {"amount", "budget", "summary", "short"}:
            if d.ton_previous:
                original = await self.runtime.sales.read(self.a, d.ton_previous)
                return await self._issue(original.address, original.memo)
            d.ton_step = "summary"
            v = heading(app, "ton_summary")
            self._costs(v, p)
            line(v, app, "ton_fee_note", footer=True)
            return self.buttons(v, "ton_address", "ton_back", "ton_cancel")
        if d.ton_step == "memo" and (raw is not None or cmd == "ton_skip"):
            address = self._draft_address()
            memo = "" if cmd == "ton_skip" else raw or ""
            try:
                if not memo and cmd != "ton_skip":
                    raise ValueError
                validate_destination(address, memo, testnet=True)
            except ValueError:
                d.hint = "ton_bad_memo"
            else:
                return await self._issue(address, memo)
        return self._destination_form(p, raw)

    def _expired(self, sale: Sale, *, changed: bool = False) -> View:
        d, app = self.d, self.app
        d.ton_previous, d.ton_id = sale.order.id, uuid4()
        d.ton_step = "expired"
        v = (
            heading(app, "ton_changed")
            if changed
            else heading(app, "ton_expired", "ton_expired_note")
        )
        return self.buttons(v, "ton_renew", "ton_cancel")

    async def _approval(self, sale: Sale, cmd: str) -> View:
        d, app, p = self.d, self.app, sale.price
        if sale.order.state == Stage.EXPIRED:
            return self._expired(sale)
        if sale.order.state != Stage.QUOTED:
            return await self.tracking(sale)
        now = await wallet._now(self.a.db)
        if now >= p.expires_at:
            await orders.expire(self.a, sale.order)
            return self._expired(sale)
        version = await load_settings(self.a.db)
        if not version.value.sale_enabled:
            raise PermissionError
        if sale.revision != version.revision:
            return self._expired(sale, changed=True)
        p.require_live(now)
        try:
            self.runtime.sales.rates.current(p.policy).require_live(now, p.policy)
        except ValueError:
            v = self._expired(sale, changed=True)
            line(v, app, "ton_rates_help")
            return v
        if self.runtime.fee_nano > p.fee_nano:
            v = self._expired(sale, changed=True)
            line(v, app, "ton_fee_blocked")
            return v
        if p.total > self.funds:
            return self._short(p.total)
        if cmd == "ton_confirm" and d.ton_step == "quote":
            try:
                state = await self.runtime.sales.confirm(self.a, sale.order.id)
            except (ValueError, ConflictError):
                # The risk check happens before reserve. Abort this transaction
                # even if a later constraint rejected the reservation.
                raise Interrupted(self._expired(sale, changed=True)) from None
            if state == Stage.EXPIRED:
                return self._expired(sale)
            return await self.tracking(sale, saved=True)
        if cmd == "ton_edit":
            d.ton_step = "edit"
        if d.ton_step == "edit":
            if cmd in {"ton_edit_amount", "ton_edit_address", "ton_edit_memo"}:
                d.ton_previous, d.ton_id = sale.order.id, uuid4()
                d.ton_step = (
                    d.ton_mode
                    if cmd == "ton_edit_amount"
                    else cmd.removeprefix("ton_edit_")
                )
                if d.ton_step == "memo":
                    d.ton_address = self.runtime.sales.data.encrypt(
                        sale.address,
                        purpose=f"ton-draft:{d.ton_id}",
                        user_id=self.a.profile.user_id,
                    ).hex()
                return await self.buy("", None)
            v = heading(app, "ton_edit_title")
            self._costs(v, p)
            self._destination(v, sale)
            return self.buttons(
                v, "ton_edit_amount", "ton_edit_address", "ton_edit_memo", "ton_back"
            )
        v = heading(app, "ton_quote")
        self._costs(v, p)
        line(v, app, "ton_fee_estimate", amount=money(p.fee, app))
        self._destination(v, sale)
        table(
            v,
            app,
            ("ton_available_after", money(self.funds - p.total, app)),
            ("ton_deadline", _time(p.expires_at)),
        )
        line(v, app, "ton_double_check")
        line(v, app, "ton_test", footer=True)
        _buttons(v, app, "ton_confirm", suffix=" · " + money(p.total, app))
        return self.buttons(v, "ton_edit", "ton_cancel")

    async def order(self, cmd: str) -> View:
        d = self.d
        key = d.ton_previous if d.ton_step in {"cancel", "expired"} else d.ton_id
        if key is None:
            key = d.ton_id
        if key is None:
            raise PermissionError
        sale = await self.runtime.sales.read(self.a, key)
        if sale.order.state not in {Stage.QUOTED, Stage.EXPIRED}:
            return await self.tracking(sale)
        if d.ton_step == "cancel":
            if sale.order.state == Stage.QUOTED:
                await orders.cancel(self.a, key)
            return self.cancelled()
        d.ton_mode = "amount" if sale.price.budget is None else "budget"
        d.ton_value = sale.price.budget or sale.price.nano
        if d.ton_step == "expired" and cmd == "ton_renew":
            return await self._issue(sale.address, sale.memo)
        return await self._approval(sale, cmd)

    def cancelled(self) -> View:
        self.d.start("ton")
        self.d.ton_step = "cancelled"
        return self.buttons(heading(self.app, "ton_cancelled"), "ton_buy", "home")

    async def tracking(self, sale: Sale, *, saved: bool = False) -> View:
        d, app = self.d, self.app
        info = await ton_reports.tracking(self.a, sale.order.id)
        if info.state == Stage.CANCELLED:
            return self.cancelled()
        stage = {
            Stage.RESERVED: "saved" if saved else "sending",
            Stage.UNKNOWN: "unknown",
            Stage.FAILED: "failed",
            Stage.DELIVERED: "receipt",
        }.get(info.state)
        if not stage:
            raise ConflictError
        d.ton_step = stage
        d.ton_address = ""
        d.ton_previous = None
        d.ton_id = sale.order.id
        v = heading(app, "ton_in_queue" if stage == "sending" else "ton_" + stage)
        ref = str(info.order)
        if info.state != Stage.DELIVERED:
            _copies(v, app, ton_copy_order=ref)
            table(v, app, ("ton_order_id", ref), ("ton_receive", self.coins(info.nano)))
        if info.state in {Stage.RESERVED, Stage.UNKNOWN}:
            table(v, app, ("ton_hold", money(info.total, app)))
            if stage == "sending":
                self._destination(v, sale)
            line(
                v,
                app,
                {
                    "saved": "ton_reserved",
                    "sending": "ton_wait",
                    "unknown": "ton_no_repeat",
                }[stage],
            )
            self.buttons(v, "ton_track" if saved else "ton_check")
            return self.buttons(v, "orders")
        if info.state == Stage.FAILED:
            line(v, app, "ton_released")
            table(v, app, ("ton_available", money(self.funds, app)))
        else:
            if (
                not isinstance(info.receipt, bytes)
                or len(info.receipt) != 32
                or not any(info.receipt)
                or type(info.balance_after) is not int
                or info.paid != info.total
            ):
                raise ConflictError
            table(v, app, ("ton_receive", self.coins(info.nano)))
            self._destination(v, sale)
            table(
                v,
                app,
                ("ton_paid", f"{info.total:,}".translate(DIGITS)),
                ("ton_after", money(info.balance_after, app)),
                ("ton_delivered_at", _time(info.at)),
                ("ton_order_id", ref),
            )
            _copies(v, app, ton_copy_order=ref, ton_copy_amount=str(info.total))
            table(
                v,
                app,
                (
                    "ton_unit_price",
                    self.rate(sale.price.rates.selling_price(sale.price.policy)),
                ),
                details="ton_details",
            )
        return self.buttons(v, "orders", "services")

    async def deposit(self, raw: str | None) -> View:
        d, app = self.d, self.app
        settings = (await load_settings(self.a.db)).value
        policy = settings.pricing
        low, high = settings.deposit_min_nano, settings.deposit_max_nano
        if (
            not settings.deposit_enabled
            or not policy
            or not low
            or not high
            or not d.ton_id
        ):
            raise PermissionError
        rates = self.runtime.sales.rates.current(policy)
        rates.require_live(await wallet._now(self.a.db), policy)
        high = min(high, rates.max_nano)
        if high < low:
            raise PermissionError
        if raw is not None:
            nano = parse_nano(raw)
            if not nano:
                d.hint = "ton_bad_number"
            elif not low <= nano <= high or rates.base * nano < NANO:
                d.hint = "ton_outside"
            else:
                record = await ton_deposits.invoice(
                    self.a,
                    d.ton_id,
                    await destination_for(self.a, self.runtime.receiver),
                    nano=nano,
                    market=self.runtime.sales.rates,
                )
                return await self.invoice(record, "")
        v = heading(app, "ton_deposit", "ton_deposit_help")
        table(v, app, ("ton_unit_credit", self.rate(rates.base)))
        line(v, app, "ton_bounds", minimum=self.coins(low), maximum=self.coins(high))
        line(v, app, "ton_test", footer=True)
        return self.buttons(
            v, "ton_cancel" if app.buttons["ton_cancel"].visible else "ton_back"
        )

    async def invoice(self, record: ton_deposits.Invoice, cmd: str) -> View:
        d, app = self.d, self.app
        d.ton_refresh = 0
        if (
            record.id != d.ton_id
            or record.user_id != self.a.profile.user_id
            or record.state
            not in {
                wallet.State.SETTLED,
                wallet.State.REVIEW,
                wallet.State.EXPIRED,
                wallet.State.OPEN,
            }
        ):
            raise PermissionError
        address = await invoice_address(self.a, record, self.runtime.receiver)
        note = ""
        pairs = [("ton_exact", _quantity(record.nano))]
        follow = ["ton_follow", "ton_back"]
        if record.state == wallet.State.SETTLED:
            d.ton_step = "credited"
            pairs.append(("ton_available", money(self.funds, app)))
            follow = ["ton_buy_again", "home"]
        elif record.state == wallet.State.REVIEW:
            d.ton_step, note = "review", "ton_review_note"
            review = await ton_history.latest_review(self.a, record.id)
            if review and review[0] == Outcome.AMOUNT:
                note = "ton_mismatch"
                pairs.append(("ton_received", self.coins(review[1])))
            elif review and review[0] == Outcome.LATE:
                note = "ton_late_review"
        else:
            minutes, tick = countdown(record, await wallet._now(self.a.db))
            if not minutes or record.state == wallet.State.EXPIRED:
                d.ton_step = "late"
                return self.buttons(heading(app, "ton_timeout"), "ton_new", "ton_back")
            d.ton_expires = record.expires_at.timestamp()
            d.ton_refresh = tick
            remaining = phrase(
                app, "ton_minutes", number=str(minutes).translate(DIGITS)
            )
            if cmd in {"ton_check_deposit", "ton_follow"}:
                d.ton_step, note = "checking", "ton_waiting"
                pairs.append(("ton_remaining", remaining.plain))
            else:
                d.ton_step, note = "invoice", "ton_memo_warning"
                pairs.extend(
                    [
                        ("ton_invoice_credit", money(record.amount, app)),
                        ("ton_remaining", remaining.plain),
                        ("ton_receiver", address),
                    ]
                )
            follow = ["ton_check_deposit", "ton_back"]
        v = heading(
            app, "ton_pending" if d.ton_step == "checking" else "ton_" + d.ton_step
        )
        if d.ton_step == "credited":
            line(v, app, "ton_added", amount=money(record.amount, app))
        table(v, app, *pairs, ("ton_code", record.memo))
        if d.ton_step == "invoice":
            _copies(v, app, ton_copy_address=address, ton_copy_memo=record.memo)
        else:
            _copies(v, app, ton_copy_code=record.memo)
        if note:
            line(v, app, note)
        if d.ton_step != "invoice":
            line(v, app, "ton_test", footer=True)
        return self.buttons(v, *follow)

    async def render(self, cmd: str, raw: str | None) -> View:
        d, app = self.d, self.app
        if d.ton_step == "invoices":
            return await self.listing(heading(app, "ton_invoices"), invoices=True)
        if d.ton_step in _INVOICE and d.ton_id:
            record = await ton_deposits.get_invoice(self.a, d.ton_id)
            if not record:
                raise PermissionError
            return await self.invoice(record, cmd)
        if d.ton_step == "deposit":
            return await self.deposit(raw)
        if d.ton_step in _PURCHASE | {"cancel", "expired"}:
            return await self.order(cmd)
        if d.ton_step in FORMS | {"summary", "short", "buy"}:
            return await self.buy(cmd, raw)
        raise PermissionError


def read_error(app: Appearance, cmd: str) -> View:
    return _buttons(
        heading(app, "ton_read_error", "ton_read_retry"), app, cmd, "ton_back"
    )


def _error(d: Dialog, app: Appearance, error: Exception) -> View:
    key = "ton_off"
    note = ""
    route = "topup" if d.ton_step in _INVOICE | {"deposit", "invoices"} else "services"
    if d.ton_step in {"track", "sending", "saved", "receipt", "unknown", "failed"}:
        key, route = "ton_lookup_failed", "orders"
    elif isinstance(error, ConflictError):
        key = "ton_changed" if d.ton_step == "quote" else "ton_stock"
    elif isinstance(error, ValueError):
        reason = str(error)
        if "Fee exceeds" in reason:
            key, note = "ton_fee_high", "ton_fee_blocked"
        elif "Insufficient profit" in reason:
            key, note = "ton_risk", "ton_fee_blocked"
        elif "rate" in reason.lower() or "refresh" in reason.lower():
            key, note = "ton_rates", "ton_rates_help"
    d.ton_address = ""
    d.ton_step = "blocked"
    return _buttons(heading(app, key, note), app, route)


def _menu(snap: Snapshot, name: str, page: str) -> View:
    app = snap.appearance
    source = app.messages[page]
    if source == MESSAGES[page]:
        source = app.messages[
            "ton_services" if page == "services" else "ton_orders_title"
        ]
    body = source.render(snap.shop_name, name)
    title = app.buttons[page].label
    return View(
        "<b>" + escape(title) + "</b>\n" + body.html,
        plain=title + "\n" + body.plain,
    )


async def process(
    a: CustomerAction,
    d: Dialog,
    snap: Snapshot,
    name: str,
    runtime: TonRuntime | None,
    cmd: str,
    msg: Message | None,
    other_orders: bool = False,
) -> View:
    app = snap.appearance
    if d.page == "services":
        return _buttons(
            _menu(snap, name, d.page),
            app,
            "ton_buy",
            "back" if d.trail and d.trail[-1] != "home" else "home",
        )
    if not a.profile.trial or runtime is None:
        if d.page == "orders":
            body = (
                _menu(snap, name, d.page) if other_orders else heading(app, "ton_off")
            )
            return _buttons(body, app, "services", "home")
        d.start(
            "topup" if d.ton_step in _INVOICE | {"deposit", "invoices"} else "services"
        )
        d.goto("ton")
        d.ton_step = "blocked"
        return _buttons(heading(app, "ton_off"), app, "ton_back", "home")
    try:
        balance = await wallet.statement(a, sandbox=True)
        if not balance.matches:
            return _buttons(heading(app, "pay_mismatch", "pay_later"), app, "home")
        flow = _Flow(a, d, app, runtime, balance.available)
        if d.page == "orders":
            return await flow.listing(
                _menu(snap, name, d.page), invoices=False, other_orders=other_orders
            )
        raw = (
            None if msg is None else (msg.text or "") if not msg.forward_origin else ""
        )
        return await flow.render(cmd, raw)
    except (PermissionError, ConflictError, ValueError) as error:
        raise Interrupted(_error(d, app, error)) from None
