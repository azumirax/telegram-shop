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
_VARIABLE = re.compile(r"\{(first_name|shop_name)\}")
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

    def render(self, shop_name: str, first_name: str) -> Self:
        values = {"shop_name": shop_name, "first_name": first_name[:64]}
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
        "editor": [
            [("title", "عنوان", ""), ("color", "رنگ", ""), ("icon", "آیکون", "")],
            [("layout", "چینش", ""), ("group", "گروه منو", "")],
            [("hide", "پنهان کردن", ""), ("reset", "بازنشانی به پیش‌فرض", "")],
            [("preview", "پیش‌نمایش", "")],
        ],
    }
    return {
        key: Button(
            title=title,
            emoji=emoji,
            group=group,
            row=r,
            position=i,
            color="primary"
            if key in {"services", "appearance", "preview"}
            else "default",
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
    "services": _message(
        "فعلاً خدمتی برای سفارش نداریم. برای آشنایی با بخش‌های فروشگاه، راهنما رو ببین."
    ),
    "account": _message(
        "نمایش اطلاعات حساب و موجودی هنوز فعال نیست.\nبرای دیدن وضعیت هر بخش، روی دکمه‌اش بزن."
    ),
    "topup": _message(
        "در حال حاضر امکان افزایش موجودی وجود نداره و فروشگاه پرداختی نمی‌پذیره."
    ),
    "orders": _message(
        "وقتی خرید فعال بشه، فهرست سفارش‌ها و وضعیت هر کدوم رو اینجا می‌بینی.\nفعلاً امکان ثبت سفارش وجود نداره."
    ),
    "support": _message(
        "امکان ارسال درخواست پشتیبانی هنوز فعال نشده.\nبرای آشنایی با منوها، راهنما رو ببین."
    ),
    "invite": _message(
        "دعوت دوستان هنوز فعال نیست. وقتی فعال بشه، لینک دعوتت رو از همین‌جا می‌گیری."
    ),
    "guide": _message(
        "از «حساب کاربری» می‌تونی به افزایش موجودی و سفارش‌هات برسی.\nبرای رفتن به بخش دیگه از دکمه‌های پایین استفاده کن. با «بازگشت» هم به صفحهٔ قبل می‌رسی."
    ),
}


class Appearance(Model):
    buttons: dict[str, Button] = Field(
        default_factory=lambda: {k: b.model_copy() for k, b in BUTTONS.items()}
    )
    messages: dict[str, Message] = Field(
        default_factory=lambda: {k: m.model_copy() for k, m in MESSAGES.items()}
    )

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
