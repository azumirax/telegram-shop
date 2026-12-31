"""Per-chat ephemeral navigation. Only the shop service commits a draft."""

from collections.abc import Iterable
from itertools import groupby
from typing import TYPE_CHECKING
from uuid import UUID

from aiogram.types import Message as Incoming
from pydantic import BaseModel, Field

from app.access import Permission, Role
from app.appearance import (
    BACK_ACTIONS,
    BUTTONS,
    CUSTOMER,
    MESSAGES,
    Appearance,
    Button,
    Message,
    optional_fields,
    required_fields,
    validate_message,
    variables,
)
from app.appearance_text import BUTTON_GROUPS

if TYPE_CHECKING:
    from app.shop import Snapshot

GROUPS = BUTTON_GROUPS
LINKS = {
    "guide": ["account"],
    "orders": ["services"],
}


def staff(shop: "Snapshot", actor: int) -> bool:
    return shop.policy.role_for(actor) == Role.OWNER or (
        shop.policy.role_for(actor) == Role.MANAGER and bool(shop.policy.grants)
    )


def can_edit(shop: "Snapshot", actor: int) -> bool:
    return shop.policy.allows(actor, Permission.MANAGE_APPEARANCE)


def can_open_web(shop: "Snapshot", actor: int) -> bool:
    return any(
        shop.policy.allows(actor, grant)
        for grant in (
            Permission.VIEW_SETTINGS,
            Permission.REVIEW_IDENTITY,
            Permission.VIEW_HISTORY,
            Permission.REVIEW_RECEIPT,
            Permission.MANUAL_CREDIT,
            Permission.MANAGE_ACCESS,
        )
    )


def rows(app: Appearance, keys: Iterable[str]) -> list[list[str]]:
    def position(k: str) -> tuple[int, int]:
        b = app.buttons[k]
        return b.row, b.position

    return [
        list(group)
        for _, group in groupby(
            sorted(keys, key=position), key=lambda k: app.buttons[k].row
        )
    ]


def group_keys(app: Appearance, group: str, *, hidden: bool = False) -> list[str]:
    return [
        k for k, b in app.buttons.items() if b.group == group and (hidden or b.visible)
    ]


def keyboard(
    app: Appearance, manager: bool, *, editor: bool = False
) -> list[list[str]]:
    result = rows(app, group_keys(app, "main"))
    if manager and app.buttons["manage"].visible:
        result.append(["manage"])
    return result


def labels(app: Appearance, manager: bool, *, editor: bool = False) -> dict[str, str]:
    # Telegram omits icon_custom_emoji_id from a reply button's outgoing text.
    return {
        text: k
        for row in keyboard(app, manager, editor=editor)
        for k in row
        for text in (app.buttons[k].label, app.buttons[k].title)
    }


def icon_input(msg: Incoming) -> tuple[str, str]:
    text = msg.text or ""
    custom = [entity for entity in msg.entities or [] if entity.type == "custom_emoji"]
    if not custom:
        return text.strip(), ""
    entity = custom[0]
    if (
        len(custom) != 1
        or not entity.custom_emoji_id
        or entity.offset != 0
        or entity.length != len(text.encode("utf-16-le")) // 2
    ):
        raise ValueError("A single custom emoji is required")
    return text, entity.custom_emoji_id


def move(app: Appearance, key: str, group: str, row: int, position: int) -> None:
    # Only reindex the two affected rows. Keep the operation ID attached to its button.
    b = app.buttons[key]
    before = (b.group, b.row)
    after = (group, row)
    for location in {before, after}:
        peers = sorted(
            (
                k
                for k, p in app.buttons.items()
                if k != key and (p.group, p.row) == location
            ),
            key=lambda k: app.buttons[k].position,
        )
        if location == after:
            peers.insert(position - 1, key)
        if len(peers) > 8:
            raise ValueError("Row full")
        for index, item in enumerate(peers, 1):
            app.buttons[item].group, app.buttons[item].row = location
            app.buttons[item].position = index


CUSTOMER_PAGES = {
    *CUSTOMER,
    "home",
    "join",
    "kyc",
    "contact",
    "otp",
    "phone_error",
    "history",
    "amount",
    "quote",
    "payment",
    "unpaid",
    "ton",
    "services_trial",
}


class Dialog(BaseModel):
    revision: int = -1
    anchor: int = 0
    keyboard_shown: bool = False
    active: int = 0
    nonce: str = ""
    previous_labels: dict[str, str] = Field(default_factory=dict)
    page: str = "home"
    trail: list[str] = Field(default_factory=list)
    group: str = "main"
    target: str = ""
    draft: Appearance | None = None
    reason: str = ""
    reset: bool = False
    hint: str = ""
    hint_fields: list[str] = Field(default_factory=list)
    extra_fields: list[str] = Field(default_factory=list)
    catalog_page: int = 1
    previous_input: int = 0
    recovery: str = ""
    join_unavailable: bool = False
    issued: list[str] = Field(default_factory=list)
    policy_revision: int = -1
    sales_revision: int = -1
    resume_sale: UUID | None = None
    challenge: int = 0
    case_id: int = 0
    case_revision: int = -1
    case_step: str = ""
    case_return: str = ""
    case_editing: bool = False
    service_admin: str = ""
    service_admin_key: str = ""
    service_admin_id: UUID | None = None
    service_admin_revision: int = 0
    service_admin_reason: str = ""
    service_admin_page: int = 1
    service_step: str = ""
    service_key: str = ""
    service_id: UUID | None = None
    service_units: int = 0
    service_gift: int | None = None
    service_self: bool = False
    fragment: bool = False
    fragment_target: str = Field(default="", repr=False)
    winners: int = 0
    service_page: int = 1
    ton_admin: str = ""
    ton_admin_query: str = ""
    ton_admin_current: str = ""
    ton_admin_page: int = 1
    ton_admin_reason: str = ""
    ton_admin_revision: int = 0
    ton_expires: float = 0
    ton_refresh: float = 0
    ton_step: str = ""
    ton_mode: str = ""
    ton_page: int = 1
    ton_id: UUID | None = None
    ton_previous: UUID | None = None
    ton_value: int = 0
    ton_address: str = Field(default="", repr=False)
    finance_step: str = ""
    finance_id: UUID | None = None
    finance_page: int = 1
    finance_revision: int = 0
    finance_user: int = 0
    finance_amount: int = 0
    finance_bank: int = 0
    finance_data: str = ""
    history_page: int = 1
    deposit: UUID | None = None
    amount: int = 0
    gateway: bool = False
    live_checkout: bool = False
    undo: dict[str, Button] | None = None

    @property
    def editing(self) -> bool:
        return self.page not in (
            *CUSTOMER_PAGES,
            "manage",
            "settings",
            "finance",
            "ton_admin",
            "service_admin",
            "denied",
            "panel",
            "unavailable",
        )

    @property
    def is_message(self) -> bool:
        return self.target.startswith("message:")

    @property
    def key(self) -> str:
        return self.target.removeprefix("message:")

    def goto(self, page: str) -> None:
        if page != self.page:
            self.trail = (self.trail + [self.page])[-12:]
            self.page = page

    def start(self, page: str = "home") -> None:
        self.page = page
        self.service_admin = self.service_admin_key = self.service_admin_reason = ""
        self.service_admin_id = self.service_id = None
        self.service_admin_revision = self.service_units = 0
        self.service_admin_page = self.service_page = 1
        self.service_step = self.service_key = ""
        self.service_gift = None
        self.service_self = self.fragment = False
        self.fragment_target = ""
        self.winners = 0
        self.ton_admin = self.ton_admin_query = self.ton_admin_reason = ""
        self.ton_admin_current = ""
        self.ton_admin_revision = 0
        self.ton_admin_page = self.ton_page = 1
        self.ton_step = self.ton_mode = self.ton_address = ""
        self.ton_expires = self.ton_refresh = 0
        self.ton_id = self.ton_previous = None
        self.ton_value = 0
        self.finance_step = self.finance_data = ""
        self.finance_id = None
        self.finance_revision = self.finance_user = 0
        self.finance_amount = self.finance_bank = 0
        self.finance_page = self.history_page = self.catalog_page = 1
        self.hint_fields = []
        self.extra_fields = []
        self.deposit = None
        self.case_id = 0
        self.case_revision = -1
        self.case_step = self.case_return = ""
        self.case_editing = False
        self.amount = self.challenge = 0
        self.gateway = False
        self.live_checkout = False
        self.trail = [] if page == "home" else ["home"]
        self.draft = None
        self.undo = None
        self.target = self.reason = ""
        self.reset = False
        self.hint = ""
        self.join_unavailable = False

    def saved(self) -> None:
        self.page = "saved"
        self.draft = None
        self.trail = ["home", "manage", "settings", "appearance"]
        self.reason = self.hint = ""
        self.reset = False
        self.undo = None

    def back(self) -> None:
        if self.page in {"icon", "layout"} and self.draft and self.undo:
            self.draft.buttons = self.undo
            self.undo = None
        self.page = self.trail.pop() if self.trail else "home"
        if self.page in {
            "home",
            "manage",
            "settings",
            "appearance",
            "catalog",
            "messages",
            "simple_messages",
            "buttons",
            "texts",
        }:
            self.draft = None
            self.reason = self.target = ""
            self.reset = False

    def cancel(self, app: Appearance) -> None:
        origin = "message" if self.is_message else "button"
        if origin not in self.trail:
            self.back()
            return
        if self.page in {"preview", "confirm"} or self.reset:
            self.draft = app.model_copy(deep=True)
            self.hint = "edit_cancelled"
        else:
            self.hint = "input_cancelled"
        self.reason = ""
        self.reset = False
        while self.page != origin:
            self.back()

    def _change(self, **updates: object) -> None:
        assert self.draft is not None
        current = self.draft.buttons[self.key]
        self.draft.buttons[self.key] = Button.model_validate(
            {**current.model_dump(), **updates}
        )

    def _edit(self, command: str, value: str) -> None:
        app = self.draft
        assert app is not None
        if command == "reset":
            if self.is_message:
                app.messages[self.key] = MESSAGES[self.key].model_copy()
            else:
                default = BUTTONS[self.key]
                move(app, self.key, default.group, default.row, default.position)
                app.buttons[self.key] = default.model_copy()
            self.reset = True
            self.goto("preview")
            return
        b = app.buttons[self.key]
        if command == "paint":
            self._change(color=value, custom_color=self.key in BACK_ACTIONS)
        elif command == "clear_icon":
            self._change(emoji="", custom_emoji_id="")
        elif command == "hide":
            self._change(visible=not b.visible)
        elif command == "switch" and value != b.group:
            move(
                app,
                self.key,
                value,
                max(
                    (p.row for p in app.buttons.values() if p.group == value), default=0
                )
                + 1,
                1,
            )
        elif command == "row":
            move(app, self.key, b.group, int(value), b.position)
            return
        elif command == "place":
            move(app, self.key, b.group, b.row, int(value))
        elif command not in {"use_icon", "switch"}:
            raise ValueError("Unknown edit")
        self.undo = None
        while self.page != "button" and self.trail:
            self.back()
        self.hint = "draft_changed"

    def act(self, action: str, app: Appearance) -> None:
        """Called only with actions issued for the current page, actor and revision."""
        self.hint = ""
        self.hint_fields = []
        self.extra_fields = []
        command, _, value = action.partition(":")
        if command in {"home", "manage"}:
            self.start(command)
        elif command == "retry":
            b = app.buttons.get(self.recovery)
            self.start(
                self.recovery if b and b.group == "main" and b.visible else "home"
            )
        elif command == "back":
            if self.reset:
                self.cancel(app)
            else:
                self.back()
        elif command == "cancel":
            self.cancel(app)
        elif command in {"icon", "layout"}:
            assert self.draft is not None
            self.undo = {k: v.model_copy() for k, v in self.draft.buttons.items()}
            self.goto(command)
        elif command in {"catalog", "texts"}:
            self.group = value
            self.catalog_page = 1
            self.goto(command)
        elif command == "catalog_page":
            self.catalog_page = int(value)
        elif command == "auto_plain":
            assert self.draft is not None
            m = self.draft.messages[self.key]
            self.draft.messages[self.key] = Message(html=m.html, plain=m.source)
            self.goto("preview")
        elif command in {"button", "message"}:
            self.target = action if command == "message" else value
            self.draft = app.model_copy(deep=True)
            self.reset = False
            self.reason = ""
            self.goto(command)
            if command == "message" and "simple_messages" in self.trail:
                self.goto("plain")
        elif command in {
            "reset",
            "paint",
            "clear_icon",
            "hide",
            "switch",
            "row",
            "place",
            "use_icon",
        }:
            self._edit(command, value)
        elif command == "reason":
            self.hint = "edit_reason"
        elif command == "edit_again":
            while self.page not in {"button", "message", "plain"} and self.trail:
                self.back()
            self.reason = ""
            self.reset = False
        else:
            self.goto(command)

    def input(self, msg: Incoming) -> None:
        text = (msg.text or "").strip()
        self.hint = ""
        self.hint_fields = []
        self.extra_fields = []
        if not text or self.draft is None:
            self.hint = "choose_menu"
            return
        if self.page == "title":
            self._change(title=text)
            self.back()
            self.goto("color")
        elif self.page in {"icon", "icon_preview", "fallback"}:
            emoji, custom = icon_input(msg)
            if self.page == "fallback":
                if custom:
                    raise ValueError("Send plain emoji")
                self._change(emoji=emoji)
                self.back()
            else:
                self._change(emoji=emoji, custom_emoji_id=custom)
                self.goto("icon_preview")
        elif self.page in {"message", "plain"}:
            provided = variables(text)
            required = required_fields(self.key)
            extra = provided - required - optional_fields(self.key)
            if missing := required - provided:
                self.hint = "missing_fields"
                self.hint_fields = sorted(missing)
                self.extra_fields = sorted(extra)
                return
            if extra:
                self.hint = "extra_fields"
                self.hint_fields = sorted(extra)
                return
            old = self.draft.messages[self.key]
            if self.page == "plain":
                proposal = Message(html=old.html, plain=text, custom_plain=True)
            else:
                proposal = Message(
                    html=msg.html_text,
                    plain=old.plain if old.custom_plain else (msg.text or ""),
                    custom_plain=old.custom_plain,
                )
            validate_message(self.key, proposal)
            self.draft.messages[self.key] = proposal
            self.goto("preview")
        elif self.page == "preview":
            if len(text) > 160:
                raise ValueError("Invalid reason")
            self.reason = text
            self.goto("confirm")
        else:
            self.hint = "choose_menu"
