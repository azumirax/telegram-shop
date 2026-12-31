"""Persistent Telegram appearance. Operational IDs and privileges are never user input."""

import html
import re
from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.appearance_text import (
    BUTTON_GROUPS,
    EDITOR_BUTTONS,
    EDITOR_TEXT,
    ERROR_TEXT,
    MANAGEMENT_TEXT,
    MESSAGE_GROUPS,
    SYSTEM_TEXT,
    WELCOME_TEXT,
)
from app.fragment_notice_text import (
    CONNECTION_TEXT,
    NOTICE_BUTTONS,
    NOTICE_PRIMARY,
    NOTICE_TEXT,
)
from app.fragment_text import FRAGMENT_BUTTONS, FRAGMENT_PRIMARY, FRAGMENT_TEXT
from app.payment_text import PAYMENT_BUTTONS, PAYMENT_TEXT
from app.service_admin_text import (
    SERVICE_ADMIN_BUTTONS,
    SERVICE_ADMIN_PRIMARY,
    SERVICE_ADMIN_TEXT,
)
from app.service_text import SERVICE_BUTTONS, SERVICE_PRIMARY, SERVICE_TEXT
from app.ton_admin_text import ADMIN_BUTTONS, ADMIN_TEXT
from app.ton_text import TON_BUTTONS, TON_PRIMARY, TON_TEXT

Color = Literal["default", "primary", "success", "danger"]
CONTROLS = re.compile(r"[\x00-\x09\x0b-\x1f\x7f\u202a-\u202e\u2066-\u2069]")
# Single emoji incl. flags, skin tones, ZWJ sequences and keycaps. Not several icons.
_BASE = r"[\U0001f000-\U0001faff\u2300-\u23ff\u2600-\u27ff\u2b00-\u2bff©®™↔-↙↩↪‼⁉ℹ〰〽㊗㊙]️?[🏻-🏿]?"
EMOJI = re.compile(rf"(?:{_BASE})(?:\u200d{_BASE})*|[🇦-🇿]{{2}}|[0-9#*]️?\u20e3")
_EXAMPLE = {
    "amount": "۲۰۰٬۰۰۰ تومان",
    "remaining": "۵۰٬۰۰۰ تومان",
    "uid": "1024",
    "reference": "H-2754",
    "bank_ref": "R-384102",
    "holder": "فروشگاه نمونه",
    "card_number": "0000000000000000",
    "level": "سطح اول",
    "status": "در حال بررسی",
    "balance": "۴۸۰٬۰۰۰ تومان",
    "clock": "۰۰:۰۰",
    "date": "۱۴۰۵/۰۹/۲۴",
    "period": "۲۴ ساعت",
    "page": "۱",
    "minimum": "۵۰٬۰۰۰ تومان",
    "maximum": "۶۵۰٬۰۰۰ تومان",
    "phone": "09•• ••• 1234",
    "seconds": "۶۰",
    "number": "۳",
    "title": "نمونه",
    "method": "کارت به کارت",
    "count": "۲",
    "actor": "مدیر",
    "action": "بررسی رسید",
    "detail": "پیگیری واریز",
    "currency": "تومان",
    "transfer": "۲٬۰۰۰٬۰۰۰ ریال",
    "used": "۴۰۰٬۰۰۰ تومان",
    "limit": "۶۵۰٬۰۰۰ تومان",
    "reserved": "۲۰۰٬۰۰۰ تومان",
    "current": "۱",
    "time": "۱۴:۲۵",
    "draft_hours": "۲۴",
    "pending_days": "۷",
    "approved_hours": "۲۴",
    "correction_days": "۷",
    "rejected_days": "۷",
    "full_limit": "۱۰٬۰۰۰٬۰۰۰ تومان",
    "phone_limit": "۶۵۰٬۰۰۰ تومان",
    "case_id": "K-1024",
    "suffix": "۱۲۳۴",
    "field": "تعهدنامه",
    "reason": "توضیح نمونه",
}
_VARIABLE = re.compile(r"\{(first_name|shop_name|" + "|".join(_EXAMPLE) + r")\}")
_TAG = re.compile(
    r"</?(?:b|strong|i|em|u|s|code|pre|tg-spoiler|blockquote)>|<blockquote expandable>"
    r'|<tg-emoji emoji-id="[1-9][0-9]{0,19}">|</tg-emoji>'
    r'|<a href="https://[a-zA-Z0-9.-]+(?:/[^"<>\s{}]*)?">|</a>'
)


class Model(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)


BACK_ACTIONS = frozenset(
    {
        "home",
        "back",
        "gw_history",
        "gw_back",
        "kyc_account",
        "f_queue",
        "return_manage",
        "return_edit",
        "ton_back",
        "ton_buy_again",
        "ta_back",
        "sv_back",
        "service_admin_back",
    }
)
_RETIRED_COPY = {
    "ton_copy_quantity",
    "ton_copy_paid",
    "ta_copy",
    "ta_tx",
}


class Button(Model):
    title: str = Field(min_length=1, max_length=32)
    emoji: str = Field(default="", max_length=24)
    custom_emoji_id: str = Field(default="", pattern=r"^([1-9][0-9]{0,19})?$")
    color: Color = "default"
    custom_color: bool = Field(default=False, exclude_if=lambda value: not value)
    group: str
    row: int = Field(ge=1, le=99)
    position: int = Field(ge=1, le=8)
    visible: bool = True

    @field_validator("title")
    @classmethod
    def title_is_text(cls, value: str) -> str:
        if (
            value != value.strip()
            or CONTROLS.search(value)
            or "\n" in value
            or value.startswith("/")
        ):
            raise ValueError("Invalid title")
        return value

    @model_validator(mode="after")
    def check_emoji(self) -> Self:
        if (self.emoji or self.custom_emoji_id) and not EMOJI.fullmatch(self.emoji):
            raise ValueError("Expected one fallback emoji")
        return self

    @property
    def label(self) -> str:
        return f"{self.emoji} {self.title}".strip()


def _plain(source: str) -> str:
    # Accept only Bot API entity tags. Attributes never contain template variables.
    stack: list[str] = []
    parts: list[str] = []
    pos = 0
    for tag in _TAG.finditer(source):
        part = source[pos : tag.start()]
        if "<" in part or ">" in part:
            raise ValueError("Unsupported HTML")
        parts.append(html.unescape(part))
        pos = tag.end()
        name = tag.group()[1:-1].split()[0]
        if name.startswith("/"):
            if not stack or stack.pop() != name[1:]:
                raise ValueError("Unbalanced HTML")
        else:
            stack.append(name)
    tail = source[pos:]
    if stack or "<" in tail or ">" in tail:
        raise ValueError("Invalid HTML")
    return "".join(parts) + html.unescape(tail)


def variables(text: str) -> set[str]:
    return set(_VARIABLE.findall(text))


def example(field: str) -> str:
    """Only shown in the editor. Delivery always needs the actual value."""
    if field == "first_name":
        return "سارا"
    if field == "shop_name":
        return "هما"
    return _EXAMPLE[field]


class Message(Model):
    html: str = Field(min_length=1, max_length=3000)
    plain: str = Field(min_length=1, max_length=750)

    custom_plain: bool = Field(default=False, exclude_if=lambda value: not value)

    @model_validator(mode="after")
    def check_template(self) -> Self:
        source = _plain(self.html)
        if not self.custom_plain and source != self.plain:
            raise ValueError("Invalid fallback")
        for text in (source, self.plain, self.html):
            if not text.replace("‌", "").strip() or CONTROLS.search(text):
                raise ValueError("Empty message or control character")
            rest = _VARIABLE.sub("", text)
            if "{" in rest or "}" in rest or len(_VARIABLE.findall(text)) > 12:
                raise ValueError("Invalid template variable")
        if len(source) > 750 or variables(source) != variables(self.html):
            raise ValueError("Invalid message body")
        return self

    @property
    def source(self) -> str:
        return _plain(self.html)

    def sample(self, shop_name: str) -> Self:
        return self.render(shop_name, "سارا", **_EXAMPLE)

    def render(self, shop_name: str, first_name: str, **fields: str) -> Self:
        values = {
            "shop_name": shop_name,
            "first_name": first_name[:64],
            **fields,
        }
        # Values are substituted once, never treated as template source.
        return self.model_copy(
            update={
                "plain": _VARIABLE.sub(lambda m: values[m[1]], self.plain),
                "html": _VARIABLE.sub(lambda m: html.escape(values[m[1]]), self.html),
            }
        )


def _buttons() -> dict[str, Button]:
    groups: dict[str, list[list[tuple[str, str, str]]]] = {
        "main": [
            [("services", "خدمات فروشگاه", "🛍️")],
            [("account", "حساب کاربری", "👤"), ("topup", "افزایش موجودی", "💳")],
            [("orders", "سفارش‌های من", "📦"), ("support", "پشتیبانی", "🎧")],
            [("invite", "دعوت دوستان", "👥"), ("guide", "راهنما", "📖")],
        ],
        "management": [[("manage", "مدیریت", "⚙️")]],
        "admin": [
            [("appearance", "مدیریت ظاهر و منوها", "")],
            [],
            [
                ("receipt_queue", "صف رسیدها", "🧾"),
                ("manual_credit", "شارژ دستی", "💳"),
            ],
            [("settings", "تنظیمات", "")],
            [("panel", "پنل وب فروشگاه", "")],
            [("ton_admin", "مدیریت TON", "💎")],
            [("service_admin", "مدیریت خدمات تلگرام", "🛍️")],
        ],
        "finance": PAYMENT_BUTTONS,
        "ton": TON_BUTTONS,
        "ton_admin": ADMIN_BUTTONS,
        "service": [*SERVICE_BUTTONS, *FRAGMENT_BUTTONS],
        "service_admin": [*SERVICE_ADMIN_BUTTONS, *NOTICE_BUTTONS],
        "settings": [[("web_settings", "تنظیمات فروشگاه در وب", "")]],
        "editor_tools": EDITOR_BUTTONS,
        "menus": [
            *[[("buttons_" + key, title, "")] for key, title in BUTTON_GROUPS.items()],
            *[
                [("messages_" + key, title, "")]
                for key, title in MESSAGE_GROUPS.items()
            ],
        ],
        "shared": [
            [("home", "بازگشت به منوی اصلی", "")],
            [("back", "بازگشت", ""), ("cancel", "انصراف", "")],
        ],
        "identity": [
            [("check_join", "بررسی عضویت", "")],
            [("verify_phone", "تایید شماره", "📱")],
            [("send_contact", "ارسال شماره من", "📱")],
            [("resend_code", "ارسال دوباره کد", "")],
            [("retry", "تلاش دوباره", "")],
            [("history", "سوابق واریز", "🧾")],
            [("upgrade", "ارتقای سطح", "⬆️")],
            [("contact_support", "ارتباط با پشتیبانی", "🎧")],
            [("channel", "عضویت در", "")],
        ],
        "payments": [
            [("card", "کارت به کارت", "💳")],
            [("gateway", "بزن به کارت · آزمایشی", "🏦")],
            [("get_card", "دریافت شماره کارت", "")],
            [("edit_amount", "ویرایش مبلغ", "")],
            [("unpaid", "تغییر مبلغ یا لغو", "")],
            [("cancel_invoice", "لغو درخواست", "")],
            [("pay_gateway", "باز کردن درگاه", "")],
            [("track", "پیگیری پرداخت", "")],
            [("resume_card", "ادامه و ارسال رسید", "")],
            [("replace_card", "واریز نکردم، تغییر مبلغ", "")],
            [("gw_create", "ساخت لینک پرداخت", "")],
            [("gw_check", "بررسی وضعیت", "")],
            [("gw_history", "بازگشت به سوابق", "")],
            [("gw_back", "بازگشت به افزایش موجودی", "")],
            [("gw_production", "بزن به کارت", "🏦")],
            [("copy_card", "کپی شماره کارت", "")],
            [("copy_trace", "کپی شناسه پیگیری", "")],
            [("copy_uid", "کپی شناسه کاربری", "")],
        ],
        "kyc": [
            [("kyc_start", "شروع احراز", "")],
            [("kyc_pause", "ذخیره و ادامه بعد", "")],
            [("kyc_resume", "ادامه احراز", "")],
            [("kyc_status", "وضعیت احراز", "")],
            [("kyc_submit", "ثبت پرونده", "")],
            [("kyc_edit", "ویرایش مدارک", "")],
            [("kyc_card", "عکس کارت", ""), ("kyc_pledge", "تعهدنامه", "")],
            [("kyc_video", "ویدیو", ""), ("kyc_pan", "شماره کارت", "")],
            [("kyc_fix", "اصلاح مدرک", "")],
            [("kyc_again", "درخواست تازه", "")],
            [("kyc_restart", "شروع دوباره", "")],
            [("kyc_check", "بررسی وضعیت", "")],
            [("kyc_discard", "حذف پیش‌نویس", "")],
            [("kyc_account", "بازگشت به حساب کاربری", "")],
        ],
        "editor": [
            [("title", "عنوان", ""), ("color", "رنگ", ""), ("icon", "آیکون", "")],
            [("layout", "چینش", ""), ("group", "گروه منو", "")],
            [("hide", "پنهان کردن", ""), ("reset", "بازنشانی به پیش‌فرض", "")],
            [("preview", "پیش‌نمایش", "")],
        ],
    }
    colors: dict[str, Color] = {
        "get_card": "success",
        "gw_create": "success",
        "save": "success",
        "save_reset": "danger",
        "primary": "primary",
        "danger": "danger",
        "success": "success",
        "f_approve": "success",
        "f_confirm": "success",
        "f_resolve": "success",
        "f_reject": "danger",
        "f_final_reject": "danger",
        "kyc_submit": "success",
        "kyc_discard": "danger",
        "cancel_invoice": "danger",
        "ton_confirm": "success",
        "ton_cancel": "danger",
        "ta_pause": "danger",
        "ta_stop": "danger",
        "sv_confirm": "success",
        "sv_cancel": "danger",
        "service_admin_pause": "danger",
        "service_admin_confirm": "danger",
    }
    for key in (
        "receipt_queue",
        "manual_credit",
        "messages",
        "reason",
        "place",
        "use_icon",
        "check",
        "f_next",
        "f_open",
        "f_follow",
        "f_match",
        "services",
        "account",
        "topup",
        "appearance",
        "preview",
        "channel",
        "check_join",
        "verify_phone",
        "send_contact",
        "resend_code",
        "retry",
        "upgrade",
        "kyc_start",
        "kyc_resume",
        "kyc_status",
        "kyc_fix",
        "kyc_again",
        "kyc_restart",
        "kyc_check",
        "card",
        "gateway",
        "pay_gateway",
        "track",
        "ton_admin",
        "ta_orders",
        "ta_issues",
        "ta_check",
        *TON_PRIMARY,
        "service_admin",
        *SERVICE_PRIMARY,
        *SERVICE_ADMIN_PRIMARY,
        *FRAGMENT_PRIMARY,
        *NOTICE_PRIMARY,
    ):
        colors[key] = "primary"
    return {
        key: Button(
            title=title,
            emoji=emoji,
            group=group,
            row=r,
            position=i,
            color="danger" if key in BACK_ACTIONS else colors.get(key, "default"),
        )
        for group, rows in groups.items()
        for r, row in enumerate(rows, 1)
        for i, (key, title, emoji) in enumerate(row, 1)
    }


BUTTONS = _buttons()
CUSTOMER = tuple(key for key, b in BUTTONS.items() if b.group == "main")
MESSAGE_LABELS = {"welcome": "پیام خوشامد", **{k: BUTTONS[k].title for k in CUSTOMER}}


def _message(rich: str) -> Message:
    return Message(html=rich, plain=_plain(rich))


MESSAGES = {
    "welcome": _message(
        "<b>✨ سلام {first_name} عزیز، خوش اومدی!</b>\n"
        "به {shop_name}، فروشگاه خدمات تلگرام، خوش اومدی."
    ),
    "services": _message("هنوز خدمتی برای سفارش در دسترس نیست."),
    "account": _message("👤 حساب کاربری"),
    "topup": _message(
        "در حال حاضر امکان افزایش موجودی وجود نداره و فروشگاه پرداختی نمی‌پذیره."
    ),
    "orders": _message(
        "هنوز امکان ثبت سفارش وجود نداره. وقتی خرید فعال بشه، سفارش‌ها و وضعیت هر کدوم رو اینجا می‌بینی."
    ),
    "support": _message(
        "برای پیگیری پرداخت یا دریافت راهنمایی با پشتیبانی در تماس باش."
    ),
    "invite": _message(
        "دعوت دوستان هنوز فعال نیست. وقتی فعال بشه، لینک دعوتت رو از همین‌جا می‌گیری."
    ),
    "guide": _message(
        "برای شارژ کیف پول، از کیبورد پایین «افزایش موجودی» رو بزن.\nبرای رفتن به بخش دیگه از دکمه‌های پایین استفاده کن. با «بازگشت» هم به صفحه قبل می‌رسی."
    ),
}


# هر پیام از همان ویرایشگر تاییدشده با پیش‌نمایش، دلیل و تاریخچه می‌گذرد.
_KYC: dict[str, tuple[str, str]] = {
    "intro": (
        "شروع و رضایت",
        "🪪 احراز کامل\nبا تایید پرونده، سقف واریز روزانه‌ات به <b>{full_limit}</b> می‌رسه.\nکارت بانکی، مدرک شناسایی عکس‌دار و کاغذ و خودکار آماده کن.",
    ),
    "privacy": (
        "حریم خصوصی",
        "حریم خصوصی و زمان حذف\nفقط مالک یا مدیر مجاز مدارک رو می‌بینه. پیش‌نویس تا {draft_hours} ساعت، پرونده در صف تا {pending_days} روز و مدارک بعد از تایید تا {approved_hours} ساعت نگهداری می‌شن. برای اصلاح {correction_days} روز فرصت داری و مدارک پرونده رد شده تا {rejected_days} روز می‌مونن. چت ربات رمزنگاری سرتاسری نداره. حذف نسخه فروشگاه، حذف نسخه‌های تلگرام رو تضمین نمی‌کنه.",
    ),
    "card": (
        "عکس کارت بانکی",
        "۱ از ۴ · عکس کارت بانکی\nعکس کارت فیزیکی خودت رو بفرست. فقط <b>نام دارنده و چهار رقم آخر</b> دیده بشه.\nنام و نام خانوادگی\n<code>•••• •••• •••• ۱۲۳۴</code>\nعکس تا ۵ مگابایت، بدون توضیح و بدون فوروارد.",
    ),
    "pledge": (
        "تعهدنامه و مدرک",
        "۲ از ۴ · تعهدنامه و مدرک\nاین متن رو با دست بنویس، تاریخ بزن و امضا کن.",
    ),
    "pledge_text": (
        "متن تعهدنامه",
        "اینجانب [نام و نام خانوادگی]، دارنده کارت بانکی با چهار رقم پایانی [چهار رقم]، برای احراز هویت در فروشگاه {shop_name} درخواست می‌دهم. مدارک متعلق به من است و با بررسی آن‌ها برای تایید هویت و مالکیت کارت موافقم. برای پرداخت فقط از کارت خودم استفاده می‌کنم.\nتاریخ و امضا",
    ),
    "proof": (
        "راهنمای عکس مدرک",
        "یک عکس از برگه کنار کارت ملی، شناسنامه یا رسید عکس‌دار کارت ملی بفرست. نام و عکس مدرک پیدا باشه. عکس تا ۵ مگابایت، بدون توضیح و بدون فوروارد.",
    ),
    "video": (
        "ویدیوی رضایت",
        "۳ از ۴ · ویدیوی رضایت\nیک ویدیوی کوتاه یا پیام ویدیویی تا ۱۵ مگابایت بفرست. صورتت روشن و صدات واضح باشه. توی همون ویدیو، برگه امضا شده، مدرک و کارت پوشیده رو نشون بده و بگو",
    ),
    "statement": (
        "متن رضایت ویدیویی",
        "من [نام و نام خانوادگی] هستم. برای احراز هویت در فروشگاه {shop_name} با بررسی مدارکم موافقم.",
    ),
    "pan": (
        "شماره کارت",
        "۴ از ۴ · شماره کارت\nشماره ۱۶ رقمی همین کارت رو با عدد بفرست. بعد از دریافت، پیام شماره کارت رو تا جای ممکن پاک می‌کنیم.",
    ),
    "review": (
        "مرور پرونده",
        "📋 مرور پرونده\nبا ثبت، اجازه بررسی این مدارک رو به مسئول مجاز فروشگاه می‌دی.",
    ),
    "received": ("وضعیت دریافت مدارک", "دریافت شد"),
    "ending": ("چهار رقم پایانی", "پایان {suffix}"),
    "edit": ("ویرایش مدارک", "ویرایش مدارک\nکدوم بخش رو دوباره می‌فرستی؟"),
    "bad_photo": (
        "خطای دریافت عکس",
        "عکس قابل بررسی نیست\nیک عکس واضح تا ۵ مگابایت، بدون توضیح و بدون فوروارد بفرست.",
    ),
    "bad_video": (
        "خطای دریافت ویدیو",
        "فایل ویدیو دریافت نشد\nویدیو یا پیام ویدیویی تا ۱۵ مگابایت بفرست. اگه ارسال قطع شده، دوباره فقط همین مرحله رو انجام بده.",
    ),
    "bad_pan": (
        "خطای شماره کارت",
        "این شماره کارت قابل ثبت نیست\nشماره ۱۶ رقمی کارت خودت رو بررسی کن و دوباره بفرست.",
    ),
    "save_error": (
        "خطای ذخیره مدارک",
        "ذخیره مدرک تایید نشد\nاول وضعیت پرونده رو بررسی کن. مراحل قبلی محفوظ هستن.",
    ),
    "resume": (
        "ادامه پرونده",
        "ادامه احراز کامل\nپیش‌نویست تا {draft_hours} ساعت بعد از آخرین تغییر می‌مونه.",
    ),
    "discard": (
        "تایید حذف",
        "پیش‌نویس رو حذف می‌کنی؟\nمدارک این پیش‌نویس از فروشگاه پاک می‌شن.",
    ),
    "cancelled": ("حذف انجام شد", "پیش‌نویس حذف شد\nسطح حسابت تغییری نکرد."),
    "expired": (
        "پایان مهلت",
        "مهلت پرونده تموم شد\nمدارک از فروشگاه حذف شدن. برای بررسی تازه، دوباره شروع کن.",
    ),
    "pending": (
        "صف بررسی",
        "🕓 پرونده در صف بررسیه\nشناسه پرونده <code>{case_id}</code>\nنتیجه رو همین‌جا بهت خبر می‌دیم. تا اون موقع سقف روزانه‌ات {phone_limit} است.",
    ),
    "unknown": (
        "وضعیت نامعلوم",
        "نتیجه ثبت هنوز مشخص نیست\nمدارک رو دوباره نفرست. وضعیت همین پرونده رو بررسی کن.",
    ),
    "correction": (
        "نیاز به اصلاح",
        "{field} باید اصلاح بشه\n{reason}\nبرای اصلاح {correction_days} روز فرصت داری. بقیه مدارک محفوظ هستن.",
    ),
    "rejected": ("رد پرونده", "پرونده تایید نشد\n{reason}"),
    "approved": (
        "تایید پرونده",
        "✅ احراز هویتت کامل شد\nسقف واریز روزانه‌ات به <b>{full_limit}</b> رسید.",
    ),
    "off": ("توقف احراز", "احراز کامل فعلا در دسترس نیست\nکمی بعد دوباره امتحان کن."),
    "trial": (
        "احراز آزمایشی",
        "🪪 احراز کامل\nمدارک رو در چهار مرحله می‌فرستی.\n<b>این پرونده آزمایشیه و برای تایید ارسال نمی‌شه.</b>",
    ),
}
KYC_MESSAGES = {"kyc_" + key: name for key, (name, _) in _KYC.items()}
MESSAGES.update({"kyc_" + key: _message(text) for key, (_, text) in _KYC.items()})
MESSAGE_LABELS.update(KYC_MESSAGES)


def _payment_group(key: str) -> str:
    if key.startswith("gw_") or key == "notice_gateway_test":
        return "gateways"
    if key == "notice_photo" or "caption" in key:
        return "captions"
    if key in {"admin_uid", "admin_amount", "admin_disabled"}:
        return "manual"
    if key in {
        "pay_card",
        "pay_gateway",
        "pay_method",
        "pay_before",
        "pay_precise",
        "pay_holder",
        "pay_copy",
        "pay_disabled",
        "pay_uncertain",
        "pay_no_repeat",
    }:
        return "gateways"
    if key in {
        "pay_trace",
        "pay_unpaid",
        "pay_cancel",
        "pay_send",
        "pay_bad_photo",
        "pay_photo_error",
        "pay_choose",
        "pay_paid",
        "pay_waiting",
        "pay_old",
        "pay_closed",
        "pay_denied",
        "pay_no_more",
        "pay_late",
        "pay_reason",
    }:
        return "receipts"
    return {
        "acct": "account",
        "otp": "sms",
        "notice": "receipts",
        "admin": "admin",
    }.get(key.partition("_")[0], "payments")


MESSAGE_GROUP = {k: "kyc" if k in KYC_MESSAGES else "main" for k in MESSAGES}
for _group, _catalog in (
    ("system", SYSTEM_TEXT),
    ("errors", ERROR_TEXT),
    ("settings", MANAGEMENT_TEXT),
    ("editor", EDITOR_TEXT),
    ("", PAYMENT_TEXT),
    ("ton", TON_TEXT),
    ("ton_admin", ADMIN_TEXT),
    ("main", WELCOME_TEXT),
    ("service", SERVICE_TEXT),
    ("service_admin", SERVICE_ADMIN_TEXT),
    ("service", FRAGMENT_TEXT),
    ("service_admin", NOTICE_TEXT),
):
    for _id, (_label, _body) in _catalog.items():
        if _id in MESSAGES:
            raise ValueError("Duplicate message ID")
        MESSAGES[_id] = _message(_body)
        MESSAGE_LABELS[_id] = _label
        MESSAGE_GROUP[_id] = _group or _payment_group(_id)


# The editor lists labels in subject order. IDs remain unrelated to editable text.
for _index, (_id, _label) in enumerate(MESSAGE_LABELS.items()):
    # Keep existing label coordinates stable for saved phase-three editors.
    _row, _col = divmod(_index % 396, 4)
    BUTTONS["label_" + _id] = Button(
        title=_label,
        group="labels",
        row=_row + 1,
        position=_col + 1 + 4 * (_index // 396),
    )


def optional_fields(key: str) -> set[str]:
    if (
        key in SYSTEM_TEXT
        or key in WELCOME_TEXT
        or key in EDITOR_TEXT
        or key in ERROR_TEXT
        or key in PAYMENT_TEXT
        or key in TON_TEXT
        or key in ADMIN_TEXT
        or key in SERVICE_TEXT
        or key in SERVICE_ADMIN_TEXT
        or key in FRAGMENT_TEXT
        or key in NOTICE_TEXT
    ):
        return set()
    if key in MANAGEMENT_TEXT:
        return {"shop_name"} if "{shop_name}" in MESSAGES[key].plain else set()
    return {"shop_name", "first_name"}


def required_fields(key: str) -> set[str]:
    return variables(MESSAGES[key].plain) - optional_fields(key)


def message_limit(key: str) -> int:
    if key in {
        "stale",
        "unavailable",
        "saving",
        "admin_denied",
        "acct_not_joined",
        "acct_join_retry",
    }:
        return 200
    if key in {
        "acct_trial",
        "acct_verified",
        "acct_unverified",
        "acct_full",
        "pay_open",
        "pay_review",
        "pay_settled",
        "pay_rejected",
        "pay_issue",
        "pay_cancelled",
        "pay_expired",
        "pay_sending",
        "pay_unknown",
    }:
        return 96
    if key in {"acct_unit", "gw_rial", "ton_unit", "ta_usdt"}:
        return 32
    if key in {
        "edit_visible",
        "edit_hidden",
        "edit_normal",
        "edit_premium",
        "edit_previous",
        "edit_default",
        "edit_new",
    }:
        return 32
    return 750


def validate_message(key: str, message: Message) -> None:
    if key not in MESSAGES:
        raise ValueError("Unknown message ID")
    required, optional = required_fields(key), optional_fields(key)
    for text in (message.html, message.plain):
        if key in CONNECTION_TEXT and re.search(
            r"(?i)<a\s|://|\b(?:www\.|t\.me/)|\b[a-z0-9-]+(?:\.[a-z0-9-]+)*\.[a-z]{2,}\b",
            text,
        ):
            raise ValueError("در هشدار اتصال فرگمنت پیوند قرار ندهید.")
        if variables(text) - optional != required:
            raise ValueError("Invalid message variables")
    if max(len(message.source), len(message.plain)) > message_limit(key):
        raise ValueError("Message exceeds length limit")
    if key == "notice_photo":
        # A Telegram caption is capped at 1024 characters after substitution.
        widths = {
            "uid": 16,
            "level": 96,
            "amount": 128,
            "reference": 36,
            "time": 16,
            "status": 96,
        }
        for part in (message.source, message.plain):
            if len(_VARIABLE.sub(lambda m: "0" * widths[m[1]], part)) > 1024:
                raise ValueError("Caption may exceed limit")


def system(app: "Appearance | None", key: str) -> str:
    """Plain text for short Telegram responses without HTML or keyboard support."""
    return (app.messages if app else MESSAGES)[key].plain


class Appearance(Model):
    buttons: dict[str, Button] = Field(
        default_factory=lambda: {k: b.model_copy() for k, b in BUTTONS.items()}
    )
    messages: dict[str, Message] = Field(
        default_factory=lambda: {k: m.model_copy() for k, m in MESSAGES.items()}
    )

    @field_validator("buttons")
    @classmethod
    def extend_legacy_buttons(cls, value: dict[str, Button]) -> dict[str, Button]:
        # تنظیمات ذخیره شده و پیش‌نویس باز فاز دوم گروه‌های تازه را ندارند.
        legacy = {
            "ton_new": "ساخت فاکتور تازه",
            "ton_copy_order": "کپی شماره سفارش",
            "unpaid": "هنوز پرداخت نکردم",
            "cancel_invoice": "لغو فاکتور",
            "gateway": "بزن به کارت",
            "pay_gateway": "پرداخت در درگاه",
        }
        for name, old in legacy.items():
            if name in value and value[name].title == old:
                value[name] = value[name].model_copy(
                    update={"title": BUTTONS[name].title}
                )
        for key in _RETIRED_COPY:
            value.pop(key, None)
        for key in BACK_ACTIONS & value.keys():
            button = value[key]
            old_color = "primary" if key == "ton_buy_again" else "default"
            if not button.custom_color and button.color == old_color:
                value[key] = button.model_copy(update={"color": "danger"})
        occupied = {(b.group, b.row, b.position) for b in value.values()}
        for key, default in BUTTONS.items():
            if key in value or not (
                default.group
                in {
                    "identity",
                    "payments",
                    "kyc",
                    "finance",
                    "ton",
                    "ton_admin",
                    "service",
                    "service_admin",
                    "editor_tools",
                    "settings",
                    "menus",
                    "labels",
                }
                or key
                in {
                    "receipt_queue",
                    "manual_credit",
                    "settings",
                    "ton_admin",
                    "service_admin",
                }
            ):
                continue
            button = default.model_copy()
            # Older catalogs fill all 99 rows of a label column. Keep saved
            # coordinates and find another free cell for the new label only.
            if (button.group, button.row, button.position) in occupied:
                slots = (
                    ((r, c) for r in range(1, 100) for c in range(1, 9))
                    if button.group == "labels"
                    else ((r, button.position) for r in range(button.row + 1, 100))
                )
                for r, c in slots:
                    if (button.group, r, c) not in occupied:
                        button.row, button.position = r, c
                        break
                else:
                    raise ValueError("No free menu row")
            occupied.add((button.group, button.row, button.position))
            value[key] = button
        return value

    @field_validator("messages")
    @classmethod
    def extend_legacy_messages(cls, value: dict[str, Message]) -> dict[str, Message]:
        old = _message("فقط اگه پولی نفرستادی، درخواست رو لغو کن.")
        if value.get("pay_cancel") == old:
            value["pay_cancel"] = MESSAGES["pay_cancel"].model_copy()
        if value.get("fg_live_receipt") == _message("سفارش شما انجام شد"):
            value["fg_live_receipt"] = MESSAGES["fg_live_receipt"].model_copy()
        previous = {
            "welcome": "<b>سلام {first_name}، به فروشگاه {shop_name} خوش اومدی!</b> 👋\nیکی از گزینه‌های پایین رو انتخاب کن.",
            "sv_quantity_premium": "اشتراک {number} ماهه",
            "sv_paid": "پرداخت شما",
            "sv_after": "مانده بعد از پرداخت",
            "fn_title": "سفارش آزمایشی نیاز به بررسی داره",
            "fn_transfer": "پرداخت ثبت شده و منتظر تایید تحویلیم",
            "fn_unknown": "هنوز تحویل تایید نشده",
            "fn_delivered": "تحویل این سفارش تایید شده",
            "fn_reserved": "اعتبار کنار گذاشته شده",
            "fn_failed": "سفارش ناموفق بود و اعتبار آزاد شد",
            "fg_live_receipt": "✅ تحویل انجام شد",
            "fg_live_paid": "پرداخت به فرگمنت ثبت شده. هنوز تأیید تحویل نرسیده.",
            "fg_delivered": "بسته آزمایشی برای کانال خریداری شد. مدیر کانال باید قرعه‌کشی رو توی تلگرام شروع کنه.",
            "fg_guide": "زمان و شرایط قرعه‌کشی رو خود مدیر در تنظیمات کانال مشخص می‌کنه.",
            "ton_order_id": "شناسه سفارش",
            "ton_after": "مانده بعد از خرید",
            "ton_receipt": "✅ انتقال توی شبیه‌ساز انجام شد",
            "ton_copy_hint": "برای کپی، کافیه یک بار روی آدرس یا ممو بزنی.",
            "ton_pending": "⏳ منتظر تایید واریزیم",
            "ton_waiting": "هنوز دریافت نهایی تایید نشده. اگه واریز کردی، دوباره چیزی نفرست.",
            "ton_review": "🔎 داریم واریزت رو بررسی می‌کنیم",
            "ton_memo_warning": "فقط TON آزمایشی بفرست و شناسه پرداخت رو دقیقا توی قسمت Comment بذار. بدون این شناسه، کیف پولت خودکار شارژ نمی‌شه.",
        }
        for key, original in previous.items():
            if value.get(key) == _message(original):
                value[key] = MESSAGES[key].model_copy()
        for key, group in MESSAGE_GROUP.items():
            if (group != "main" or key in WELCOME_TEXT) and key not in value:
                value[key] = MESSAGES[key].model_copy()
        for key, message in value.items():
            validate_message(key, message)
        return value

    @model_validator(mode="after")
    def validate_catalog(self) -> Self:
        if (
            self.buttons.keys() != BUTTONS.keys()
            or self.messages.keys() != MESSAGES.keys()
        ):
            raise ValueError("Invalid action or message IDs")
        labels: set[str] = set()
        positions: set[tuple[str, int, int]] = set()
        for key, b in self.buttons.items():
            if key in CUSTOMER:
                if b.group not in {"main", "admin"}:
                    raise ValueError("Invalid menu")
            elif b.group != BUTTONS[key].group:
                raise ValueError("Protected group")
            if b.group in {"main", "management", "admin"}:
                current = {b.title, b.label}
                if labels & current:
                    raise ValueError("Duplicate menu label")
                labels.update(current)
            position = (b.group, b.row, b.position)
            if position in positions:
                raise ValueError("Duplicate position")
            positions.add(position)
        if not any(b.group == "main" and b.visible for b in self.buttons.values()):
            raise ValueError("The main menu cannot be empty")
        return self
