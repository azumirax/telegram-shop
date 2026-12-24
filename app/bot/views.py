"""Role-aware views. Only callbacks in the current view are accepted."""

from dataclasses import dataclass, field
from html import escape as esc
from typing import TYPE_CHECKING

from aiogram.types import InputRichBlockParagraph, InputRichBlockUnion

from app.access import Role
from app.appearance import (
    BUTTONS,
    CUSTOMER,
    KYC_MESSAGES,
    MESSAGE_LABELS,
    Appearance,
    Button,
    required_fields,
)
from app.bot.dialog import (
    COLORS,
    GROUPS,
    LINKS,
    Dialog,
    can_edit,
    can_open_web,
    group_keys,
    keyboard,
    rows,
    staff,
)

if TYPE_CHECKING:
    from app.shop import Snapshot


@dataclass(frozen=True, slots=True)
class Option:
    action: str
    title: str
    color: str = "default"
    custom: str = ""
    fallback: str = ""
    url: str = ""


@dataclass(slots=True)
class View:
    text: str
    keys: list[list[Option]] = field(default_factory=list)
    plain: str = ""
    blocks: list[InputRichBlockUnion] | None = None
    contact: bool = False
    hide_keyboard: bool = False

    def notice(self, hint: str) -> None:
        self.text = esc(hint) + "\n\n" + self.text
        if self.plain:
            self.plain = hint + "\n\n" + self.plain
        if self.blocks is not None:
            self.blocks.insert(0, InputRichBlockParagraph(text=hint))

    def accepts(self, action: str) -> bool:
        return any(
            item.action == action and not item.url for row in self.keys for item in row
        )


def choice(
    b: Button, action: str, *, show_hidden: bool = False, url: str = ""
) -> Option:
    suffix = " · پنهان" if show_hidden and not b.visible else ""
    return Option(
        action,
        (b.title if b.custom_emoji_id else b.label) + suffix,
        b.color,
        b.custom_emoji_id,
        b.label + suffix,
        url,
    )


def _controls(app: Appearance, *keys: str) -> list[Option]:
    selected = [k for k in keys if app.buttons[k].visible]
    return [
        choice(app.buttons[k], k)
        for k in sorted(selected, key=lambda k: app.buttons[k].position)
    ]


def _location(b: Button) -> str:
    state = "نمایان" if b.visible else "پنهان"
    return f"{GROUPS[b.group]} · {state}\nرنگ {COLORS[b.color]} · ردیف {b.row} · جایگاه {b.position}"


def _before_after(app: Appearance, draft: Appearance, d: Dialog) -> str:
    if d.is_message:
        old = app.messages[d.key].plain
        new = draft.messages[d.key].plain
    else:
        b, n = app.buttons[d.key], draft.buttons[d.key]
        old = f"{b.label}\n{_location(b)}"
        new = f"{n.label}\n{_location(n)}"
        if b.custom_emoji_id != n.custom_emoji_id:
            new += " · آیکون پرمیوم" if n.custom_emoji_id else " · آیکون معمولی"
    after = "پیش‌فرض" if d.reset else "جدید"
    return f"قبلی\n<blockquote>{esc(old)}</blockquote>\n{after}\n<blockquote>{esc(new)}</blockquote>"


def _layout(d: Dialog, app: Appearance) -> View:
    b = app.buttons[d.key]
    indexes = sorted({p.row for p in app.buttons.values() if p.group == b.group})
    slots = sum(p.group == b.group and p.row == b.row for p in app.buttons.values())
    choices = [
        Option(f"row:{n}", f"ردیف {n}" + (" ✓" if n == b.row else "")) for n in indexes
    ]
    lines = [choices[i : i + 3] for i in range(0, len(choices), 3)]
    if indexes[-1] < 99 and slots > 1:
        lines.append([Option(f"row:{indexes[-1] + 1}", "یک ردیف جداگانه")])
    if slots > 1:
        lines.append(
            [
                Option(
                    f"place:{n}",
                    (("سمت راست" if n == 1 else "سمت چپ") if slots == 2 else str(n))
                    + (" ✓" if n == b.position else ""),
                )
                for n in range(1, slots + 1)
            ]
        )
    lines.append([Option("place:" + str(b.position), "تأیید جایگاه", "primary")])
    return View(
        f"<b>چینش در {GROUPS[b.group]}</b>\nجای دکمه «{esc(b.title)}» رو انتخاب کن. ترتیب هر ردیف از راست به چپه.",
        lines,
    )


def _button_editor(d: Dialog, app: Appearance, draft: Appearance) -> View:
    b = draft.buttons[d.key]
    page = d.page
    label = esc(b.label)
    if page == "button":
        lines = []
        # The editor can always repair its own hidden controls.
        recovery = BUTTONS[d.key].group == "editor"
        for line in rows(app, group_keys(app, "editor", hidden=recovery)):
            line = [k for k in line if k != "group" or d.key in CUSTOMER]
            if line:
                lines.append(
                    [
                        Option(k, "نمایش دکمه")
                        if k == "hide" and not b.visible
                        else choice(app.buttons[k], k)
                        for k in line
                    ]
                )
        return View(f"<b>{label}</b>\n{_location(b)}", lines)
    if page == "title":
        return View(
            f"<b>ویرایش عنوان دکمه</b>\n<blockquote>{label}</blockquote>\nعنوان جدید رو بدون آیکون بفرست. حداکثر ۳۲ نویسه."
        )
    if page == "color":
        opts = [
            Option("paint:" + k, v + (" ✓" if b.color == k else ""), k)
            for k, v in COLORS.items()
        ]
        return View(
            f"<b>رنگ دکمه</b>\n<blockquote>{label}</blockquote>\nچه رنگی برای این دکمه می‌خوای؟",
            [opts[:2], opts[2:]],
        )
    if page == "group":
        return View(
            "<b>گروه منو</b>\nاگه دکمه رو به منوی مدیریت ببری، مشتری‌ها دیگه اون رو نمی‌بینن.",
            [
                [Option("switch:" + g, GROUPS[g] + (" ✓" if b.group == g else ""))]
                for g in ("main", "admin")
            ],
        )
    if page == "layout":
        return _layout(d, draft)
    if page == "icon":
        return View(
            f"<b>آیکون {esc(b.title)}</b>\nیک ایموجی معمولی یا پرمیوم بفرست. شناسه پرمیوم رو از پیامت می‌گیرم.",
            [[Option("clear_icon", "حذف آیکون")]],
        )
    if page == "fallback":
        return View("یک ایموجی معمولی برای جایگزین بفرست.")
    if page == "icon_preview":
        title = (
            "شناسه ایموجی پرمیوم رو از پیام گرفتم."
            if b.custom_emoji_id
            else "پیش‌نمایش آیکون معمولی"
        )
        return View(
            f"<b>{title}</b>\nجایگزین ساده · {label}",
            [
                [choice(b, "sample")],
                [Option("use_icon", "استفاده در پیش‌نویس", "primary")],
            ]
            + ([[Option("fallback", "تغییر جایگزین")]] if b.custom_emoji_id else []),
        )
    raise ValueError("Unknown button view")


def _preview(d: Dialog, app: Appearance, draft: Appearance, shop_name: str) -> View:
    if d.page == "confirm":
        text = _before_after(app, draft, d)
        save = Option(
            "save",
            "تأیید بازنشانی" if d.reset else "ذخیره تغییرات",
            "danger" if d.reset else "success",
        )
        return View(
            f"<b>تأیید تغییرات</b>\n{text}\nاین تغییر برای همه اعمال می‌شه.\n<b>دلیل</b> · {esc(d.reason)}",
            [
                [save],
                [Option("edit_again", "ویرایش پیش‌نویس"), Option("cancel", "انصراف")],
            ],
        )
    if d.is_message:
        message = draft.messages[d.key].render(shop_name, "سارا")
        title = "بازنشانی به پیش‌فرض" if d.reset else "پیش‌نمایش برای سارا"
        return View(
            f"<b>{title}</b>\n{message.html}\n\n<b>نسخه ساده</b>\n{esc(message.plain)}\nبرای ادامه، دلیل تغییر رو بفرست.",
            [[Option("reason", "ثبت دلیل و ادامه", "primary")]],
        )
    b = draft.buttons[d.key]
    explanation = "هر جا این دکمه نمایش داده می‌شه، این تغییر هم اعمال می‌شه."
    if d.key == "home":
        explanation = "عنوان دکمه در هر هفت بخش تغییر می‌کنه."
    title = "بازنشانی به پیش‌فرض" if d.reset else "پیش‌نمایش تغییرات"
    keys = (
        keyboard(draft, False)
        if b.group == "main"
        else rows(draft, group_keys(draft, b.group))
    )
    detail = (
        _before_after(app, draft, d)
        if d.reset or b.group != "main" or not b.visible
        else ""
    )
    return View(
        f"<b>{title}</b>\n{detail}\n{explanation}\nدلیل تغییر رو در یک پیام کوتاه بفرست.",
        [[choice(draft.buttons[k], "sample") for k in row] for row in keys],
    )


def _editor(d: Dialog, app: Appearance, shop_name: str) -> View:
    if d.page == "appearance":
        lines = [[Option("catalog:" + group, title)] for group, title in GROUPS.items()]
        return View(
            "<b>مدیریت ظاهر و منوها</b>\nبرای تغییر عنوان، رنگ یا چینش، اول گروه و بعد دکمه رو انتخاب کن. برای تغییر متن‌ها «پیام‌های ربات» رو بزن.",
            lines + [[Option("messages", "پیام‌های ربات")]],
        )
    if d.page == "catalog":
        lines = [
            [choice(app.buttons[k], "button:" + k, show_hidden=True) for k in line]
            for line in rows(app, group_keys(app, d.group, hidden=True))
        ]
        return View(
            f"<b>{GROUPS[d.group]}</b>\nروی دکمه‌ای که می‌خوای تغییر بدی بزن.", lines
        )
    if d.page == "messages":
        return View(
            "<b>پیام‌های ربات</b>\nمتنی رو که می‌خوای تغییر بدی انتخاب کن.",
            [
                [Option("message:" + k, v)]
                for k, v in MESSAGE_LABELS.items()
                if k not in KYC_MESSAGES
            ]
            + [[Option("kyc_messages", "متن‌های احراز کامل", "primary")]],
        )
    if d.page == "kyc_messages":
        return View(
            "<b>متن‌های احراز کامل</b>\nمتن رو انتخاب کن. ایموجی معمولی یا پرمیوم رو همراه پیام بفرست. هشدارهای امنیتی همیشه نمایش داده می‌شن.",
            [[Option("message:" + k, v)] for k, v in KYC_MESSAGES.items()],
        )
    draft = d.draft
    assert draft is not None
    if d.page == "message":
        needed = sorted(required_fields(d.key))
        detail = (
            "\nاین متغیرها رو نگه دار\n"
            + " ".join("<code>{" + k + "}</code>" for k in needed)
            if needed
            else ""
        )
        return View(
            f"<b>{MESSAGE_LABELS[d.key]}</b>\nمتن جدید رو با قالب‌بندی تلگرام بفرست. حداکثر ۷۵۰ نویسه.\n<code>{{first_name}}</code> نام مشتری\n<code>{{shop_name}}</code> نام فروشگاه\nنسخه ساده از همین متن ساخته می‌شه.{detail}",
            [
                [Option("current", "دیدن پیام فعلی")],
                [choice(app.buttons["reset"], "reset")],
            ],
        )
    if d.page == "current":
        return View(draft.messages[d.key].html)
    if d.page in {"preview", "confirm"}:
        return _preview(d, app, draft, shop_name)
    return _button_editor(d, app, draft)


def unavailable() -> View:
    return View(
        "<b>این بخش باز نشد</b>\nکمی بعد دوباره امتحان کن یا به منوی اصلی برگرد.",
        [
            [Option("retry", "تلاش دوباره", "primary")],
            [Option("home", "بازگشت به منوی اصلی")],
        ],
    )


def render(d: Dialog, shop: "Snapshot", actor: int, name: str, panel_url: str) -> View:
    app = shop.appearance
    page = d.page
    if page == "home":
        m = app.messages["welcome"].render(shop.shop_name, name)
        hint = ""
        if can_edit(shop, actor):
            shortcut = app.buttons["appearance"]
            path = f"«{shortcut.title}» یا " if shortcut.visible else ""
            hint = f"\n\nبرای تغییر عنوان، رنگ و چینش دکمه‌ها، {path}/appearance رو بزن."
        view = View(m.html + esc(hint), plain=m.plain + hint)
    elif page in CUSTOMER:
        b = app.buttons[page]
        msg = app.messages[page].render(shop.shop_name, name)
        title = b.label
        if page == "guide" and b == BUTTONS[page]:
            title = f"📖 راهنمای فروشگاه {shop.shop_name}"
        links = [
            choice(app.buttons[k], k)
            for k in LINKS.get(page, [])
            if app.buttons[k].visible and app.buttons[k].group == "main"
        ]
        view = View(
            f"<b>{esc(title)}</b>\n{msg.html}",
            [links] if links else [],
            f"{title}\n{msg.plain}",
        )
        if d.trail and d.trail[-1] != "home":
            prev = d.trail[-1]
            title = app.buttons[prev].title if prev in app.buttons else "صفحه قبل"
            back = app.buttons["back"]
            if back.visible:
                view.keys.append(
                    [
                        choice(
                            back.model_copy(
                                update={"title": back.title + " به " + title}
                            ),
                            "back",
                        )
                    ]
                )
        else:
            view.keys.append(_controls(app, "home"))
    elif page in {"manage", "denied"}:
        owner = shop.policy.role_for(actor) == Role.OWNER
        person = esc(shop.owner_name if owner else shop.manager_name)
        heading = f"<b>مدیریت فروشگاه {esc(shop.shop_name)}</b>"
        if page == "denied":
            heading = "<b>دسترسی به مدیریت</b>\nاین حساب اجازه ویرایش ظاهر رو نداره. اگر مالک هستی، با حساب تلگرامی که برای فروشگاه ثبت شده وارد شو."
        elif owner:
            heading += f"\n{person}، تو مالک فروشگاه هستی.\nدکمه‌ها و پیام‌ها رو همین‌جا ویرایش کن. تنظیمات و دسترسی‌ها توی پنل وب هستن."
        else:
            heading += f"\n{person}، بخش‌های در دسترس رو اینجا می‌بینی."
        view = View(heading)
        if staff(shop, actor):
            allowed = [
                k
                for k in group_keys(app, "admin")
                if (k != "appearance" or can_edit(shop, actor))
                and (k != "panel" or can_open_web(shop, actor))
            ]
            for line in rows(app, allowed):
                view.keys.append(
                    [
                        choice(
                            app.buttons[k],
                            k,
                            url=panel_url
                            if k == "panel" and panel_url.startswith("https://")
                            else "",
                        )
                        for k in line
                    ]
                )
        view.keys.append(_controls(app, "home"))
    elif page == "panel":
        view = View(
            "<b>پنل وب فروشگاه</b>\nپنل فقط از مسیر خصوصی فروشگاه در دسترسه. برای ورود از اتصال امنی که مالک در اختیارت گذاشته استفاده کن.",
            [_controls(app, "back")],
        )
    elif page == "unavailable":
        view = unavailable()
    elif page == "uncertain":
        view = View(
            "<b>نتیجه ذخیره هنوز مشخص نیست</b>\nدرخواست دوباره ارسال نمی‌شه. نتیجه همین تغییر رو بررسی کن.",
            [
                [Option("check", "بررسی نتیجه", "primary")],
                [Option("manage", "بازگشت به مدیریت")],
            ],
        )
    elif page == "saved":
        view = View(
            "<b>✅ تغییرات ذخیره شد</b>\nمنوی تازه رو پایین صفحه می‌بینی.",
            [
                [
                    Option(
                        d.target if d.is_message else "button:" + d.key,
                        "بازگشت به ویرایش",
                    )
                ],
                [Option("manage", "بازگشت به مدیریت")],
            ],
        )
    else:
        view = _editor(d, app, shop.shop_name)
        if page != "confirm":
            view.keys.append(
                _controls(app, "back", "cancel")
                if d.draft and page != "button"
                else _controls(app, "back")
            )
    if d.hint:
        view.notice(d.hint)
    view.keys = [line for line in view.keys if line]
    return view
