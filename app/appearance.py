"""Persistent Telegram appearance. Operational IDs and privileges are never user input."""

import html
import re
from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

Color = Literal["default", "primary", "success", "danger"]
CONTROLS = re.compile(r"[\x00-\x09\x0b-\x1f\x7f\u202a-\u202e\u2066-\u2069]")
# Single emoji incl. flags, skin tones, ZWJ sequences and keycaps. Not several icons.
_BASE = r"[\U0001f000-\U0001faff\u2300-\u23ff\u2600-\u27ff\u2b00-\u2bff©®™↔-↙↩↪‼⁉ℹ〰〽㊗㊙]️?[🏻-🏿]?"
EMOJI = re.compile(rf"(?:{_BASE})(?:\u200d{_BASE})*|[🇦-🇿]{{2}}|[0-9#*]️?\u20e3")
_EXAMPLE = {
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
    "reason": "امضا در عکس پیدا نیست.",
}
_VARIABLE = re.compile(r"\{(first_name|shop_name|" + "|".join(_EXAMPLE) + r")\}")
_TAG = re.compile(
    r"</?(?:b|strong|i|em|u|s|code|pre|tg-spoiler|blockquote)>|<blockquote expandable>"
    r'|<tg-emoji emoji-id="[1-9][0-9]{0,19}">|</tg-emoji>'
    r'|<a href="https://[a-zA-Z0-9.-]+(?:/[^"<>\s{}]*)?">|</a>'
)


class Model(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)


class Button(Model):
    title: str = Field(min_length=1, max_length=32)
    emoji: str = Field(default="", max_length=24)
    custom_emoji_id: str = Field(default="", pattern=r"^([1-9][0-9]{0,19})?$")
    color: Color = "default"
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


class Message(Model):
    html: str = Field(min_length=1, max_length=3000)
    plain: str = Field(min_length=1, max_length=750)

    @model_validator(mode="after")
    def check_template(self) -> Self:
        if (
            not self.plain.strip()
            or CONTROLS.search(self.plain)
            or _plain(self.html) != self.plain
        ):
            raise ValueError("Invalid rich text or fallback")
        for text in (self.html, self.plain):
            rest = _VARIABLE.sub("", text)
            if "{" in rest or "}" in rest or len(_VARIABLE.findall(text)) > 6:
                raise ValueError("Invalid template variable")
        return self

    def render(self, shop_name: str, first_name: str, **fields: str) -> Self:
        values = {
            **_EXAMPLE,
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
            [("panel", "پنل وب فروشگاه", "")],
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
            [("history", "گردش کیف پول", "🧾")],
            [("upgrade", "ارتقای سطح", "⬆️")],
            [("contact_support", "ارتباط با پشتیبانی", "🎧")],
        ],
        "payments": [
            [("card", "کارت به کارت", "💳")],
            [("gateway", "بزن به کارت", "🏦")],
            [("get_card", "دریافت شماره کارت", "")],
            [("edit_amount", "ویرایش مبلغ", "")],
            [("unpaid", "هنوز پرداخت نکردم", "")],
            [("cancel_invoice", "لغو فاکتور", "")],
            [("pay_gateway", "پرداخت در درگاه", "")],
            [("track", "پیگیری پرداخت", "")],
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
        "kyc_submit": "success",
        "kyc_discard": "danger",
        "cancel_invoice": "danger",
    }
    for key in (
        "services",
        "account",
        "topup",
        "appearance",
        "preview",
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
    ):
        colors[key] = "primary"
    return {
        key: Button(
            title=title,
            emoji=emoji,
            group=group,
            row=r,
            position=i,
            color=colors.get(key, "default"),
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
        "<b>سلام {first_name}، به فروشگاه {shop_name} خوش اومدی!</b> 👋\nیکی از گزینه‌های پایین رو انتخاب کن."
    ),
    "services": _message("هنوز خدمتی برای سفارش در دسترس نیست."),
    "account": _message("👤 حساب کاربری"),
    "topup": _message(
        "در حال حاضر امکان افزایش موجودی وجود نداره و فروشگاه پرداختی نمی‌پذیره."
    ),
    "orders": _message(
        "هنوز امکان ثبت سفارش وجود نداره. وقتی خرید فعال بشه، سفارش‌ها و وضعیت هر کدوم رو اینجا می‌بینی."
    ),
    "support": _message("برای پیگیری پرداخت یا تغییر شماره با پشتیبانی در تماس باش."),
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
}
KYC_MESSAGES = {"kyc_" + key: name for key, (name, _) in _KYC.items()}
MESSAGES.update({"kyc_" + key: _message(text) for key, (_, text) in _KYC.items()})
MESSAGE_LABELS.update(KYC_MESSAGES)


def required_fields(key: str) -> set[str]:
    return set(_VARIABLE.findall(MESSAGES[key].plain)) - {"shop_name", "first_name"}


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
        for key, default in BUTTONS.items():
            if default.group in {"identity", "payments", "kyc"} and key not in value:
                value[key] = default.model_copy()
        return value

    @field_validator("messages")
    @classmethod
    def extend_legacy_messages(cls, value: dict[str, Message]) -> dict[str, Message]:
        for key in KYC_MESSAGES:
            if key not in value:
                value[key] = MESSAGES[key].model_copy()
        for key, message in value.items():
            fields = set(_VARIABLE.findall(message.plain)) - {"first_name", "shop_name"}
            if key not in MESSAGES or fields != required_fields(key):
                raise ValueError("Invalid message variables")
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
