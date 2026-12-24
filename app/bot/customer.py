"""Private customer navigation. Store operation IDs, never codes or payment data, in Redis."""

import hmac
import re
from dataclasses import dataclass
from html import escape
from uuid import uuid4
from zoneinfo import ZoneInfo

from aiogram import Bot
from aiogram.types import (
    InputRichBlockBlockQuotation,
    InputRichBlockDetails,
    InputRichBlockDivider,
    InputRichBlockFooter,
    InputRichBlockParagraph,
    InputRichBlockSectionHeading,
    InputRichBlockTable,
    Message,
    RichBlockTableCell,
    RichTextCode,
)
from pydantic import SecretStr

from app import identity, wallet
from app.appearance import CUSTOMER, MESSAGES, Appearance
from app.bot import verification
from app.bot.dialog import Dialog, rows
from app.bot.views import Option, View, choice
from app.customers import CustomerAction, Customers, MembershipRequired
from app.identity import Identity
from app.phone import PhoneResult, PhoneVerification, own_mobile
from app.rules import Method, Rules
from app.shop import ConflictError, Shop, Snapshot
from app.wallet import Deposit, State, Statement

_TEHRAN = ZoneInfo("Asia/Tehran")
_DIGITS = str.maketrans("0123456789,", "۰۱۲۳۴۵۶۷۸۹٬")
_METHODS = {
    Method.CARD: "کارت به کارت",
    Method.GATEWAY: "بزن به کارت",
    Method.MANUAL: "شارژ دستی",
}
_STATES = {
    State.OPEN: "در انتظار واریز",
    State.REVIEW: "در حال بررسی",
    State.SETTLED: "تایید شده",
    State.REJECTED: "رد شده",
    State.EXPIRED: "پایان مهلت",
    State.UNKNOWN: "نتیجه نامشخص",
    State.SENDING: "در حال بررسی",
}
_FORMS = {"contact", "otp", "amount", "payment", "kyc"}


def money(value: int) -> str:
    return f"{value:,}".translate(_DIGITS) + " تومان"


def parse_amount(value: str) -> int:
    value = value.strip().translate(
        str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩٬", "01234567890123456789,")
    )
    if not re.fullmatch(r"(?:[0-9]{1,16}|[0-9]{1,3}(?:,[0-9]{3}){1,5})", value):
        return 0
    return int(value.replace(",", ""))


def _start_clock(rules: Rules) -> str:
    hour, minute = divmod(rules.day_start_minutes, 60)
    return f"{hour:02}:{minute:02}".translate(_DIGITS)


def _screen(title: str, body: str = "", *, heading_size: int = 3) -> View:
    view = View(
        f"<b>{escape(title)}</b>",
        blocks=[InputRichBlockSectionHeading(text=title, size=heading_size)],
    )
    if body:
        _line(view, body)
    return view


def _line(view: View, text: str, *, footer: bool = False) -> None:
    assert view.blocks is not None
    view.text += "\n" + escape(text)
    view.blocks.append(
        InputRichBlockFooter(text=text)
        if footer
        else InputRichBlockParagraph(text=text)
    )


def _table(view: View, *pairs: tuple[str, str], details: str = "") -> None:
    """Render the same values for Rich clients and the HTML fallback."""
    assert view.blocks is not None
    cells = []
    if details:
        view.text += "\n\n" + escape(details)
    for name, value in pairs:
        code = name in {"شناسه کاربری", "شناسه پیگیری"}
        label = escape(value)
        view.text += (
            "\n" + escape(name) + "  " + (f"<code>{label}</code>" if code else label)
        )
        cells.append(
            [
                RichBlockTableCell(
                    text=RichTextCode(text=value) if code else value,
                    align="left",
                    valign="middle",
                ),
                RichBlockTableCell(text=name, align="right", valign="middle"),
            ]
        )
    table = InputRichBlockTable(cells=cells)
    if details:
        view.blocks.append(InputRichBlockDetails(summary=details, blocks=[table]))
    else:
        view.blocks.append(table)


def is_form(d: Dialog) -> bool:
    return d.page in _FORMS


def step(d: Dialog, command: str, app: Appearance) -> None:
    """Only invoked after matching the issued callback, message and nonce."""
    d.hint = ""
    if command in {"upgrade", "kyc_status"}:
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
    elif command == "card":
        d.goto("amount")
    elif command == "edit_amount":
        d.page = "amount"
        d.amount = 0
        d.deposit = None
    elif command == "get_card":
        d.page = "payment"
    elif command == "track":
        d.goto("payment")
    elif command == "cancel_invoice" or command == "cancel":
        d.back()
    else:
        d.act(command, app)


@dataclass(frozen=True)
class Card:
    number: SecretStr
    holder: SecretStr
    secret: SecretStr

    @property
    def fingerprint(self) -> bytes:
        destination = f"destination:{self.number.get_secret_value()}:{self.holder.get_secret_value()}"
        return hmac.digest(
            self.secret.get_secret_value().encode(), destination.encode(), "sha256"
        )

    @property
    def ready(self) -> bool:
        return bool(
            re.fullmatch(r"[0-9]{16}", self.number.get_secret_value())
            and self.holder.get_secret_value().strip()
            and len(self.secret.get_secret_value()) >= 32
        )


@dataclass
class Screen:
    app: Appearance
    dialog: Dialog
    rules: Rules
    upgrade: bool = False
    has_case: bool = False

    def add(self, v: View, *ids: str) -> None:
        for line in rows(self.app, (k for k in ids if self.app.buttons[k].visible)):
            v.keys.append([choice(self.app.buttons[k], k) for k in line])

    def back(self, v: View) -> View:
        origin = self.dialog.trail[-1] if self.dialog.trail else "home"
        if origin == "home":
            self.add(v, "home")
        else:
            b = self.app.buttons["back"]
            if b.visible:
                target = self.app.buttons.get(origin)
                if target:
                    b = b.model_copy(update={"title": b.title + " به " + target.title})
                v.keys.append([choice(b, "back")])
        return v

    def support(self, v: View) -> None:
        button = self.app.buttons["contact_support"]
        if self.rules.support and button.visible:
            v.keys.append([choice(button, "contact_support", url=self.rules.support)])

    def limit(self, remaining: int) -> View:
        heading = (
            "مبلغ از سقف امروزت بیشتره" if remaining else "به سقف واریز امروز رسیدی"
        )
        body = f"مانده مجاز امروزت {money(remaining)} است. شروع روز از ساعت {_start_clock(self.rules)} به وقت تهران."
        if self.dialog.page == "amount" and remaining >= (self.rules.minimum or 0):
            body += " مبلغ کمتری بفرست."
        v = _screen(heading, body)
        if self.upgrade:
            self.add(v, "upgrade")
        if self.dialog.page == "amount":
            self.add(v, "cancel")
            return v
        return self.back(v)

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
        heading = self.app.messages["account"].render(shop_name, name).plain
        v = _screen(heading + "  ·  " + name[:64])
        level = (
            "احراز کامل ✅"
            if p.full_at
            else "شماره تاییدشده ✅"
            if p.verified_at
            else "تایید نشده"
        )
        info = [("شناسه کاربری", str(p.user_id)), ("سطح حساب", level)]
        if p.phone_suffix:
            info.append(("شماره موبایل", f"09•• ••• {p.phone_suffix}"))
        _table(v, *info)
        assert v.blocks is not None
        v.blocks.append(InputRichBlockDivider())
        funds = [("موجودی کیف پول", money(s.balance))]
        limit = self.rules.full_limit if p.full_at else self.rules.phone_limit
        if p.verified_at and limit:
            funds.append(("مانده مجاز امروز", money(s.remaining)))
        _table(v, *funds)
        if p.verified_at and limit:
            limits = [
                ("سقف روزانه", money(limit)),
                ("واریز امروز", money(s.credited_today)),
            ]
            if s.reserved:
                limits.append(("در انتظار تایید", money(s.reserved)))
            limits.append(("شروع روز به وقت تهران", _start_clock(self.rules)))
            _table(v, *limits, details="جزئیات سقف واریز")
        if not p.verified_at and sms:
            self.add(v, "verify_phone")
        if pending:
            self.add(v, "track")
        if (
            self.app.buttons["orders"].visible
            and self.app.buttons["orders"].group == "main"
        ):
            self.pair(v, "history", "orders")
        else:
            self.add(v, "history")
        if self.has_case:
            self.add(v, "kyc_status")
        elif self.upgrade:
            self.add(v, "upgrade")
        return self.back(v)

    def history(self, records: list[Deposit]) -> View:
        v = _screen(self.app.buttons["history"].label)
        assert v.blocks is not None
        if not records:
            _line(v, "هنوز تراکنشی نداری.")
        for i, r in enumerate(records):
            if i:
                v.blocks.append(InputRichBlockDivider())
            time = (
                r.created_at.astimezone(_TEHRAN)
                .strftime("%Y/%m/%d · %H:%M")
                .translate(_DIGITS)
            )
            _line(
                v,
                f"{_METHODS[r.method]}  ·  {money(r.amount)}  ·  {_STATES.get(r.state, 'لغو شده')}",
            )
            v.blocks.append(
                InputRichBlockFooter(
                    text=[time + "  ·  ", RichTextCode(text=str(r.id))]
                )
            )
            v.text += f"\n{time}  ·  <code>{r.id}</code>"
        return self.back(v)

    def payment(self, r: Deposit, card: Card, s: Statement) -> View:
        d = self.dialog
        if d.page == "unpaid" and r.state == State.OPEN:
            v = _screen("هنوز واریز نکردی؟", "فقط اگه پولی نفرستادی، فاکتور رو لغو کن.")
            self.add(v, "cancel_invoice")
            return self.back(v)
        if r.state == State.OPEN and r.method == Method.CARD:
            v = _screen(self.app.buttons["card"].label)
            _table(v, ("مبلغ", money(r.amount)), ("شناسه پیگیری", str(r.id)))
            if card.ready and r.destination == card.fingerprint:
                number = card.number.get_secret_value()
                holder = "به نام " + card.holder.get_secret_value()
                assert v.blocks is not None
                v.blocks.append(
                    InputRichBlockBlockQuotation(
                        blocks=[
                            InputRichBlockParagraph(text=RichTextCode(text=number)),
                            InputRichBlockParagraph(text=holder),
                        ]
                    )
                )
                v.text += f"\n<blockquote><code>{number}</code>\n{escape(holder)}</blockquote>"
                until = (
                    r.expires_at.astimezone(_TEHRAN)
                    .strftime("%H:%M")
                    .translate(_DIGITS)
                )
                _line(
                    v,
                    f"تا ساعت {until} به وقت تهران واریز کن و عکس رسید رو همین‌جا بفرست.",
                )
            else:
                _line(
                    v,
                    "فعلا به این کارت واریز نکن. اگه پرداخت کردی، عکس رسید رو همین‌جا بفرست.",
                )
            self.add(v, "unpaid")
            return v
        if r.state == State.SETTLED:
            v = _screen("✅ کیف پولت شارژ شد")
            _table(
                v,
                ("روش شارژ", _METHODS[r.method]),
                ("مبلغ", money(r.amount)),
                ("موجودی کیف پول", money(s.balance)),
                ("شناسه پیگیری", str(r.id)),
            )
            self.add(v, "account")
            return v
        if r.state in {State.REVIEW, State.UNKNOWN, State.SENDING, State.OPEN}:
            v = _screen(
                "🕓 رسیدت در حال بررسیه"
                if r.state == State.REVIEW
                else "🕓 نتیجه پرداخت هنوز مشخص نیست"
            )
            _table(v, ("مبلغ", money(r.amount)), ("شناسه پیگیری", str(r.id)))
            _line(v, "دوباره واریز نکن. نتیجه رو همین‌جا پیگیری کن.", footer=True)
            self.add(v, "track")
        else:
            if r.state == State.EXPIRED:
                v = _screen("مهلت پرداخت تموم شد", "به کارت این فاکتور پولی نفرست.")
            elif r.state == State.REJECTED and r.receipt_message:
                v = _screen("رسیدت تایید نشد")
            else:
                v = _screen("فاکتور لغو شد", "به کارت این فاکتور پولی نفرست.")
            _table(v, ("شناسه پیگیری", str(r.id)))
            if self.rules.support and self.app.buttons["contact_support"].visible:
                _line(v, "اگه واریز کردی، برای پیگیری با پشتیبانی در تماس باش.")
                self.support(v)
        self.add(v, "home")
        return v

    def amount(self, action: CustomerAction, s: Statement, msg: Message | None) -> View:
        d = self.dialog
        low, high = self.rules.minimum, self.rules.maximum
        assert low and high
        if s.remaining < low:
            return self.limit(s.remaining)
        body = f"مبلغ رو به تومان بفرست.\nحداقل {money(low)} و حداکثر {money(min(high, s.remaining))}."
        if msg is not None:
            value = parse_amount(msg.text or "")
            if not value:
                body = "مبلغ رو فقط با عدد بنویس.\nمثلا برای دویست هزار تومان، ۲۰۰۰۰۰ رو بفرست."
            elif value < low:
                body = f"حداقل واریز {money(low)} است. مبلغ بیشتری بفرست."
            elif value > s.remaining:
                return self.limit(s.remaining)
            elif value > high:
                body = f"هر بار تا {money(high)} می‌تونی کارت به کارت کنی. مبلغ کمتری بفرست."
            else:
                wallet.check_request(self.rules, action.profile, Method.CARD, value, s)
                d.amount = value
                # Issued with the preview before the first confirm. A lost reply reuses this UUID.
                d.deposit = uuid4()
                d.page = "quote"
        v = _screen(self.app.buttons["card"].label)
        if d.page == "quote":
            _table(
                v,
                ("مبلغ واریز", money(d.amount)),
                ("مانده مجاز پس از واریز", money(s.remaining - d.amount)),
            )
            self.add(v, "get_card")
            self.pair(v, "edit_amount", "cancel")
        else:
            _line(v, body)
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
        v = _screen("عضویتت بررسی نشد", "کمی بعد دوباره امتحان کن.")
    else:
        body = "بعد از عضویت، «بررسی عضویت» رو بزن."
        v = _screen(
            "برای ادامه عضو این کانال‌ها شو"
            if len(active) > 1
            else "برای ادامه عضو این کانال شو",
            body,
        )
    v.keys = [[Option("channel", "عضویت در " + c.title, url=c.url)] for c in active]
    v.keys.append([choice(app.buttons["check_join"], "check_join")])
    v.hide_keyboard = True
    return v


@dataclass
class CustomerFlow:
    shop: Shop
    phone: PhoneVerification | None
    card: Card
    verification_service: Identity | None = None

    async def render(
        self,
        bot: Bot,
        actor: int,
        name: str,
        d: Dialog,
        snap: Snapshot,
        cmd: str,
        msg: Message | None,
    ) -> View | None:
        customers = Customers(self.shop, bot)
        try:
            if d.page == "kyc":
                return await verification.process(
                    customers, self.verification_service, actor, name, d, snap, cmd, msg
                )
            async with customers.action(actor) as action:
                rules = action.policy.rules
                changed = (
                    d.policy_revision >= 0
                    and d.policy_revision != action.policy.revision
                )
                d.policy_revision = action.policy.revision
                screen = Screen(snap.appearance, d, rules)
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
                        action, screen, snap, name, cmd, msg, changed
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
        except MembershipRequired as error:
            if d.page != "join":
                # Only remember a public entry point. Never replay a payment or form on rejoin.
                d.recovery = next(
                    (p for p in (d.page, *reversed(d.trail)) if p in CUSTOMER), ""
                )
                d.active = 0
            d.start("join")
            return membership(snap.appearance, error)
        except (ConflictError, PermissionError):
            # A rules conflict may also mean a new channel was added.
            d.start("join")
            d.recovery = "account"
            d.active = 0
            d.hint = "شرایط تغییر کرده. وضعیت حساب و پرداختت رو بررسی کن."
            return membership(snap.appearance, MembershipRequired((), unavailable=True))

    async def _phone(
        self, actor: int, screen: Screen, msg: Message | None
    ) -> View | None:
        d = screen.dialog
        policy = screen.rules.sms
        if not self.phone or not policy.template_id:
            result = PhoneResult.DISABLED
        elif d.page == "contact":
            if msg is None or own_mobile(msg, waiting_for_contact=True) is None:
                title = screen.app.buttons["verify_phone"].label
                if msg:
                    if not msg.contact:
                        title = "شماره رو تایپ نکن"
                    elif msg.contact.user_id != actor:
                        title = "این شماره به حساب تلگرامت وصل نیست"
                    else:
                        title = "فقط شماره موبایل ایران پذیرفته می‌شه"
                v = _screen(
                    title, "با دکمه پایین، شماره ایرانی همین حساب تلگرام رو بفرست."
                )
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
                    v = _screen(
                        "📩 کد تایید رو بفرست",
                        f"کد به شماره‌ای که به {mobile[-4:]} ختم می‌شه پیامک شد.",
                    )
                    _line(
                        v,
                        f"مهلت ورود کد  ·  {str(policy.ttl_seconds).translate(_DIGITS)} ثانیه",
                        footer=True,
                    )
                else:
                    v = _screen(
                        "هنوز از ارسال کد مطمئن نیستیم",
                        "اگه کد به دستت رسید، همین‌جا بفرست.",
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
            d.hint = "✅ شماره‌ات تایید شد."
            return None
        if result == PhoneResult.WRONG_CODE:
            v = _screen("کد درست نیست", "دوباره امتحان کن.")
        else:
            d.page = "phone_error"
            errors = {
                PhoneResult.NUMBER_IN_USE: "این شماره قابل ثبت نیست",
                PhoneResult.EXPIRED: "زمان استفاده از کد تموم شد",
                PhoneResult.LIMITED: "هنوز نمی‌تونی کد تازه بگیری",
                PhoneResult.EXHAUSTED: "تعداد تلاش‌ها از حد مجاز گذشت",
                PhoneResult.DISABLED: "تایید شماره فعلا در دسترس نیست",
            }
            v = _screen(errors.get(result, "ارسال کد انجام نشد"))
            if result == PhoneResult.NUMBER_IN_USE:
                screen.support(v)
            elif result != PhoneResult.DISABLED:
                _line(v, "کمی بعد دوباره امتحان کن.")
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
    ) -> View | None:
        d, app, rules = screen.dialog, screen.app, screen.rules
        if d.page == "support":
            body = app.messages["support"].render(snap.shop_name, name).plain
            if (
                not rules.support or not app.buttons["contact_support"].visible
            ) and app.messages["support"] == MESSAGES["support"]:
                body = "امکان ارسال درخواست پشتیبانی هنوز فعال نشده."
            v = _screen(
                app.buttons["support"].label,
                body,
            )
            screen.support(v)
            return screen.back(v)
        if d.page == "history":
            return screen.history(await wallet.recent(a))
        if d.page not in {"account", "topup", "payment", "unpaid", "amount", "quote"}:
            return None
        if verification.enabled(a, self.verification_service):
            screen.upgrade = not bool(a.profile.full_at)
            if d.page == "account":
                case = await identity.current(a)
                screen.has_case = case is not None and case.state != "cancelled"
        s = await wallet.statement(a)
        if not s.matches:
            v = _screen("موجودی در حال بررسیه", "کمی بعد دوباره امتحان کن.")
            screen.support(v)
            screen.add(v, "home")
            return v
        sms = bool(
            self.phone and rules.sms.template_id and app.buttons["send_contact"].visible
        )
        if d.page in {"payment", "unpaid"} and cmd != "get_card":
            if not d.deposit:
                raise ConflictError
            record = await wallet.get_deposit(a, d.deposit)
            if cmd == "cancel_invoice" and record.state == State.OPEN:
                await wallet.cancel_invoice(a, d.deposit)
                record = await wallet.get_deposit(a, d.deposit)
            elif (
                msg is not None
                and record.state == State.OPEN
                and record.method == Method.CARD
            ):
                if msg.photo and not msg.forward_origin:
                    await wallet.submit_receipt(a, d.deposit, msg.message_id)
                    record = await wallet.get_deposit(a, d.deposit)
                else:
                    d.hint = "عکس واضح رسید رو بفرست. نیازی به واریز دوباره نیست."
            return screen.payment(record, self.card, s)
        pending = None
        if s.reserved:
            for record in await wallet.recent(a):
                if record.state in {
                    State.OPEN,
                    State.REVIEW,
                    State.UNKNOWN,
                    State.SENDING,
                }:
                    pending = record
                    d.deposit = record.id
                    break
        if d.page == "account":
            return screen.account(a, s, name, snap.shop_name, pending, sms)
        if pending:
            d.start("topup")
            d.deposit = pending.id
            if cmd == "get_card":
                d.page = "payment"
                return screen.payment(pending, self.card, s)
            v = _screen(
                app.buttons["topup"].label,
                "یک پرداخت باز داری. اول وضعیتش رو بررسی کن.",
            )
            _table(v, ("شناسه پیگیری", str(pending.id)))
            screen.add(v, "track")
            return screen.back(v)
        limit = rules.full_limit if a.profile.full_at else rules.phone_limit
        if (
            Method.CARD not in rules.methods
            or not self.card.ready
            or not limit
            or (not a.profile.verified_at and not sms)
        ):
            d.start("topup")
            return None
        if not a.profile.verified_at:
            d.start("topup")
            v = _screen(
                app.buttons["topup"].label,
                "برای شارژ تومانی، اول شماره موبایلت رو تایید کن.",
            )
            screen.add(v, "verify_phone")
            return screen.back(v)
        if changed and d.page != "topup":
            d.start("topup")
            d.hint = "شرایط واریز تغییر کرده. مبلغ مجاز رو دوباره بررسی کن."
        if d.page == "topup":
            if s.remaining < (rules.minimum or 0):
                return screen.limit(s.remaining)
            v = _screen(app.buttons["topup"].label, "روش پرداخت رو انتخاب کن.")
            _table(v, ("مانده مجاز امروز", money(s.remaining)))
            screen.add(v, "card")
            return screen.back(v)
        if cmd == "get_card" and d.deposit:
            try:
                record = await wallet.invoice(
                    a,
                    d.deposit,
                    Method.CARD,
                    d.amount,
                    destination=self.card.fingerprint,
                )
            except wallet.LimitExceeded as err:
                d.start("topup")
                return screen.limit(err.remaining)
            return screen.payment(record, self.card, s)
        if d.page not in {"amount", "quote"}:
            raise ConflictError
        return screen.amount(a, s, msg)
