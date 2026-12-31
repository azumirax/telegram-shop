"""Role-aware views. Only callbacks in the current view are accepted."""

from dataclasses import dataclass, field
from html import escape as esc
from typing import TYPE_CHECKING

from aiogram.types import InputRichBlockUnion

from app.access import Permission
from app.appearance import (
    BACK_ACTIONS,
    BUTTONS,
    CONTROLS,
    CUSTOMER,
    MESSAGE_GROUP,
    Appearance,
    Button,
    Message,
    example,
    message_limit,
    optional_fields,
    required_fields,
    system,
)
from app.appearance_text import MESSAGE_GROUPS
from app.bot.dialog import (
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
from app.bot.formatting import plain_text, rich_blocks, rich_text
from app.shop import pledge_changed

__all__ = ["Option", "View", "choice", "render", "rich_text", "unavailable"]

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
    is_back: bool = False
    copy_value: str = field(default="", repr=False)


@dataclass(slots=True)
class View:
    text: str
    keys: list[list[Option]] = field(default_factory=list)
    plain: str = ""
    blocks: list[InputRichBlockUnion] | None = None
    contact: bool = False
    hide_keyboard: bool = False

    def __post_init__(self) -> None:
        if self.blocks is None:
            self.blocks = rich_blocks(self.text)

    def notice(
        self, hint: str, app: Appearance | None = None, fields: list[str] | None = None
    ) -> None:
        if app is not None and hint in app.messages:
            msg = app.messages[hint]
            html, simple = msg.html, msg.plain
        else:
            # Dialogs created before the catalog used a literal notice.
            html, simple = esc(hint), hint
        if fields:
            html += "\n" + _codes(fields)
            simple += "\n" + plain_text(_codes(fields))
        self.plain = simple + "\n\n" + (self.plain or plain_text(self.text))
        self.text = html + "\n\n" + self.text
        if self.blocks is not None:
            self.blocks[:0] = rich_blocks(html)

    def accepts(self, action: str) -> bool:
        return any(
            item.action == action and not item.url and not item.copy_value
            for row in self.keys
            for item in row
        )


def choice(
    b: Button,
    action: str,
    *,
    show_hidden: bool = False,
    url: str = "",
    origin: str = "",
    copy_value: str = "",
) -> Option:
    suffix = " ◌" if show_hidden and not b.visible else ""
    return Option(
        action,
        (b.title if b.custom_emoji_id else b.label) + suffix,
        b.color,
        b.custom_emoji_id,
        b.label + suffix,
        url,
        (origin or action) in BACK_ACTIONS,
        copy_value,
    )


def _key(app: Appearance, key: str, action: str = "", *, suffix: str = "") -> Option:
    b = app.buttons[key]
    if suffix:
        b = b.model_copy(update={"title": b.title + suffix})
    return choice(b, action or key, origin=key)


def _controls(app: Appearance, *keys: str) -> list[Option]:
    selected = [k for k in keys if app.buttons[k].visible]
    return [
        _key(app, k) for k in sorted(selected, key=lambda k: app.buttons[k].position)
    ]


def _codes(fields: list[str]) -> str:
    return " ".join("<code>{" + esc(k) + "}</code>" for k in fields)


def _page(m: Message, keys: list[list[Option]] | None = None) -> View:
    return View(m.html, keys or [], m.plain)


def _location(app: Appearance, b: Button) -> Message:
    return app.messages["edit_location"].render(
        "",
        "",
        field=app.buttons["buttons_" + b.group].title,
        status=system(app, "edit_visible" if b.visible else "edit_hidden"),
        title=app.buttons[b.color].title,
        number=str(b.row),
        page=str(b.position),
    )


def _description(app: Appearance, b: Button) -> str:
    kind = system(app, "edit_premium" if b.custom_emoji_id else "edit_normal")
    return f"{b.label}\n{_location(app, b).plain} · {kind}"


def _comparison(app: Appearance, draft: Appearance, d: Dialog) -> str:
    if d.is_message:
        old = app.messages[d.key]
        new = draft.messages[d.key]
        # A custom fallback can change independently from the formatted message.
        if old.html == new.html and old.plain != new.plain:
            before, after = esc(old.plain), esc(new.plain)
        else:
            before, after = old.html, new.html
    else:
        before = esc(_description(app, app.buttons[d.key]))
        after = esc(_description(app, draft.buttons[d.key]))
    previous = app.messages["edit_previous"].html
    label = app.messages["edit_default" if d.reset else "edit_new"].html
    return f"{previous}\n<blockquote>{before}</blockquote>\n{label}\n<blockquote>{after}</blockquote>"


def _layout(d: Dialog, app: Appearance, draft: Appearance) -> View:
    b = draft.buttons[d.key]
    indexes = sorted({p.row for p in draft.buttons.values() if p.group == b.group})
    slots = sum(p.group == b.group and p.row == b.row for p in draft.buttons.values())
    choices = [
        _key(app, "row", f"row:{n}", suffix=f" {n}" + (" ✓" if n == b.row else ""))
        for n in indexes
    ]
    lines = [choices[i : i + 3] for i in range(0, len(choices), 3)]
    if indexes[-1] < 99 and slots > 1:
        lines.append([_key(app, "new_row", f"row:{indexes[-1] + 1}")])
    if slots > 1:
        lines.append(
            [
                _key(
                    app,
                    ("right" if n == 1 else "left") if slots == 2 else "place",
                    f"place:{n}",
                    suffix=("" if slots == 2 else f" {n}")
                    + (" ✓" if n == b.position else ""),
                )
                for n in range(1, slots + 1)
            ]
        )
    lines.append([_key(app, "place", "place:" + str(b.position))])
    return _page(
        app.messages["edit_layout"].render(
            "", "", field=app.buttons["buttons_" + b.group].title, title=b.title
        ),
        lines,
    )


def _button_editor(d: Dialog, app: Appearance, draft: Appearance) -> View:
    b = draft.buttons[d.key]
    page = d.page
    if page == "button":
        lines = []
        # Structural controls stay reachable while repairing the editor itself.
        recovery = BUTTONS[d.key].group in {"editor", "editor_tools", "menus"}
        for line in rows(app, group_keys(app, "editor", hidden=recovery)):
            line = [k for k in line if k != "group" or d.key in CUSTOMER]
            if b.group in {"menus", "editor_tools"}:
                line = [k for k in line if k not in {"layout", "hide"}]
            if line:
                lines.append(
                    [
                        _key(app, "show" if k == "hide" and not b.visible else k, k)
                        for k in line
                    ]
                )
        loc = _location(app, b)
        return View(
            f"<b>{esc(b.label)}</b>\n{loc.html}", lines, b.label + "\n" + loc.plain
        )
    if page in {"title", "color"}:
        keys: list[list[Option]] = []
        if page == "color":
            keys = [
                [
                    _key(app, k, "paint:" + k, suffix=" ✓" if b.color == k else "")
                    for k in row
                ]
                for row in (("default", "primary"), ("success", "danger"))
            ]
        return _page(app.messages["edit_" + page].render("", "", title=b.label), keys)
    if page == "group":
        return _page(
            app.messages["edit_group"],
            [
                [
                    _key(
                        app,
                        "buttons_" + group,
                        "switch:" + group,
                        suffix=" ✓" if b.group == group else "",
                    )
                ]
                for group in ("main", "admin")
            ],
        )
    if page == "layout":
        return _layout(d, app, draft)
    if page == "icon":
        return _page(
            app.messages["edit_icon"].render("", "", title=b.title),
            [[_key(app, "clear_icon")]],
        )
    if page == "fallback":
        return _page(app.messages["edit_fallback"])
    if page == "icon_preview":
        label = "edit_custom_icon" if b.custom_emoji_id else "edit_plain_icon"
        return _page(
            app.messages[label].render("", "", title=b.label),
            [[choice(b, "sample")], [_key(app, "use_icon")]]
            + ([[_key(app, "fallback")]] if b.custom_emoji_id else []),
        )
    raise ValueError("Unknown button view")


def _preview(d: Dialog, app: Appearance, draft: Appearance, shop_name: str) -> View:
    if d.page == "confirm":
        message = app.messages["edit_confirm"].render("", "", reason=d.reason)
        comparison = _comparison(app, draft, d)
        return View(
            message.html + "\n" + comparison,
            [
                [_key(app, "save_reset" if d.reset else "save", "save")],
                [_key(app, "edit_again"), _key(app, "cancel")],
            ],
            message.plain + "\n" + plain_text(comparison),
        )
    submit = (
        _key(app, "reason")
        if pledge_changed(app, draft)
        else _key(app, "save_reset" if d.reset else "save", "save")
    )
    if d.is_message:
        message = draft.messages[d.key].sample(shop_name)
        title = app.messages["edit_reset" if d.reset else "edit_preview"]
        simple = app.messages["edit_simple"]
        return View(
            f"{title.html}\n{message.html}\n<blockquote expandable>{simple.html}\n{esc(message.plain)}</blockquote>",
            [[submit]],
            f"{title.plain}\n{message.source}\n\n{simple.plain}\n{message.plain}",
        )
    b = draft.buttons[d.key]
    title = app.messages["edit_reset" if d.reset else "edit_preview_button"]
    keys = keyboard(draft, False) if b.group == "main" else [[d.key]]
    return _page(
        title,
        [[choice(draft.buttons[k], "sample") for k in line] for line in keys]
        + [[submit]],
    )


_PAGE_SIZE = 12


def _catalog_page(d: Dialog, app: Appearance) -> View:
    buttons = d.page == "catalog"
    if buttons:
        keys = group_keys(app, d.group, hidden=True)
        lines = [
            [choice(app.buttons[k], "button:" + k, show_hidden=True) for k in line]
            for line in rows(app, keys)
        ]
    else:
        ids = [
            "label_" + key
            for key, group in MESSAGE_GROUP.items()
            if group == d.group and app.buttons["label_" + key].visible
        ]
        lines = [
            [_key(app, label, "message:" + label.removeprefix("label_"))]
            for row in rows(app, ids)
            for label in row
        ]
    label = app.buttons[("buttons_" if buttons else "messages_") + d.group]
    heading = app.messages["edit_pick_button" if buttons else "edit_pick_message"]
    start = (d.catalog_page - 1) * _PAGE_SIZE
    page = lines[start : start + _PAGE_SIZE]
    nav = []
    if start:
        nav.append(_key(app, "previous_page", f"catalog_page:{d.catalog_page - 1}"))
    if start + _PAGE_SIZE < len(lines):
        nav.append(_key(app, "next_page", f"catalog_page:{d.catalog_page + 1}"))
    if nav:
        page.append(nav)
    return _page(heading.render("", "", title=label.title), page)


def _edit_message(d: Dialog, app: Appearance, draft: Appearance) -> View:
    plain = d.page == "plain"
    label = app.buttons["label_" + d.key].title
    intro = app.messages["edit_plain" if plain else "edit_message"].render(
        "", "", title=label, maximum=str(message_limit(d.key))
    )
    html, simple = intro.html, intro.plain
    for key, fields in (
        ("edit_required", required_fields(d.key)),
        ("edit_optional", optional_fields(d.key)),
    ):
        if fields:
            codes = "\n".join(
                _codes([field]) + " · " + esc(example(field))
                for field in sorted(fields)
            )
            html += (
                "\n<blockquote expandable>"
                + app.messages[key].html
                + "\n"
                + codes
                + "</blockquote>"
            )
            simple += "\n" + system(app, key) + "\n" + plain_text(codes)
    keys = [[_key(app, "current")]]
    if not plain:
        keys.extend([[_key(app, "plain")], [_key(app, "reset")]])
        if draft.messages[d.key].custom_plain:
            html += "\n" + app.messages["edit_custom"].html
            simple += "\n" + system(app, "edit_custom")
    elif draft.messages[d.key].custom_plain:
        keys.append([_key(app, "auto_plain")])
    return View(html, keys, simple)


def _editor(d: Dialog, app: Appearance, shop_name: str) -> View:
    if d.page == "appearance":
        return _page(
            app.messages["edit_home"], [[_key(app, "messages")], [_key(app, "buttons")]]
        )
    if d.page in {"buttons", "messages", "simple_messages"}:
        buttons = d.page == "buttons"
        category = "buttons" if buttons else "messages"
        groups = GROUPS.keys() if buttons else MESSAGE_GROUPS.keys()
        actions = [
            _key(
                app,
                category + "_" + group,
                ("catalog:" if buttons else "texts:") + group,
            )
            for group in groups
            if (
                group_keys(app, group, hidden=True)
                if buttons
                else group in MESSAGE_GROUP.values()
            )
        ]
        lines = [actions[i : i + 2] for i in range(0, len(actions), 2)]
        if d.page == "messages":
            lines.append([_key(app, "simple_messages")])
        return _page(
            app.messages[
                "edit_simple" if d.page == "simple_messages" else "edit_" + category
            ],
            lines,
        )
    if d.page in {"catalog", "texts"}:
        return _catalog_page(d, app)
    draft = d.draft
    if draft is None:
        return _page(app.messages["edit_conflict"], [[_key(app, "appearance")]])
    if d.page in {"message", "plain"}:
        return _edit_message(d, app, draft)
    if d.page == "current":
        message = draft.messages[d.key]
        if d.trail[-1:] == ["plain"]:
            return View(esc(message.plain), plain=message.plain)
        return View(message.html, plain=message.source)
    if d.page in {"preview", "confirm"}:
        return _preview(d, app, draft, shop_name)
    return _button_editor(d, app, draft)


def unavailable(app: Appearance | None = None) -> View:
    app = app or Appearance()
    return _page(
        app.messages["load_error"], [[_key(app, "retry")], [_key(app, "home")]]
    )


def _management(shop: "Snapshot", actor: int, page: str, panel_url: str) -> View:
    app = shop.appearance
    editor = can_edit(shop, actor)
    web = can_open_web(shop, actor)
    key = {
        "denied": "menu_denied",
        "manage": "menu_management",
        "settings": "menu_settings",
    }[page]
    view = _page(app.messages[key].render(shop.shop_name, ""))
    if staff(shop, actor):
        if page == "settings":
            if editor and app.buttons["appearance"].visible:
                view.keys.append([_key(app, "appearance")])
            if web and app.buttons["web_settings"].visible:
                view.keys.append(
                    [
                        choice(
                            app.buttons["web_settings"],
                            "panel",
                            url=panel_url if panel_url.startswith("https://") else "",
                        )
                    ]
                )
        else:
            allowed = {
                "receipt_queue": shop.policy.allows(actor, Permission.REVIEW_RECEIPT),
                "manual_credit": shop.policy.allows(actor, Permission.MANUAL_CREDIT),
                "settings": editor or web,
                "ton_admin": actor == shop.policy.owner_id,
                "service_admin": actor == shop.policy.owner_id == shop.trial_owner_id,
                "panel": web,
            }
            ids = [k for k in group_keys(app, "admin") if allowed.get(k, k in CUSTOMER)]
            for row in rows(app, ids):
                view.keys.append(
                    [
                        choice(
                            app.buttons[k],
                            k,
                            url=panel_url
                            if k == "panel" and panel_url.startswith("https://")
                            else "",
                        )
                        for k in row
                    ]
                )
    view.keys.append(_controls(app, "back" if page == "settings" else "home"))
    return view


def greeting(shop: "Snapshot", actor: int, name: str) -> View:
    """Keyboard refreshes outside the customer flow must not invent account data."""
    app = shop.appearance
    clean = CONTROLS.sub("", name).translate(
        str.maketrans("", "", "\u061c\u200b\u200e\u200f\ufeff")
    )
    clean = " ".join(clean.split())[:64].strip(" ‌‍")
    first = clean or system(app, "welcome_guest")
    m = app.messages["welcome"].render(shop.shop_name, first)
    if can_edit(shop, actor) and not all(
        app.buttons[k].visible for k in ("manage", "settings", "appearance")
    ):
        hint = app.messages["menu_recovery"]
        return View(m.html + "\n\n" + hint.html, plain=m.plain + "\n\n" + hint.plain)
    return _page(m)


def render(d: Dialog, shop: "Snapshot", actor: int, name: str, panel_url: str) -> View:
    app = shop.appearance
    page = "denied" if d.editing and not can_edit(shop, actor) else d.page
    if page == "home":
        view = greeting(shop, actor, name)
    elif page in CUSTOMER:
        b = app.buttons[page]
        msg = app.messages[page].render(shop.shop_name, name)
        heading = esc(b.label)
        simple = b.label
        if page == "guide" and b == BUTTONS[page]:
            title = app.messages["menu_guide"].render(shop.shop_name, name)
            heading, simple = title.html, title.plain
        links = [
            _key(app, k)
            for k in LINKS.get(page, [])
            if app.buttons[k].visible and app.buttons[k].group == "main"
        ]
        view = View(
            f"<b>{heading}</b>\n{msg.html}",
            [links] if links else [],
            f"{simple}\n{msg.plain}",
        )
        if d.trail and d.trail[-1] != "home":
            prev = d.trail[-1]
            back = app.buttons["back"]
            if back.visible:
                if prev in app.buttons:
                    title = app.messages["acct_back"].render(
                        shop.shop_name,
                        name,
                        action=back.title,
                        title=app.buttons[prev].title,
                    )
                    back = back.model_copy(update={"title": title.plain})
                view.keys.append([choice(back, "back")])
        else:
            view.keys.append(_controls(app, "home"))
    elif page in {"manage", "settings", "denied"}:
        view = _management(shop, actor, page, panel_url)
    elif page == "panel":
        view = _page(app.messages["menu_panel"], [_controls(app, "back")])
    elif page == "unavailable":
        view = unavailable(app)
    elif page == "uncertain":
        view = _page(
            app.messages["save_unknown"],
            [[_key(app, "check")], [_key(app, "return_manage", "manage")]],
        )
    elif page == "saved":
        view = _page(
            app.messages["saved"],
            [
                [
                    _key(
                        app,
                        "return_edit",
                        d.target if d.is_message else "button:" + d.key,
                    )
                ],
                [_key(app, "appearance")],
                [_key(app, "return_manage", "manage")],
            ],
        )
    else:
        view = _editor(d, app, shop.shop_name)
        if page != "confirm":
            # Reset maps back to cancel. At the editor root both pop one page.
            controls = _controls(app, "back")
            if d.draft and page != "button":
                origin = "message" if d.is_message else "button"
                if origin not in d.trail:
                    controls = controls or _controls(app, "cancel")
                elif d.reset or (d.trail[-1] == origin and page != "preview"):
                    controls = _controls(app, "cancel") or controls
                else:
                    controls = _controls(app, "back", "cancel")
            view.keys.append(controls)
    if d.hint:
        if d.hint == "missing_fields" and d.extra_fields:
            view.notice("extra_fields", app, d.extra_fields)
        view.notice(
            d.hint,
            app,
            d.hint_fields if d.hint in {"missing_fields", "extra_fields"} else None,
        )
    view.keys = [line for line in view.keys if line]
    return view
