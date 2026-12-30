"""Private customer navigation. Store operation IDs, never codes or payment data, in Redis."""

from dataclasses import dataclass
from html import escape
from typing import TYPE_CHECKING
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

from aiogram import Bot
from aiogram.types import (
    InputRichBlockBlockQuotation,
    InputRichBlockDivider,
    InputRichBlockParagraph,
    InputRichBlockSectionHeading,
    Message,
)
from pydantic import SecretStr

from app import cards, identity, orders, wallet
from app.appearance import CUSTOMER, MESSAGES, Appearance
from app.bot import (
    checkout,
    fragment_customer,
    service_customer,
    ton_customer,
    verification,
)
from app.bot.dialog import Dialog, rows
from app.bot.formatting import rich_text
from app.bot.payment_views import DIGITS as _DIGITS
from app.bot.payment_views import (
    append,
    entry,
    heading,
    line,
    money,
    paginate,
    parse_amount,
    phrase,
    table,
)
from app.bot.views import View, choice, greeting
from app.cards import Card
from app.customers import (
    TRIAL_LIMIT,
    Confirmation,
    CustomerAction,
    Customers,
    MembershipRequired,
    Profile,
)
from app.fragment_policy import current as fragment_policy
from app.fragment_sales import Proposal, Sale, Sales
from app.gateway import BezanCard
from app.identity import Identity
from app.phone import PhoneResult, PhoneVerification, own_mobile
from app.private_data import PrivateData
from app.providers import sms_enabled
from app.receipts import Photo
from app.rules import Method, Rules
from app.service_sales import TrialSales
from app.shop import ConflictError, Shop, Snapshot
from app.ton_settings import load_settings
from app.wallet import Deposit, State, Statement

if TYPE_CHECKING:
    from app.fragment_dispatch import MarketPort
    from app.ton_runtime import TonRuntime

__all__ = ["CustomerFlow", "Screen", "is_form", "membership", "parse_amount", "step"]

_TEHRAN = ZoneInfo("Asia/Tehran")
_NO_KEY = SecretStr("")
_FORMS = {"contact", "otp", "amount", "payment", "kyc"}


def _level(p: Profile) -> str:
    if p.trial:
        return "acct_trial"
    if p.full_at:
        return "acct_full"
    return "acct_verified" if p.eligible else "acct_unverified"


def _start_clock(rules: Rules) -> str:
    hour, minute = divmod(rules.day_start_minutes, 60)
    return f"{hour:02}:{minute:02}".translate(_DIGITS)


def is_form(d: Dialog) -> bool:
    return (
        d.page in _FORMS
        or (d.page == "ton" and d.ton_step in ton_customer.FORMS)
        or (d.page == "services_trial" and d.service_step in service_customer.FORMS)
    )


def can_close(r: Deposit) -> bool:
    return (
        r.method == Method.CARD
        and r.state == State.OPEN
        and not r.has_image
        and not r.issue
        and r.receipt_message is None
    )


def step(d: Dialog, command: str, app: Appearance) -> None:
    """Only invoked after matching the issued callback, message and nonce."""
    d.hint = ""
    if command == "sv_resume" and d.resume_sale:
        d.start("services")
        d.goto("services_trial")
        d.fragment = True
        d.service_id = d.resume_sale
        d.resume_sale = None
        d.service_step = "resume"
    elif command.startswith(("fg_", "fg.")) or (
        d.fragment
        and (
            command == "sv_resume"
            or d.page == "services_trial"
            and not command.startswith("ton_")
        )
    ):
        fragment_customer.navigate(d, command)
    elif command.startswith(("sv_", "sv.")) or (
        d.page == "services_trial" and not command.startswith("ton_")
    ):
        service_customer.navigate(d, command)
    elif d.page == "ton" or command.startswith(("ton_", "to.", "ti.")):
        # Only the original quotation id survives the trial top-up.
        original, fragment = d.service_id, d.fragment
        ton_customer.navigate(d, command)
        if (
            original
            and d.page == "ton"
            and command in {"ton_deposit", "ton_invoices", "ton_new"}
        ):
            d.service_id = original
            d.fragment = fragment
    elif command in {"upgrade", "kyc_status"}:
        d.goto("kyc")
        d.case_step = d.case_return = ""
    elif d.page == "kyc":
        if command == "kyc_account":
            d.start("account")
        elif command == "back" and d.case_step == "intro":
            d.back()
        return
    elif command == "check_join":
        return
    elif command == "verify_phone":
        d.goto("contact")
    elif command in {"resend_code", "retry"}:
        d.page = "contact"
    elif command in {"card", "gateway", "gw_production"}:
        d.gateway = command != "card"
        d.live_checkout = command == "gw_production"
        d.deposit = None
        d.amount = 0
        d.goto("amount")
    elif command == "edit_amount":
        d.page = "amount"
        d.amount = 0
        d.deposit = None
    elif command in {"get_card", "gw_create"}:
        d.page = "payment"
    elif command == "gw_check":
        return
    elif command == "gw_back":
        d.start("topup")
    elif command == "gw_history":
        page = d.history_page
        d.start("account")
        d.goto("history")
        d.history_page = page
    elif command.startswith("h."):
        d.deposit = UUID(command[2:])
        d.goto("payment")
    elif command in {"f_previous", "f_next"}:
        d.history_page += 1 if command == "f_next" else -1
    elif command in {"f_claim", "f_follow"}:
        return
    elif command in {"track", "resume_card"}:
        d.goto("payment")
    elif command == "unpaid":
        d.goto("payment")
        d.goto("unpaid")
    elif command in {"cancel_invoice", "replace_card", "cancel"}:
        d.back()
    else:
        d.act(command, app)


@dataclass
class Screen:
    app: Appearance
    dialog: Dialog
    rules: Rules
    upgrade: bool = False
    has_case: bool = False
    live_products: frozenset[str] = frozenset()

    def add(self, v: View, *ids: str) -> None:
        for row in rows(self.app, (k for k in ids if self.app.buttons[k].visible)):
            v.keys.append([choice(self.app.buttons[k], k) for k in row])

    def back(self, v: View) -> View:
        origin = self.dialog.trail[-1] if self.dialog.trail else "home"
        if origin == "home":
            self.add(v, "home")
        else:
            b = self.app.buttons["back"]
            if b.visible:
                target = self.app.buttons.get(origin)
                if target:
                    b = b.model_copy(
                        update={
                            "title": phrase(
                                self.app,
                                "acct_back",
                                action=b.title,
                                title=target.title,
                            ).plain
                        }
                    )
                v.keys.append([choice(b, "back")])
        return v

    def support(self, v: View) -> None:
        button = self.app.buttons["contact_support"]
        if self.rules.support and button.visible:
            v.keys.append([choice(button, "contact_support", url=self.rules.support)])

    def limit(self, remaining: int) -> View:
        v = heading(self.app, "pay_limit" if remaining else "pay_zero")
        line(
            v,
            self.app,
            "pay_capacity",
            remaining=money(remaining, self.app),
            clock=_start_clock(self.rules),
        )
        if self.dialog.page == "amount" and remaining >= (self.rules.minimum or 0):
            line(v, self.app, "pay_lower")
        if self.upgrade:
            self.add(v, "upgrade")
        if self.dialog.page == "amount":
            self.add(v, "cancel")
            return v
        return self.back(v)

    async def home(
        self, a: CustomerAction, snap: Snapshot, name: str, trial_services: bool
    ) -> View:
        app, p = self.app, a.profile
        view = greeting(snap, p.user_id, name)
        funds = await wallet.statement(a, sandbox=p.trial)
        if not funds.matches:
            line(view, app, "pay_mismatch")
            line(view, app, "pay_later")
            return view
        table(
            view,
            app,
            (
                "acct_trial_balance" if p.trial else "acct_funds",
                money(funds.balance, app),
            ),
            ("welcome_status", phrase(app, _level(p)).plain),
        )
        actions = False
        if trial_services:
            settings = (await load_settings(a.db)).value
            actions = (
                settings.sale_enabled
                and settings.deposit_enabled
                and all(
                    app.buttons[key].visible and app.buttons[key].group == "main"
                    for key in ("services", "topup", "orders")
                )
                and all(app.buttons[key].visible for key in ("ton_buy", "ton_deposit"))
                and (
                    app.buttons["ton_budget"].visible
                    or app.buttons["ton_amount"].visible
                )
            )
        if p.trial:
            line(view, app, "welcome_trial")
        line(view, app, "welcome_actions" if actions else "welcome_menu")
        return view

    def copy(self, v: View, key: str, value: str) -> None:
        b = self.app.buttons[key]
        if b.visible:
            v.keys.append([choice(b, key, copy_value=value)])

    def account(
        self,
        action: CustomerAction,
        s: Statement,
        name: str,
        shop_name: str,
        pending: Deposit | None,
        sms: bool,
    ) -> View:
        p = action.profile
        app = self.app
        m = app.messages["account"].render(shop_name, name)
        suffix = "  ·  " + name[:64]
        title = m.html + escape(suffix)
        v = View(
            "<b>" + title + "</b>",
            plain=m.plain + suffix,
            blocks=[InputRichBlockSectionHeading(text=rich_text(title), size=3)],
        )
        info = [
            ("acct_uid", str(p.user_id)),
            ("acct_level", phrase(app, _level(p)).plain),
        ]
        if p.phone_suffix:
            info.append(("acct_phone", f"09•• ••• {p.phone_suffix}"))
        table(v, app, *info)
        assert v.blocks is not None
        v.blocks.append(InputRichBlockDivider())
        funds = [
            ("acct_trial_balance" if p.trial else "acct_funds", money(s.balance, app))
        ]
        if s.purchase_hold:
            funds.extend(
                [
                    ("ton_hold", money(s.purchase_hold, app)),
                    ("ton_available", money(s.available, app)),
                ]
            )
        limit = (
            TRIAL_LIMIT
            if p.trial
            else self.rules.full_limit
            if p.full_at
            else self.rules.phone_limit
        )
        if p.eligible and limit:
            funds.append(("acct_left", money(s.remaining, app)))
        table(v, app, *funds)
        if p.eligible and limit:
            limits = [
                ("acct_daily", money(limit, app)),
                ("acct_today", money(s.credited_today, app)),
            ]
            if s.reserved:
                limits.append(("acct_held", money(s.reserved, app)))
            limits.append(("acct_start", _start_clock(self.rules)))
            table(v, app, *limits, details="acct_more")
        if not p.eligible and sms:
            self.add(v, "verify_phone")
        if pending:
            self.add(v, "track")
        self.add(v, "history")
        self.copy(v, "copy_uid", str(p.user_id))
        if self.has_case:
            self.add(v, "kyc_status")
        elif self.upgrade:
            self.add(v, "upgrade")
        return self.back(v)

    def history(self, records: list[Deposit], more: bool) -> View:
        app = self.app
        v = heading(app, "history")
        if not records:
            line(v, app, "acct_empty")
        for i, r in enumerate(records, 1):
            status = (
                "pay_issue"
                if r.issue
                else "pay_cancelled"
                if r.state == State.REJECTED and not r.receipt_message
                else "pay_" + r.state
            )
            line(
                v,
                app,
                "acct_entry",
                method=phrase(
                    app,
                    (
                        "gw_method"
                        if r.method == Method.GATEWAY
                        else "pay_test_" + r.method
                    )
                    if r.sandbox
                    else "pay_" + r.method,
                ).plain,
                amount=money(r.amount, app),
                status=phrase(app, status).plain,
            )
            timestamp = (
                r.created_at.astimezone(_TEHRAN)
                .strftime("%Y/%m/%d · %H:%M")
                .translate(_DIGITS)
            )
            stamp = f"{i} · {timestamp} · {str(r.id)[:8]}"
            assert v.blocks is not None
            v.blocks.append(InputRichBlockParagraph(text=stamp))
            append(v, stamp, stamp)
            entry(v, app, "h." + r.id.hex, i, r.amount, str(r.id))
        paginate(v, app, self.dialog.history_page, more)
        return self.back(v)

    def payment(self, r: Deposit, card: Card, s: Statement) -> View:
        d, app = self.dialog, self.app
        if d.page == "unpaid" and can_close(r):
            v = heading(app, "pay_unpaid", "pay_cancel")
            table(v, app, ("pay_request", money(r.amount, app)))
            self.add(v, "replace_card")
            self.add(v, "cancel_invoice")
            return self.back(v)
        details = [("pay_request", money(r.amount, app)), ("pay_trace", str(r.id))]
        if r.state == State.OPEN and r.method == Method.CARD:
            v = heading(app, "pay_test_card" if r.sandbox else "card")
            table(
                v,
                app,
                *details,
                ("acct_today", money(s.credited_today, app)),
                ("acct_left", money(s.remaining, app)),
            )
            if (
                card.ready
                and r.destination == card.fingerprint
                and Method.CARD in self.rules.methods
            ):
                raw = card.number.get_secret_value()
                number = phrase(app, "pay_copy", card_number=raw)
                self.copy(v, "copy_card", raw)
                holder = phrase(
                    app, "pay_holder", holder=card.holder.get_secret_value()
                )
                assert v.blocks is not None
                v.blocks.append(
                    InputRichBlockBlockQuotation(
                        blocks=[
                            InputRichBlockParagraph(text=rich_text(m.html))
                            for m in (number, holder)
                        ]
                    )
                )
                append(
                    v,
                    f"<blockquote>{number.html}\n{holder.html}</blockquote>",
                    number.plain + "\n" + holder.plain,
                )
                if r.sandbox:
                    line(v, app, "gw_no_money")
                else:
                    line(v, app, "pay_precise", details="pay_before")
                line(v, app, "pay_send")
            else:
                line(v, app, "pay_disabled")
            if can_close(r):
                self.add(v, "unpaid")
        elif r.issue:
            v = heading(app, "pay_issue")
            table(v, app, *details, ("pay_status", phrase(app, "pay_" + r.state).plain))
            line(v, app, "pay_no_repeat")
            self.add(v, "track")
        elif r.state == State.SETTLED:
            v = heading(app, "gw_done" if r.sandbox else "pay_paid")
            table(
                v,
                app,
                ("pay_type", phrase(app, "pay_" + r.method).plain),
                *details,
                (
                    "acct_trial_balance" if r.sandbox else "acct_funds",
                    money(s.balance, app),
                ),
            )
        elif r.state in {State.REVIEW, State.UNKNOWN, State.SENDING, State.OPEN}:
            v = heading(
                app, "pay_waiting" if r.state == State.REVIEW else "pay_uncertain"
            )
            table(v, app, *details)
            line(v, app, "pay_no_repeat", footer=True)
            self.add(v, "track")
        else:
            v = heading(
                app,
                "pay_old"
                if r.state == State.EXPIRED
                else "pay_denied"
                if r.receipt_message
                else "pay_closed",
            )
            table(v, app, *details)
            if r.reason:
                line(v, app, "pay_reason", reason=r.reason)
            line(v, app, "pay_no_more")
            if r.method == Method.CARD and not r.has_image:
                line(v, app, "pay_late")
            elif r.method == Method.CARD and not r.followed:
                self.add(v, "f_claim")
            self.support(v)
        self.copy(v, "copy_trace", str(r.id))
        if d.trail and d.trail[-1] == "topup":
            self.add(v, "home")
            return v
        return self.back(v)

    def amount(self, action: CustomerAction, s: Statement, msg: Message | None) -> View:
        d, app = self.dialog, self.app
        low, high = self.rules.minimum, self.rules.maximum
        if d.gateway:
            low, high = checkout.limits(self.rules)
        assert low and high
        if s.remaining < low:
            return self.limit(s.remaining)
        v = heading(
            app,
            ("gw_live" if d.live_checkout else "gw_heading")
            if d.gateway
            else "pay_test_card"
            if action.profile.trial
            else "card",
        )
        body = "pay_amount"
        if msg is not None:
            value = parse_amount(msg.text or "")
            if not value:
                body = "pay_numeric"
            elif value < low:
                body = "pay_small"
            elif value > s.remaining:
                return self.limit(s.remaining)
            elif value > high:
                body = "gw_max" if d.gateway else "pay_large"
            else:
                method = Method.GATEWAY if d.gateway else Method.CARD
                wallet.check_request(self.rules, action.profile, method, value, s)
                d.amount = value
                d.deposit = uuid4()
                d.page = "quote"
        if d.page == "quote":
            table(
                v,
                app,
                ("gw_credit" if d.gateway else "pay_request", money(d.amount, app)),
                ("pay_after", money(s.remaining - d.amount, app)),
            )
            if d.gateway:
                if not d.live_checkout:
                    line(v, app, "gw_quote")
                self.add(v, "gw_create")
            else:
                if action.profile.trial:
                    line(v, app, "gw_quote")
                self.add(v, "get_card")
            self.pair(v, "edit_amount", "cancel")
        else:
            line(
                v,
                app,
                body,
                minimum=money(low, app),
                maximum=money(min(high, s.remaining), app),
            )
            self.add(v, "cancel")
        return v

    def pair(self, v: View, *ids: str) -> None:
        line = [
            choice(self.app.buttons[k], k) for k in ids if self.app.buttons[k].visible
        ]
        if line:
            v.keys.append(line)


def membership(app: Appearance, error: MembershipRequired) -> View:
    active = [c for c in error.missing if c.active]
    if error.unavailable:
        v = heading(app, "acct_join_error", "pay_later")
    else:
        v = heading(
            app, "acct_many" if len(active) > 1 else "acct_missing", "acct_join"
        )
    button = app.buttons["channel"]
    v.keys = [
        [
            choice(
                button.model_copy(
                    update={
                        "title": phrase(
                            app, "acct_channel", action=button.title, title=c.title
                        ).plain
                    }
                ),
                "channel",
                url=c.url,
            )
        ]
        for c in active
    ]
    v.keys.append([choice(app.buttons["check_join"], "check_join")])
    v.hide_keyboard = True
    return v


@dataclass
class CustomerFlow:
    shop: Shop
    phone: PhoneVerification | None
    card: Card
    verification_service: Identity | None = None
    data_key: SecretStr = _NO_KEY
    gateway: BezanCard | None = None
    ton: "TonRuntime | None" = None
    market: "MarketPort | None" = None
    live_market: "MarketPort | None" = None

    def supplier(self, a: CustomerAction) -> "MarketPort | None":
        market = self.market if a.profile.trial else self.live_market
        if market and (
            market.shop is not self.shop or market.sandbox != a.profile.trial
        ):
            raise PermissionError
        return market

    def confirmation_order(self, d: Dialog, cmd: str) -> UUID | None:
        if (
            (self.market or self.live_market)
            and d.page == "services_trial"
            and d.fragment
            and d.service_step == "quote"
            and d.service_key in ("stars", "premium")
            and cmd in ("sv_confirm", "fg_pay")
        ):
            return d.service_id
        return None

    @staticmethod
    def sync(action: CustomerAction, d: Dialog) -> bool:
        if not action.scope:
            return True
        old = d.sales_revision
        d.sales_revision = action.scope.revision
        if old == d.sales_revision:
            return True
        d.resume_sale = None
        if d.page in {"services_trial", "ton", "amount", "quote", "payment", "unpaid"}:
            d.start()
            return False
        return True

    async def _verify(
        self,
        customers: Customers,
        actor: int,
        d: Dialog,
        key: UUID,
        *,
        username: str | None,
        charge: bool,
    ) -> Sale | None:
        """تطبیق هویت و آمادگی همان پیشنهاد بدون قفل در تماس بیرونی یا نرخ تازه."""
        async with customers.action(actor) as account:
            if not self.sync(account, d):
                raise ConflictError
            market = self.supplier(account)
            if not market:
                raise PermissionError
            sales = market.worker().sales
            sales.authorize(account)
            prior = await sales.read(account, key)
            if not charge and (
                prior.order.state != orders.Stage.QUOTED
                or orders.quote_time(
                    account, prior.order, await wallet._now(account.db)
                )
                >= prior.order.expires_at
            ):
                return None
            if (
                not account.scope
                or prior.sales_revision != account.scope.revision
                or prior.order.state != orders.Stage.QUOTED
                or not prior.recipient
                or (
                    prior.recipient.self_purchase
                    and (
                        not username or username.lower() != prior.product.target.lower()
                    )
                )
            ):
                raise ConflictError
        await market.verify(prior)
        return prior

    async def render(
        self,
        bot: Bot,
        actor: int,
        name: str,
        d: Dialog,
        snap: Snapshot,
        cmd: str,
        msg: Message | None,
        *,
        username: str | None = None,
        confirmation: Confirmation | None = None,
    ) -> View | None:
        customers = Customers(self.shop, bot, confirmation=confirmation)
        try:
            if d.page == "kyc":
                return await verification.process(
                    customers, self.verification_service, actor, name, d, snap, cmd, msg
                )
            proposal = None
            if (
                (self.market or self.live_market)
                and d.page == "services_trial"
                and d.fragment
                and d.service_key in ("stars", "premium")
                and (
                    (cmd == "sv_quote" and d.service_step == "verify")
                    or d.service_step == "renew"
                )
            ):
                try:
                    async with customers.action(actor) as account:
                        if not self.sync(account, d):
                            raise ConflictError
                        market = self.supplier(account)
                        if not market:
                            raise PermissionError
                        sales = market.worker().sales
                        sales.authorize(account)
                        product = fragment_customer.customer_product(sales, d, actor)
                        if d.service_self and (
                            not username or username.lower() != product.target.lower()
                        ):
                            raise ConflictError
                        version = await fragment_policy(
                            account.db, sandbox=market.sandbox
                        )
                        version.active().limits(product)
                    proposal = await market.quote(
                        product, myself=actor if d.service_self else None
                    )
                except (ConflictError, ValueError, OSError):
                    return service_customer.unavailable(
                        snap.appearance, "fg_unavailable"
                    )
            available: frozenset[str] = frozenset()
            charge = cmd in ("get_card", "gw_create")
            if d.page in ("services", "home"):
                d.resume_sale = None
            linked = d.resume_sale if charge else self.confirmation_order(d, cmd)
            verified = None
            if linked:
                try:
                    verified = await self._verify(
                        customers, actor, d, linked, username=username, charge=charge
                    )
                except (ConflictError, ValueError, OSError, PermissionError):
                    if charge:
                        return checkout.unavailable(snap.appearance)
                    return service_customer.unavailable(
                        snap.appearance, "fg_unavailable"
                    )
            elif self.live_market and (
                charge
                or d.page == "services"
                or (d.page == "join" and d.recovery == "services")
            ):
                from app.fragment_provider import product_status
                from app.sales_mode import control

                async with self.shop.engine.connect() as db:
                    scope = (await control(db)).scope(self.shop, actor)
                    active = scope.enabled and not scope.sandbox
                    if active:
                        version = await fragment_policy(db, sandbox=False)
                if active:
                    states = await product_status(self.shop, self.data_key, version)
                    available = frozenset(
                        k for k, problems in states.items() if not problems
                    )
                    if not available and charge:
                        return checkout.unavailable(snap.appearance)
            if cmd in {"gw_create", "gw_check"}:
                result = await self._gateway(customers, actor, d, snap, cmd, verified)
                if result and d.resume_sale and d.deposit:
                    async with customers.action(actor) as account:
                        if (
                            await wallet.get_deposit(account, d.deposit)
                        ).state == State.SETTLED:
                            service_customer.return_to_quote(snap.appearance, result)
                return result
            photo = None
            if (
                msg
                and msg.photo
                and not msg.forward_origin
                and d.page == "payment"
                and d.deposit
            ):
                async with customers.action(actor) as action:
                    payment = await wallet.get_deposit(action, d.deposit)
                if (
                    payment.method == Method.CARD
                    and not payment.has_image
                    and payment.state != State.SETTLED
                ):
                    try:
                        photo = await Photo.fetch(bot, msg)
                    except (ValueError, OSError):
                        d.hint = "pay_photo_error"
            async with customers.action(actor) as action:
                if not self.sync(action, d):
                    return service_customer.unavailable(snap.appearance, "sv_changed")
                if (
                    d.page == "services_trial"
                    and d.fragment
                    and d.service_step == "resume"
                    and d.service_id
                    and (market := self.supplier(action))
                ):
                    prior = await market.worker().sales.read(action, d.service_id)
                    if (
                        prior.recipient is None
                        or not action.scope
                        or prior.sales_revision != action.scope.revision
                    ):
                        raise PermissionError
                    d.service_key = prior.product.kind
                    d.service_units = prior.product.amount
                    d.service_self = prior.recipient.self_purchase
                    d.fragment_target = (
                        market.worker()
                        .sales.data.encrypt(
                            prior.product.target,
                            purpose="fragment-target",
                            user_id=actor,
                        )
                        .hex()
                    )
                    # پیش‌فاکتور قبلی تا پایان همان مهلت باقی می‌ماند.
                    # نسخهٔ قدیمی پیش از شارژ آن را لغو می‌کرد.
                    if prior.order.state == orders.Stage.CANCELLED:
                        d.service_id = None
                        d.service_step = "verify"
                    else:
                        d.service_step = "quote"
                if d.page in {"contact", "otp"} and action.profile.eligible:
                    d.start("account")
                rules = action.policy.rules
                changed = (
                    d.policy_revision >= 0
                    and d.policy_revision != action.policy.revision
                )
                d.policy_revision = action.policy.revision
                screen = Screen(snap.appearance, d, rules, live_products=available)
                if d.page == "join":
                    target = snap.appearance.buttons.get(d.recovery)
                    d.start(
                        d.recovery
                        if d.recovery in CUSTOMER
                        and target
                        and target.group == "main"
                        and target.visible
                        else "home"
                    )
                    d.recovery = ""
                if d.page not in {"contact", "otp"}:
                    return await self._page(
                        action,
                        screen,
                        snap,
                        name,
                        cmd,
                        msg,
                        changed,
                        photo,
                        proposal,
                        username,
                        verified,
                    )
            # SMS and its database transactions must start after releasing the profile lock.
            result = await self._phone(actor, screen, msg)
            if result is not None:
                return result
            # A successful code changes the profile. Re-read it and the current limits.
            async with customers.action(actor) as action:
                screen.rules = action.policy.rules
                d.policy_revision = action.policy.revision
                return await self._page(action, screen, snap, name, "", None, False)
        except ton_customer.Interrupted as error:
            return error.view
        except MembershipRequired as error:
            if d.page != "join":
                # Only remember a public entry point. Never replay a payment or form on rejoin.
                d.recovery = next(
                    (p for p in (d.page, *reversed(d.trail)) if p in CUSTOMER), ""
                )
                d.active = 0
            d.start("join")
            d.join_unavailable = error.unavailable
            return membership(snap.appearance, error)
        except (ConflictError, PermissionError):
            # A rules conflict may also mean a new channel was added.
            d.start("join")
            d.join_unavailable = True
            d.recovery = "account"
            d.active = 0
            d.hint = "acct_join_again"
            return membership(snap.appearance, MembershipRequired((), unavailable=True))

    async def _fundable(
        self, a: CustomerAction, d: Dialog, verified: Sale | None
    ) -> bool:
        if not d.resume_sale:
            return True
        if not verified or not (market := self.supplier(a)):
            return False
        try:
            sales = market.worker().sales
            sales.authorize(a)
            sale = await sales.read(a, d.resume_sale)
            if (
                sale != verified
                or not a.scope
                or sale.sales_revision != a.scope.revision
            ):
                return False
            version = await fragment_policy(a.db, lock=True, sandbox=market.sandbox)
            await sales.recheck(a.db, version, sale)
        except (ConflictError, ValueError, PermissionError):
            return False
        return True

    async def _gateway(
        self,
        customers: Customers,
        actor: int,
        d: Dialog,
        snap: Snapshot,
        cmd: str,
        verified: Sale | None = None,
    ) -> View | None:
        service, key, app = self.gateway, d.deposit, snap.appearance
        create = cmd == "gw_create"
        async with customers.action(actor) as a:
            if not self.sync(a, d) or not (key and service and d.page == "payment"):
                return checkout.unavailable(app)
            screen = Screen(app, d, a.policy.rules)
            if create:
                mode = await checkout.mode(service, a, snap)
                if (
                    not d.gateway
                    or not mode
                    or d.live_checkout != (mode == "production")
                ):
                    return checkout.unavailable(app)
                if d.policy_revision != a.policy.revision:
                    d.start("topup")
                    d.policy_revision = a.policy.revision
                    d.hint = "pay_change"
                    return await self._page(a, screen, snap, "", "", None, False)
                if pending := await self._pending(
                    a, sandbox=not d.live_checkout, method=Method.GATEWAY
                ):
                    d.deposit = pending.id
                    return await self._checkout(a, snap, pending)
                if not await self._fundable(a, d, verified):
                    return checkout.unavailable(app)
                try:
                    await service.reserve(a, key, d.amount, expected_mode=mode)
                except wallet.LimitExceeded as error:
                    d.start("topup")
                    return screen.limit(error.remaining)
            else:
                record = await wallet.get_deposit(a, key)
                if record.method != Method.GATEWAY:
                    raise PermissionError
        # Commit the reservation and release all locks before contacting the provider.
        try:
            if create:
                await service.dispatch(key)
            else:
                await service.reconcile(key)
        except OSError:
            # An interrupted call can still have reached the provider. Read durable state.
            pass
        async with customers.action(actor) as a:
            record = await wallet.get_deposit(a, key)
            if create and record.state == State.REJECTED:
                return checkout.unavailable(app, failed=True)
            return await self._checkout(a, snap, record)

    async def _checkout(
        self, a: CustomerAction, snap: Snapshot, record: Deposit
    ) -> View:
        if record.user_id != a.profile.user_id or record.method != Method.GATEWAY:
            return checkout.unavailable(snap.appearance)
        payment = await self.gateway.payment(a, record.id) if self.gateway else None
        return checkout.payment(snap.appearance, record, payment)

    @staticmethod
    async def _pending(
        a: CustomerAction, *, sandbox: bool, method: Method = Method.CARD
    ) -> Deposit | None:
        for record in await wallet.recent(a, sandbox=sandbox):
            if (
                record.method == method
                and record.sandbox == sandbox
                and record.state
                in {
                    State.OPEN,
                    State.REVIEW,
                    State.UNKNOWN,
                    State.SENDING,
                }
            ):
                return record
        return None

    async def _card(
        self, action: CustomerAction, record: Deposit | None = None
    ) -> Card:
        if action.profile.trial:
            return cards.EMPTY
        if record and (
            not record.destination
            or record.state != State.OPEN
            or record.method != Method.CARD
        ):
            return cards.EMPTY
        if self.card.ready:
            return self.card
        return await cards.destination(
            action.db, self.data_key, record.destination if record else None
        )

    async def _phone(
        self, actor: int, screen: Screen, msg: Message | None
    ) -> View | None:
        d = screen.dialog
        policy = screen.rules.sms
        if not self.phone or (d.page == "contact" and not policy.template_id):
            result = PhoneResult.DISABLED
        elif d.page == "contact":
            if msg is None or own_mobile(msg, waiting_for_contact=True) is None:
                title = "verify_phone"
                if msg:
                    title = (
                        "otp_type"
                        if not msg.contact
                        else "otp_owner"
                        if msg.contact.user_id != actor
                        else "otp_country"
                    )
                v = heading(screen.app, title, "otp_contact")
                v.contact = True
                return v
            result = await self.phone.request(
                msg, waiting_for_contact=True, policy=policy
            )
            if result in {PhoneResult.SENT, PhoneResult.UNKNOWN}:
                d.challenge = msg.message_id
                d.page = "otp"
                if result == PhoneResult.SENT:
                    mobile = own_mobile(msg, waiting_for_contact=True)
                    assert mobile
                    v = heading(screen.app, "otp_code")
                    line(v, screen.app, "otp_sent", suffix=mobile[-4:])
                    line(
                        v,
                        screen.app,
                        "otp_ttl",
                        seconds=str(policy.ttl_seconds).translate(_DIGITS),
                        footer=True,
                    )
                else:
                    v = heading(screen.app, "otp_unknown", "otp_if_sent")
                    wait = await self.phone.wait_seconds(actor, d.challenge)
                    if wait:
                        line(
                            v,
                            screen.app,
                            "otp_seconds",
                            seconds=str(wait).translate(_DIGITS),
                        )
                screen.add(v, "cancel")
                return v
        elif msg and d.challenge:
            result = await self.phone.confirm(actor, d.challenge, msg.text or "")
        else:
            result = PhoneResult.EXPIRED
        if result in {PhoneResult.VERIFIED, PhoneResult.ALREADY_VERIFIED}:
            d.back()
            d.challenge = 0
            d.hint = "otp_verified"
            return None
        if result == PhoneResult.WRONG_CODE:
            v = heading(screen.app, "otp_wrong", "otp_retry")
        else:
            d.page = "phone_error"
            errors = {
                PhoneResult.NUMBER_IN_USE: "otp_in_use",
                PhoneResult.EXPIRED: "otp_expired",
                PhoneResult.LIMITED: "otp_wait",
                PhoneResult.EXHAUSTED: "otp_attempts",
                PhoneResult.DISABLED: "otp_disabled",
            }
            v = heading(screen.app, errors.get(result, "otp_failed"))
            if result == PhoneResult.NUMBER_IN_USE:
                screen.support(v)
            elif result != PhoneResult.DISABLED:
                wait = (
                    await self.phone.wait_seconds(actor, d.challenge or msg.message_id)
                    if self.phone and msg and result == PhoneResult.LIMITED
                    else None
                )
                if wait:
                    line(
                        v,
                        screen.app,
                        "otp_seconds",
                        seconds=str(wait).translate(_DIGITS),
                    )
                else:
                    line(v, screen.app, "pay_later")
                screen.add(
                    v, "resend_code" if result == PhoneResult.EXPIRED else "retry"
                )
        screen.add(v, "cancel")
        return v

    async def _page(
        self,
        a: CustomerAction,
        screen: Screen,
        snap: Snapshot,
        name: str,
        cmd: str,
        msg: Message | None,
        changed: bool,
        photo: Photo | None = None,
        proposal: Proposal | None = None,
        username: str | None = None,
        verified: Sale | None = None,
    ) -> View | None:
        d, app, rules = screen.dialog, screen.app, screen.rules
        show_ton = (
            a.profile.trial
            and a.profile.user_id
            == snap.policy.owner_id
            == getattr(self.shop, "trial_owner_id", 0)
        )
        if d.page == "home":
            return await screen.home(a, snap, name, show_ton and self.ton is not None)
        trial_services = (
            bool(self.data_key.get_secret_value())
            and show_ton
            and snap.trial_owner_id == snap.policy.owner_id
        )
        market = self.supplier(a)
        enabled = not a.scope or a.scope.enabled
        if (
            d.page == "services_trial"
            and d.fragment
            and market
            and (
                d.service_key in ("stars", "premium")
                or d.service_step
                in (
                    "history",
                    "track",
                    "receipt",
                    "unknown",
                    "waiting",
                    "saved",
                    "failed",
                )
            )
        ):
            sales = market.worker().sales
            if d.service_step == "credit" and d.service_id:
                sales.authorize(a)
                previous = await sales.read(a, d.service_id)
                if not a.scope or previous.sales_revision != a.scope.revision:
                    raise PermissionError
                if previous.order.state != orders.Stage.QUOTED:
                    raise PermissionError
                d.resume_sale = d.service_id
                d.start("topup")
            else:
                return await fragment_customer.process(
                    a,
                    d,
                    app,
                    sales,
                    cmd,
                    msg,
                    proposal=proposal,
                    username=username,
                    verified=verified,
                )
        if d.page == "services_trial":
            if not trial_services or not enabled:
                return service_customer.unavailable(app, "sv_blocked")
            if d.fragment:
                return await fragment_customer.process(
                    a, d, app, Sales(PrivateData(self.data_key)), cmd, msg
                )
            flow = service_customer.Flow(
                a, d, app, TrialSales(PrivateData(self.data_key))
            )
            try:
                return await flow.process(cmd, msg)
            except ConflictError:
                raise ton_customer.Interrupted(
                    service_customer.unavailable(app, "sv_stock")
                ) from None
            except (ValueError, PermissionError):
                raise ton_customer.Interrupted(
                    service_customer.unavailable(app)
                ) from None
        if d.page == "ton" or (
            (show_ton or market) and d.page in {"services", "orders"}
        ):
            if d.page == "ton" and not show_ton:
                return service_customer.unavailable(app, "sv_blocked")
            extra = []
            if market and (
                d.page == "services"
                and enabled
                or d.page == "orders"
                and a.profile.eligible
            ):
                extra = await fragment_customer.menu_rows(a, app, d.page, customer=True)
                if not market.sandbox and d.page == "services":
                    extra = [
                        [
                            b
                            for b in row
                            if b.action.removeprefix("fg_buy_") in screen.live_products
                        ]
                        for row in extra
                    ]
                    extra = [row for row in extra if row]
            if trial_services and d.page in {"services", "orders"}:
                legacy = await fragment_customer.menu_rows(a, app, d.page)
                if market:
                    extra.extend(
                        [item for item in row if item.action == "fg_group"]
                        for row in legacy
                        if any(item.action == "fg_group" for item in row)
                    )
                else:
                    extra = list(legacy)
                live = {
                    button.action.removeprefix("fg_buy_")
                    for row in extra
                    for button in row
                }
                for group in await service_customer.menu_rows(a, app, d.page):
                    kept = [
                        b for b in group if b.action.removeprefix("sv_buy_") not in live
                    ]
                    if kept:
                        extra.append(kept)
            if not show_ton:
                if not extra:
                    return None
                view = ton_customer._menu(snap, name, d.page)
                view.keys.extend(extra)
                return service_customer._buttons(view, app, "home")
            view = await ton_customer.process(
                a, d, snap, name, self.ton, cmd, msg, bool(extra)
            )
            if extra:
                view.keys[-1:-1] = extra
            if (
                trial_services
                and d.page == "ton"
                and d.service_id
                and d.ton_step == "credited"
            ):
                service_customer.return_to_quote(app, view)
            return view
        if d.page == "support":
            body = app.messages["support"].render(snap.shop_name, name)
            if (
                not rules.support or not app.buttons["contact_support"].visible
            ) and app.messages["support"] == MESSAGES["support"]:
                body = phrase(app, "acct_support_off")
            v = View(body.html, plain=body.plain)
            screen.support(v)
            return screen.back(v)
        if d.page == "history":
            return screen.history(*await wallet.history(a, d.history_page))
        if d.page not in {"account", "topup", "payment", "unpaid", "amount", "quote"}:
            return None
        if verification.enabled(a, self.verification_service):
            screen.upgrade = not bool(a.profile.full_at)
            if d.page == "account":
                case = await identity.current(a)
                screen.has_case = case is not None and case.state != "cancelled"
        choosing_gateway = d.page in {"amount", "quote"} and d.gateway
        if d.page == "topup":
            d.gateway = False
        if changed and choosing_gateway:
            d.start("topup")
            d.hint = "pay_change"
            choosing_gateway = False
        if choosing_gateway:
            mode = await checkout.mode(self.gateway, a, snap)
            if not mode or d.live_checkout != (mode == "production"):
                return checkout.unavailable(app)
            if pending := await self._pending(
                a, sandbox=not d.live_checkout, method=Method.GATEWAY
            ):
                d.page = "payment"
                d.deposit = pending.id
                return await self._checkout(a, snap, pending)
        s = await wallet.statement(
            a, sandbox=(not d.live_checkout if choosing_gateway else a.profile.trial)
        )
        if not s.matches:
            v = heading(app, "pay_mismatch", "pay_later")
            screen.support(v)
            screen.add(v, "home")
            return v
        if choosing_gateway:
            return screen.amount(a, s, msg)
        sms = bool(
            self.phone
            and rules.sms.template_id
            and app.buttons["send_contact"].visible
            and await sms_enabled(a.db)
        )
        if d.page in {"payment", "unpaid"} and cmd != "get_card":
            if not d.deposit:
                raise ConflictError
            record = await wallet.get_deposit(a, d.deposit)
            if record.method == Method.GATEWAY:
                return await self._checkout(a, snap, record)
            if cmd in {"cancel_invoice", "replace_card"} and can_close(record):
                result = await wallet.cancel_invoice(a, d.deposit)
                if cmd == "replace_card" and result == State.REJECTED:
                    d.start("topup")
                    d.goto("amount")
                    return await self._page(a, screen, snap, name, "", None, False)
                record = await wallet.get_deposit(a, d.deposit)
            elif cmd == "f_claim":
                await wallet.follow_up(a, d.deposit)
                record = await wallet.get_deposit(a, d.deposit)
            elif msg and record.method == Method.CARD and not record.has_image:
                if photo:
                    try:
                        await wallet.submit_receipt(a, d.deposit, photo, self.data_key)
                    except (ValueError, ConflictError):
                        d.hint = "pay_photo_error"
                    record = await wallet.get_deposit(a, d.deposit)
                elif not d.hint:
                    d.hint = "pay_bad_photo"
            if record.sandbox != a.profile.trial:
                s = await wallet.statement(a, sandbox=record.sandbox)
            view = screen.payment(record, await self._card(a, record), s)
            if d.resume_sale and record.state == State.SETTLED:
                service_customer.return_to_quote(app, view)
            return view
        pending = (
            await self._pending(a, sandbox=a.profile.trial) if s.reserved else None
        )
        if pending:
            d.deposit = pending.id
        if d.page == "account":
            return screen.account(a, s, name, snap.shop_name, pending, sms)
        gateway = await checkout.mode(self.gateway, a, snap)
        gateway_button = "gw_production" if gateway == "production" else "gateway"
        if pending:
            d.start("topup")
            d.deposit = pending.id
            if cmd == "get_card":
                d.page = "payment"
                return screen.payment(pending, await self._card(a, pending), s)
            v = heading(app, "pay_pending")
            table(
                v,
                app,
                ("pay_request", money(pending.amount, app)),
                ("pay_trace", str(pending.id)),
            )
            if can_close(pending):
                screen.add(v, "resume_card")
                screen.add(v, "unpaid")
            else:
                screen.add(v, "track")
            if gateway:
                screen.add(v, gateway_button)
            if show_ton:
                screen.add(v, "ton_deposit", "ton_invoices")
            return screen.back(v)
        if not enabled:
            return checkout.unavailable(app)
        if not a.profile.eligible and sms and Method.GATEWAY in rules.methods:
            v = heading(app, "pay_confirm_phone")
            screen.add(v, "verify_phone")
            return screen.back(v)
        destination = (
            await self._card(a)
            if Method.CARD in rules.methods and not a.profile.trial
            else cards.EMPTY
        )
        card = (
            Method.CARD in rules.methods
            and (a.profile.trial or destination.ready)
            and bool(self.data_key.get_secret_value())
            and bool(a.profile.eligible or sms)
        )
        if not card and not (gateway and d.page == "topup"):
            if show_ton and d.page == "topup":
                v = heading(app, "pay_method")
                if a.profile.trial:
                    table(v, app, ("ton_available", money(s.available, app)))
                screen.add(v, "ton_deposit", "ton_invoices")
                return screen.back(v)
            d.start("topup")
            return None
        if not a.profile.eligible:
            d.start("topup")
            v = heading(app, "pay_confirm_phone")
            screen.add(v, "verify_phone")
            return screen.back(v)
        if changed and d.page != "topup":
            d.start("topup")
            d.hint = "pay_change"
        if d.page == "topup":
            if s.remaining < (rules.minimum or 0) and not gateway and not show_ton:
                return screen.limit(s.remaining)
            v = heading(app, "pay_method")
            if card:
                table(v, app, ("acct_left", money(s.remaining, app)))
            elif gateway:
                sandbox = await wallet.statement(a, sandbox=gateway == "sandbox")
                table(v, app, ("acct_left", money(sandbox.remaining, app)))
            methods = (["card"] if card else []) + ([gateway_button] if gateway else [])
            screen.add(v, *methods)
            if show_ton:
                if a.profile.trial:
                    table(v, app, ("ton_available", money(s.available, app)))
                screen.add(v, "ton_deposit", "ton_invoices")
            return screen.back(v)
        if cmd == "get_card" and d.deposit:
            try:
                if not await self._fundable(a, d, verified):
                    return checkout.unavailable(app)
                if a.profile.trial and a.scope:
                    record = await wallet.test_credit(a, d.deposit, d.amount)
                    view = screen.payment(
                        record, cards.EMPTY, await wallet.statement(a)
                    )
                    if d.resume_sale:
                        service_customer.return_to_quote(app, view)
                    return view
                record = await wallet.invoice(
                    a,
                    d.deposit,
                    Method.CARD,
                    d.amount,
                    destination=destination.fingerprint,
                )
            except wallet.LimitExceeded as err:
                d.start("topup")
                return screen.limit(err.remaining)
            return screen.payment(record, destination, await wallet.statement(a))
        if d.page not in {"amount", "quote"}:
            raise ConflictError
        return screen.amount(a, s, msg)
