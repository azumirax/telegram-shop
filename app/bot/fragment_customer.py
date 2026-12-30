"""خرید فرگمنت با اعتبار مجزا و پیگیری خواندنی."""

from dataclasses import dataclass
from datetime import datetime
from uuid import UUID, uuid4

from aiogram.types import Message
from sqlalchemy import text

from app import orders, wallet
from app.appearance import Appearance
from app.bot import service_customer, ton_customer
from app.bot.dialog import Dialog
from app.bot.payment_views import (
    DIGITS,
    heading,
    line,
    money,
    parse_amount,
    phrase,
    table,
)
from app.bot.service_customer import _at, _buttons, _option, unavailable
from app.bot.views import Option, View, choice
from app.customers import CustomerAction
from app.fragment_policy import KINDS, Limits, current
from app.fragment_sales import Proposal, Sale, Sales
from app.fragment_source import STARS_GIVEAWAY_PACKAGES, Kind, Product
from app.orders import Stage
from app.shop import ConflictError

_ACCEPTED = {Stage.RESERVED, Stage.UNKNOWN, Stage.DELIVERED, Stage.FAILED}
_CHANNEL = "@demo_channel"
_USER = "@demo_user"


async def history(
    a: CustomerAction, page: int, *, customer: bool = False
) -> tuple[list[tuple[UUID, str, int, str]], bool]:
    if (
        not (a.profile.trial or customer and a.profile.eligible)
        or not 1 <= page <= 1_000_000
    ):
        raise PermissionError
    found = await a.db.execute(
        text("""
        SELECT o.id,o.service,o.total,o.state FROM shop.fragment_sales s
        JOIN shop.orders o ON o.id=s.order_id
        WHERE o.user_id=:actor AND o.sandbox=:sandbox AND ((s.recipient='customer')=:customer OR :sandbox AND :customer) AND o.state IN ('reserved','unknown','delivered','failed')
        ORDER BY o.created_at DESC,o.id DESC LIMIT 6 OFFSET :offset
    """),
        {
            "actor": a.profile.user_id,
            "sandbox": a.profile.trial,
            "customer": customer,
            "offset": (page - 1) * 5,
        },
    )
    entries = [
        (r.id, r.service.removeprefix("fragment_"), r.total, r.state) for r in found
    ]
    return entries[:5], len(entries) > 5


async def tracking(a: CustomerAction, key: UUID) -> dict[str, object]:
    row = (
        (
            await a.db.execute(
                text("""
        SELECT e.at, r.receipt,-j.amount paid,j.balance_after,
          (SELECT amount FROM shop.journal WHERE refund_order_id=o.id) refunded,
          EXISTS(SELECT FROM shop.fragment_audit f WHERE f.order_id=o.id AND f.reason IN ('transfer','customer_chain')) transferred
        FROM shop.orders o JOIN shop.fragment_sales s ON s.order_id=o.id
        JOIN shop.order_events e ON e.order_id=o.id AND e.state=o.state
        LEFT JOIN shop.order_results r ON r.order_id=o.id
        LEFT JOIN shop.journal j ON j.order_id=o.id
        WHERE o.user_id=:actor AND o.id=:key AND o.sandbox=:sandbox
    """),
                {"actor": a.profile.user_id, "key": key, "sandbox": a.profile.trial},
            )
        )
        .mappings()
        .one_or_none()
    )
    if row is None:
        raise PermissionError
    return dict(row)


async def menu_rows(
    a: CustomerAction, app: Appearance, page: str, *, customer: bool = False
) -> list[list[Option]]:
    if page == "orders":
        entries, _ = (
            await history(a, 1, customer=True) if customer else await history(a, 1)
        )
        ids = ["fg_history"] if entries else []
    else:
        version = await current(a.db, sandbox=a.profile.trial)
        if version.paused or not version.value:
            return []
        enabled = [k for k, v in version.value.products.items() if v.enabled]
        ids = ["fg_buy_" + k for k in enabled if not k.startswith("giveaway_")]
        if not customer and len(ids) < len(enabled):
            ids.append("fg_group")
    return _buttons(View(""), app, *ids).keys


def navigate(d: Dialog, cmd: str) -> None:
    group = d.service_key.startswith("giveaway_")
    if cmd.startswith("fg_buy_") or cmd == "fg_group":
        d.start("services")
        d.goto("services_trial")
        d.fragment = True
        if cmd == "fg_group":
            d.service_step = "group"
        else:
            d.service_key = cmd.removeprefix("fg_buy_")
            d.service_step = (
                "channel" if d.service_key.startswith("giveaway_") else "choose"
            )
    elif cmd in {"sv_resume", "fg_history"} or cmd.startswith("fg."):
        service_customer.navigate(d, cmd.replace("fg", "sv", 1))
        d.fragment = True
    elif cmd in {"fg_choose", "fg_months", "fg_channel", "fg_change", "fg_winners"}:
        d.service_step = {
            "fg_channel": "edit_channel",
            "fg_change": "edit_product",
            "fg_winners": "edit_winners",
        }.get(cmd, "choose")
    elif cmd in {"sv_back", "back"}:
        previous = {
            "group": "",
            "channel": "group",
            "rights": "channel",
            "choose": "rights" if group else "",
            "target": "choose",
            "winners": "choose",
            "verify": "winners" if group else "target",
            "edit": "quote",
            "credit": "quote",
        }
        if d.service_step == "history":
            d.start("orders")
        elif prior := previous.get(d.service_step):
            d.service_step = prior
        else:
            d.start("services")
    else:
        service_customer.navigate(d, cmd)


def _fa(n: int) -> str:
    return f"{n:,}".translate(DIGITS)


def _quantity(app: Appearance, k: Kind, n: int) -> str:
    return phrase(
        app, "sv_quantity_" + k.removeprefix("giveaway_"), number=_fa(n)
    ).plain


def _destination(app: Appearance, item: Product) -> str:
    if item.target == "demo_self":
        return phrase(app, "sv_target_self").plain
    return "@" + item.target


def _details(v: View, app: Appearance, item: Product, *, receipt: bool = False) -> None:
    quantity = _quantity(app, item.kind, item.amount)
    if item.winners:
        name = phrase(app, "fg_channel_name").plain
        if receipt:
            table(v, app, ("fg_channel", name))
        else:
            table(v, app, ("fg_channel", _CHANNEL), ("fg_nickname", name))
        table(
            v,
            app,
            ("fg_total" if item.kind == "giveaway_stars" else "fg_each", quantity),
            ("fg_winners", phrase(app, "fg_people", number=_fa(item.winners)).plain),
        )
    else:
        friend = item.target == "demo_user"
        destination = (
            phrase(app, "fg_user_name").plain
            if receipt and friend
            else _destination(app, item)
        )
        table(v, app, ("sv_product", quantity), ("sv_target", destination))
        if friend and not receipt:
            table(v, app, ("fg_nickname", phrase(app, "fg_user_name").plain))


def _bounds(k: Kind, p: Limits, n: int) -> tuple[int, int]:
    high = {
        "stars": 10_000_000,
        "premium": 12,
        "giveaway_stars": min(n // 100, 10000),
        "giveaway_premium": 24000,
    }
    return max(50 if k == "stars" else 1, p.min_units), min(high[k], p.max_units)


@dataclass
class Flow:
    a: CustomerAction
    d: Dialog
    app: Appearance
    sales: Sales
    proposal: Proposal | None = None
    username: str | None = None
    verified: Sale | None = None

    async def read(self, key: UUID) -> Sale:
        if (
            self.sales.customer_owner
            and self.a.profile.trial
            and await self.a.db.scalar(
                text(
                    "SELECT recipient<>'customer' FROM shop.fragment_sales WHERE order_id=:key AND sandbox"
                ),
                {"key": key},
            )
        ):
            return await Sales(self.sales.data).read(self.a, key)
        return await self.sales.read(self.a, key)

    async def listing(self, raw: str | None) -> View:
        d, app = self.d, self.app
        if raw is not None:
            try:
                sale = await self.read(UUID(raw))
                return await self.track(sale)
            except (PermissionError, ValueError):
                d.hint = "sv_missing"
        entries, more = (
            await history(self.a, d.service_page, customer=True)
            if self.sales.customer_owner
            else await history(self.a, d.service_page)
        )
        v = heading(app, "fg_history", "sv_find" if entries else "sv_empty")
        for key, k, total, state in entries:
            line(
                v,
                app,
                "acct_entry",
                method=phrase(app, "fn_" + k).plain,
                amount=money(total, app),
                status=phrase(
                    app,
                    "fg_live_receipt"
                    if self.sales.customer_owner and state == "delivered"
                    else "ton_status_" + state,
                ).plain,
            )
            _option(v, app, "sv_open", "fg." + key.hex, " · " + key.hex[:8])
        pages = (["sv_prev"] if d.service_page > 1 else []) + (
            ["sv_next"] if more else []
        )
        return _buttons(v, app, *pages, "sv_back")

    async def track(self, sale: Sale, *, accepted: bool = False) -> View:
        d, app = self.d, self.app
        order, item = sale.order, sale.product
        if order.state not in _ACCEPTED:
            raise PermissionError
        record = await tracking(self.a, order.id)
        if not isinstance(record["at"], datetime):
            return unavailable(app)
        d.service_id = order.id
        d.service_step = {
            Stage.RESERVED: "saved" if accepted else "waiting",
            Stage.UNKNOWN: "unknown",
            Stage.DELIVERED: "receipt",
            Stage.FAILED: "failed",
        }[order.state]
        title = (
            "fg_pending"
            if sale.needs_approval
            else "fg_review"
            if record["transferred"] and order.state == Stage.UNKNOWN
            else "sv_" + d.service_step
        )
        delivered = order.state == Stage.DELIVERED
        if delivered and item.winners:
            title = "fg_delivered"
        if delivered and sale.recipient:
            if service_customer.matched_balance(order.total, record) is None:
                return unavailable(app)
            v = heading(app, "fg_live_receipt")
            contact = app.buttons["contact_support"]
            link = self.a.policy.rules.support
            if link and contact.visible:
                v.keys.append([choice(contact, "contact_support", url=link)])
            else:
                _buttons(v, app, "support")
            return _buttons(v, app, "home")
        v = heading(app, title)
        _details(v, app, item, receipt=delivered)
        if delivered and not service_customer.receipt_summary(
            v, app, order.total, record
        ):
            return unavailable(app)
        table(v, app, ("sv_time", _at(record["at"])), ("sv_code", str(order.id)))
        if delivered:
            if item.winners:
                line(v, app, "fg_guide")
        elif order.state == Stage.FAILED:
            line(
                v,
                app,
                "fg_refunded"
                if record.get("refunded") == order.total
                else "sv_released",
            )
        else:
            paid = record["paid"] == order.total
            table(v, app, ("sv_paid" if paid else "ton_hold", money(order.total, app)))
            if record["transferred"]:
                line(v, app, "fg_live_paid" if sale.recipient else "fg_paid")
            line(v, app, "fg_debited" if paid else "sv_pending")
            _buttons(v, app, "sv_track" if accepted else "fg_check")
        _buttons(v, app, sv_copy_code=str(order.id), sv_copy_amount=str(order.total))
        return _buttons(v, app, "fg_history", "home")

    async def select(
        self, k: Kind, p: Limits, cmd: str, raw: str | None
    ) -> View | None:
        d, app = self.d, self.app
        group = k.startswith("giveaway_")
        if d.service_step == "channel":
            if raw != _CHANNEL:
                if raw is not None:
                    d.hint = "fg_denied"
                v = heading(app, "fg_channel")
                line(v, app, "fg_ask_channel", reference=_CHANNEL)
                return _buttons(v, app, "sv_back", "sv_cancel", sv_copy_target=_CHANNEL)
            d.service_step = "rights"
        if d.service_step == "rights":
            v = heading(app, "fg_channel_ok")
            table(
                v,
                app,
                ("fg_nickname", phrase(app, "fg_channel_name").plain),
                ("fg_channel", _CHANNEL),
            )
            line(v, app, "fg_rights")
            return _buttons(
                v,
                app,
                "fg_choose" if k == "giveaway_stars" else "fg_months",
                "sv_back",
                "sv_cancel",
            )
        if d.service_step == "choose":
            options = (
                sorted(STARS_GIVEAWAY_PACKAGES)
                if k == "giveaway_stars"
                else [100, 250, 500]
                if k == "stars"
                else [3, 6, 12]
            )

            def valid(n: int) -> bool:
                low, high = _bounds(k, p, n)
                return (k == "stars" or n in options) and (
                    low <= high if group else low <= n <= high
                )

            if cmd.startswith("fg_pick_") or raw is not None:
                n = parse_amount(
                    cmd.removeprefix("fg_pick_")
                    if cmd.startswith("fg_pick_")
                    else raw or ""
                )
                if valid(n):
                    d.service_units = n
                    d.service_step = "winners" if group else "target"
                    raw = None
                else:
                    d.hint = "fg_invalid"
            if d.service_step == "choose":
                v = heading(
                    app,
                    "fg_buy_" + k,
                    "fg_" + k.removeprefix("giveaway_") if group else "sv_select_" + k,
                )
                if group:
                    table(v, app, ("fg_channel", _CHANNEL))
                    line(v, app, "fg_demo")
                elif k == "stars":
                    low, high = _bounds(k, p, 0)
                    if low > high:
                        return unavailable(app, "fg_unavailable")
                    line(v, app, "sv_limits", minimum=_fa(low), maximum=_fa(high))
                if self.sales.sandbox:
                    line(v, app, "sv_trial", footer=True)
                for n in options:
                    if not valid(n):
                        continue
                    label = " · " + _quantity(app, k, n)
                    if not group and not self.sales.customer_owner:
                        try:
                            total = await self.sales.preview(
                                self.a, Product(k, "demo_user", n)
                            )
                        except (ConflictError, ValueError):
                            continue
                        label += " · " + money(total, app)
                    _option(v, app, "sv_option", "fg_pick_" + str(n), label)
                if not v.keys and k != "stars":
                    return unavailable(app, "fg_unavailable")
                return _buttons(v, app, "sv_back")
        if d.service_step == "target":
            if self.sales.customer_owner:
                target = (
                    self.username
                    if cmd == "sv_self"
                    else raw[1:]
                    if raw and raw.startswith("@")
                    else None
                )
                try:
                    selected = Product(k, target or "", d.service_units)
                    if selected.target.lower() in {
                        "demo_user",
                        "demo_self",
                        "demo_channel",
                    }:
                        raise ValueError
                except ValueError:
                    v = heading(app, "sv_pick_target")
                    table(v, app, ("sv_product", _quantity(app, k, d.service_units)))
                    line(
                        v,
                        app,
                        "fg_no_target"
                        if cmd == "sv_self" or raw is not None
                        else "fg_username",
                    )
                    return _buttons(v, app, "sv_self", "sv_back", "sv_cancel")
                d.fragment_target = self.sales.data.encrypt(
                    selected.target,
                    purpose="fragment-target",
                    user_id=self.a.profile.user_id,
                ).hex()
            elif cmd != "sv_self" and raw != _USER:
                if raw is not None:
                    d.hint = "sv_invalid_target"
                v = heading(app, "sv_pick_target")
                table(v, app, ("sv_product", _quantity(app, k, d.service_units)))
                line(v, app, "fg_target", reference=_USER)
                return _buttons(
                    v, app, "sv_self", "sv_back", "sv_cancel", sv_copy_target=_USER
                )
            d.service_self = cmd == "sv_self"
            d.service_step = "verify"
        if d.service_step == "winners":
            low, high = _bounds(k, p, d.service_units)
            if low > high:
                return _buttons(heading(app, "fg_combo"), app, "sv_back", "sv_cancel")
            if cmd.startswith("fg_count_") or raw is not None:
                n = parse_amount(
                    cmd.removeprefix("fg_count_")
                    if cmd.startswith("fg_count_")
                    else raw or ""
                )
                if low <= n <= high:
                    d.winners = n
                    d.service_step = "verify"
                    return None
                d.hint = "fg_invalid"
            v = heading(app, "fg_how_many")
            table(
                v,
                app,
                (
                    "fg_total" if k == "giveaway_stars" else "fg_each",
                    _quantity(app, k, d.service_units),
                ),
                ("fg_channel", _CHANNEL),
            )
            line(v, app, "fg_bound", minimum=_fa(low), maximum=_fa(high))
            for n in (1, 3, 5):
                if low <= n <= high:
                    _option(
                        v,
                        app,
                        "sv_option",
                        "fg_count_" + str(n),
                        " · " + phrase(app, "fg_people", number=_fa(n)).plain,
                    )
            return _buttons(v, app, "sv_back", "sv_cancel")
        return None

    def quote(self, sale: Sale, funds: int) -> View:
        app, order, item = self.app, sale.order, sale.product
        if funds < order.total:
            self.d.service_step = "short"
            v = heading(app, "sv_short")
            if sale.recipient:
                _details(v, app, item)
                table(v, app, ("sv_until", _at(order.expires_at)))
            table(
                v,
                app,
                ("sv_amount", money(order.total, app)),
                ("ton_available", money(funds, app)),
            )
            line(v, app, "sv_shortfall", amount=money(order.total - funds, app))
            return _buttons(v, app, "sv_credit", "sv_edit", "sv_cancel")
        if not self.a.profile.eligible:
            self.d.service_step = "short"
            v = heading(app, "pay_confirm_phone")
            if sale.recipient:
                _details(v, app, item)
                table(
                    v,
                    app,
                    ("sv_until", _at(order.expires_at)),
                    ("ton_available", money(funds, app)),
                )
            table(v, app, ("sv_amount", money(order.total, app)))
            return _buttons(v, app, "sv_credit", "sv_edit", "sv_cancel")
        self.d.service_step = "quote"
        v = heading(app, "sv_invoice", title=phrase(app, "fn_" + item.kind).plain)
        _details(v, app, item)
        table(
            v,
            app,
            ("sv_fee", phrase(app, "sv_shop_fee").plain),
            ("sv_balance", money(funds - order.total, app)),
            ("sv_until", _at(order.expires_at)),
            ("sv_amount", money(order.total, app)),
        )
        if item.winners:
            line(v, app, "fg_prepare")
        line(
            v,
            app,
            "sv_explain" if item.winners else "fg_confirm_debit",
            details="sv_details",
        )
        if self.sales.sandbox:
            line(v, app, "sv_trial", footer=True)
        _buttons(
            v,
            app,
            sv_copy_amount=str(order.total),
            sv_copy_target=_destination(app, item),
        )
        return _buttons(
            v, app, "sv_confirm" if order.sandbox else "fg_pay", "sv_edit", "sv_cancel"
        )

    async def review(self, sale: Sale, reason: str) -> View:
        app = self.app
        v = heading(app, reason)
        table(v, app, ("fg_previous", money(sale.order.total, app)))
        if reason == "sv_changed" and not self.sales.customer_owner:
            try:
                price = await self.sales.preview(self.a, sale.product)
            except (ConflictError, ValueError):
                line(v, app, "fg_unavailable")
            else:
                table(v, app, ("fg_new", money(price, app)))
        return _buttons(v, app, "sv_renew", "sv_edit", "sv_cancel")

    async def render(self, cmd: str, raw: str | None) -> View:
        d, app = self.d, self.app
        if d.service_step == "history":
            return await self.listing(raw)
        sale = None
        if d.service_id:
            sale = await self.read(d.service_id)
            if sale.order.state in _ACCEPTED:
                return await self.track(sale)
            if d.service_step == "resume":
                d.service_key = sale.product.kind
                d.service_units = sale.product.amount
                d.winners = sale.product.winners or 0
                d.service_self = sale.product.target == "demo_self"
                d.service_step = "renew"
            if sale.product.kind != d.service_key:
                raise PermissionError
            if d.service_step.startswith("edit_") or d.service_step in {
                "cancel",
                "renew",
            }:
                await orders.cancel(self.a, d.service_id)
                d.service_id = None
                sale = None
                if d.service_step == "cancel":
                    d.start("services")
                    return _buttons(
                        heading(app, "sv_cancelled"), app, "services", "home"
                    )
        if d.service_step.startswith("edit_"):
            d.service_step = (
                "choose"
                if d.service_step == "edit_product"
                else d.service_step.removeprefix("edit_")
            )
        self.sales.authorize(self.a)
        version = await current(self.a.db, sandbox=self.sales.sandbox)
        if version.paused or not version.value:
            return unavailable(app, "sv_blocked")
        products = version.value.products
        if d.service_step == "group":
            ids = [
                "fg_buy_" + key
                for key, p in products.items()
                if key.startswith("giveaway_") and p.enabled
            ]
            if not ids:
                return unavailable(app, "sv_blocked")
            v = heading(app, "fg_group", "fg_award")
            line(v, app, "fg_prepare")
            return _buttons(v, app, *ids, "sv_back")
        if d.service_key not in KINDS:
            raise PermissionError
        k = d.service_key
        if self.sales.customer_owner and k not in {"stars", "premium"}:
            raise PermissionError
        if not products[k].enabled:
            return unavailable(app, "sv_blocked")
        selected = await self.select(k, products[k], cmd, raw)
        if selected:
            return selected
        group = k.startswith("giveaway_")
        target = (
            "demo_channel" if group else "demo_self" if d.service_self else "demo_user"
        )
        if self.sales.customer_owner:
            target = customer_product(self.sales, d, self.a.profile.user_id).target
        item = Product(k, target, d.service_units, d.winners if group else None)
        if sale and sale.product != item:
            raise PermissionError
        if d.service_step == "verify" and cmd != "sv_quote":
            v = heading(app, "fg_verify" if group else "sv_verify")
            _details(v, app, item)
            line(v, app, "fg_prepare" if group else "fg_receiver")
            return _buttons(v, app, "sv_quote", "sv_back", "sv_cancel")
        if d.service_step == "credit":
            return _buttons(
                heading(app, "pay_method", "sv_trial"),
                app,
                "ton_deposit",
                "ton_invoices",
                "sv_back",
            )
        if d.service_step == "edit":
            v = heading(app, "sv_edit_title")
            _details(v, app, item)
            edits = (
                ["fg_change", "fg_channel", "fg_winners"]
                if group
                else ["sv_edit_product", "sv_edit_target"]
            )
            return _buttons(v, app, *edits, "sv_back", "sv_cancel")
        statement = await wallet.statement(self.a, sandbox=self.sales.sandbox)
        if not statement.matches:
            return unavailable(app)
        if sale is None:
            if not (
                (cmd == "sv_quote" and d.service_step == "verify")
                or d.service_step == "renew"
            ):
                raise PermissionError
            try:
                if not self.sales.customer_owner:
                    sale = await self.sales.issue(self.a, uuid4(), item)
                else:
                    sale = await self.sales.issue(
                        self.a, uuid4(), item, proposal=self.proposal
                    )
            except (ValueError, ConflictError):
                v = heading(app, "fg_unavailable")
                _details(v, app, item)
                if group:
                    line(v, app, "fg_combo")
                choices = ["fg_change", "fg_winners"] if group else ["sv_edit_product"]
                raise ton_customer.Interrupted(
                    _buttons(v, app, *choices, "sv_cancel")
                ) from None
            d.service_id = sale.order.id
        if (
            sale.order.state != Stage.QUOTED
            or orders.quote_time(self.a, sale.order, await wallet._now(self.a.db))
            >= sale.order.expires_at
        ):
            if sale.order.state == Stage.QUOTED:
                await orders.expire(self.a, sale.order)
            return await self.review(sale, "sv_expired")
        if not await version.accepts(
            self.a.db,
            sale.revision,
            sale.product.kind,
            customer=sale.recipient is not None,
        ):
            return await self.review(sale, "sv_changed")
        if (
            cmd == ("sv_confirm" if sale.order.sandbox else "fg_pay")
            and d.service_step == "quote"
            and statement.available >= sale.order.total
        ):
            try:
                state = (
                    await self.sales.confirm(
                        self.a,
                        sale.order.id,
                        username=self.username,
                        verified=self.verified,
                    )
                    if sale.recipient
                    else await self.sales.confirm(self.a, sale.order.id)
                )
            except (ConflictError, ValueError):
                raise ton_customer.Interrupted(
                    await self.review(sale, "sv_changed")
                ) from None
            if state == Stage.EXPIRED:
                return await self.review(sale, "sv_expired")
            return await self.track(
                await self.sales.read(self.a, sale.order.id),
                accepted=state == Stage.RESERVED,
            )
        return self.quote(sale, statement.available)


def customer_product(sales: Sales, d: Dialog, uid: int) -> Product:
    if d.service_key not in ("stars", "premium"):
        raise PermissionError
    target = sales.data.decrypt(
        bytes.fromhex(d.fragment_target), purpose="fragment-target", user_id=uid
    )
    return Product(
        "stars" if d.service_key == "stars" else "premium", target, d.service_units
    )


async def process(
    a: CustomerAction,
    d: Dialog,
    app: Appearance,
    sales: Sales,
    cmd: str,
    msg: Message | None,
    *,
    proposal: Proposal | None = None,
    username: str | None = None,
    verified: Sale | None = None,
) -> View:
    raw = (
        None
        if msg is None
        else (msg.text or "").strip()
        if not msg.forward_origin
        else ""
    )
    try:
        return await Flow(a, d, app, sales, proposal, username, verified).render(
            cmd, raw
        )
    except ConflictError:
        raise ton_customer.Interrupted(unavailable(app, "fg_unavailable")) from None
    except (PermissionError, ValueError):
        raise ton_customer.Interrupted(unavailable(app)) from None
