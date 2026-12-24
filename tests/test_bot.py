"""Exercise the real aiogram dispatcher without a network, database or credentials."""

import asyncio
from dataclasses import replace
from datetime import UTC, datetime
from typing import cast

import pytest
from aiogram import Bot, Dispatcher
from aiogram.exceptions import TelegramBadRequest, TelegramNetworkError
from aiogram.methods import (
    AnswerCallbackQuery,
    DeleteMessage,
    EditMessageReplyMarkup,
    EditMessageText,
    SendMessage,
    TelegramMethod,
)
from aiogram.types import (
    CallbackQuery,
    Chat,
    InlineKeyboardMarkup,
    Message,
    MessageEntity,
    ReplyKeyboardMarkup,
    Update,
    User,
)
from redis.asyncio import Redis

from app.access import AccessPolicy, Permission
from app.appearance import BUTTONS, CUSTOMER, Appearance
from app.bot import Worker
from app.bot.dialog import Dialog
from app.shop import ConflictError, Shop, Snapshot

OWNER, MANAGER, CUSTOMER_ID = 101, 102, 103


class Memory:
    def __init__(self) -> None:
        self.data: dict[str, str] = {}

    async def get(self, key: str) -> str | None:
        return self.data.get(key)

    async def set(self, key: str, value: str, *, nx: bool = False, ex: int) -> bool:
        assert ex > 0
        if nx and key in self.data:
            return False
        self.data[key] = value
        return True


class Store:
    def __init__(self) -> None:
        self.snap = Snapshot(
            1,
            AccessPolicy(
                OWNER,
                MANAGER,
                frozenset({Permission.MANAGE_APPEARANCE, Permission.VIEW_SETTINGS}),
            ),
            "هما",
            Appearance(),
            "نیما",
            "مینا",
        )
        self.calls = 0
        self.unknown = False
        self.offline = False

    async def snapshot(self) -> Snapshot:
        if self.offline:
            raise TimeoutError
        return self.snap

    async def change_appearance(
        self, actor_id: int, revision: int, appearance: Appearance, reason: str
    ) -> Snapshot:
        self.calls += 1
        self.snap.policy.require(actor_id, Permission.MANAGE_APPEARANCE)
        if revision != self.snap.revision:
            raise ConflictError
        assert reason.strip()
        assert appearance != self.snap.appearance
        self.snap = replace(self.snap, appearance=appearance, revision=revision + 1)
        if self.unknown:
            raise TimeoutError
        return self.snap


class FakeBot(Bot):
    def __init__(self) -> None:
        super().__init__("999:dummy")
        self.sent: list[SendMessage] = []
        self.edits: list[EditMessageText] = []
        self.deleted: list[int] = []
        self.answered: list[AnswerCallbackQuery] = []
        self.fail = ""
        self.fail_delete = False
        self.disabled: list[int] = []
        self.msg_id = 500
        self.inline: InlineKeyboardMarkup | None = None

    async def __call__[T](
        self, method: TelegramMethod[T], request_timeout: int | None = None
    ) -> T:
        if isinstance(method, AnswerCallbackQuery):
            self.answered.append(method)
        elif isinstance(method, EditMessageReplyMarkup):
            assert method.message_id and method.reply_markup is None
            self.disabled.append(method.message_id)
        elif isinstance(method, DeleteMessage):
            self.deleted.append(method.message_id)
            if self.fail_delete:
                raise TelegramBadRequest(method=method, message="cannot delete")
        elif isinstance(method, (SendMessage, EditMessageText)):
            if isinstance(method, SendMessage):
                self.sent.append(method)
            else:
                self.edits.append(method)
            if self.fail:
                reason, self.fail = self.fail, ""
                if reason == "network":
                    raise TelegramNetworkError(
                        method=cast(TelegramMethod[object], method), message=reason
                    )
                raise TelegramBadRequest(
                    method=cast(TelegramMethod[object], method), message=reason
                )
            if isinstance(method.reply_markup, InlineKeyboardMarkup):
                self.inline = method.reply_markup
            if isinstance(method, SendMessage):
                assert method.chat_id is not None
                self.msg_id += 1
                return cast(
                    T,
                    Message(
                        message_id=self.msg_id,
                        chat=Chat(id=int(method.chat_id), type="private"),
                        date=datetime.now(UTC),
                        text=method.text,
                    ),
                )
        else:
            raise TypeError(type(method))
        return cast(T, True)


class ChatApp:
    def __init__(self, actor: int = OWNER) -> None:
        self.store = Store()
        self.cache = Memory()
        self.bot = FakeBot()
        self.user = User(id=actor, is_bot=False, first_name="سارا")
        self.chat = Chat(id=actor, type="private")
        self.index = 0
        self.restart()

    def restart(self) -> None:
        worker = Worker(cast(Shop, self.store), cast(Redis, self.cache), "")
        self.dp = Dispatcher(disable_fsm=True)
        self.dp.message.register(worker.handle)
        self.dp.callback_query.register(worker.handle)

    @property
    def dialog(self) -> Dialog:
        return Dialog.model_validate_json(
            self.cache.data[f"tg:999:chat:{self.user.id}"]
        )

    def update(self, text: str, entities: list[MessageEntity] | None = None) -> Update:
        self.index += 1
        msg = Message(
            message_id=self.index,
            chat=self.chat,
            date=datetime.now(UTC),
            from_user=self.user,
            text=text,
            entities=entities,
        )
        return Update(update_id=self.index, message=msg)

    async def feed(self, u: Update) -> None:
        await self.dp.feed_update(self.bot, u)

    async def say(self, text: str, entities: list[MessageEntity] | None = None) -> None:
        await self.feed(self.update(text, entities))

    def actions(self) -> dict[str, str]:
        markup = self.bot.inline
        assert markup
        return {
            b.callback_data.partition(":")[2]: b.callback_data
            for row in markup.inline_keyboard
            for b in row
            if b.callback_data
        }

    def tap(self, action: str) -> Update:
        self.index += 1
        query = CallbackQuery(
            id=str(self.index),
            chat_instance="chat",
            from_user=self.user,
            message=Message(
                message_id=self.dialog.active, chat=self.chat, date=datetime.now(UTC)
            ),
            data=self.actions()[action],
        )
        return Update(update_id=self.index, callback_query=query)

    async def clicks(self, *actions: str) -> None:
        for action in actions:
            await self.feed(self.tap(action))

    async def edit(self, key: str = "guide") -> None:
        await self.say("/start appearance")
        await self.clicks("catalog:main", "button:" + key)


@pytest.mark.parametrize("key", CUSTOMER)
def test_menu_and_rapid_double_tap(key: str) -> None:
    async def scenario() -> None:
        c = ChatApp(CUSTOMER_ID)
        await c.say("/start")
        reply = c.bot.sent[-1].reply_markup
        assert isinstance(reply, ReplyKeyboardMarkup)
        assert [len(r) for r in reply.keyboard] == [1, 2, 2, 2]
        assert "سارا" in c.bot.sent[-1].text
        text = BUTTONS[key].label
        await asyncio.gather(c.say(text), c.say(text))
        assert c.dialog.page == key
        assert c.dialog.active
        assert len(c.bot.sent) == 3
        assert c.bot.deleted == [c.dialog.active - 1]
        await asyncio.gather(c.feed(c.tap("home")), c.feed(c.tap("home")))
        assert c.dialog.page == "home"
        assert c.dialog.active == 0
        assert c.store.calls == 0

    asyncio.run(scenario())


def test_real_back_deleted_message_and_restart() -> None:
    async def scenario() -> None:
        c = ChatApp(CUSTOMER_ID)
        await c.say(BUTTONS["account"].label)
        original = c.dialog.active
        await c.clicks("topup")
        assert c.dialog.active == original
        c.restart()
        c.bot.fail = "message to edit not found"
        await c.clicks("back")
        assert c.dialog.active != original and c.dialog.page == "account"
        await c.clicks("orders", "services", "back")
        assert c.dialog.page == "orders"

    asyncio.run(scenario())


def test_role_and_private_chats_only() -> None:
    async def scenario() -> None:
        c = ChatApp(CUSTOMER_ID)
        u = c.update("/start")
        assert u.message
        u = u.model_copy(
            update={
                "message": u.message.model_copy(
                    update={"chat": Chat(id=-1, type="group")}
                )
            }
        )
        await c.feed(u)
        assert not c.bot.sent
        await c.say("/start appearance")
        assert c.dialog.page == "denied"
        assert "appearance" not in c.actions()
        forged = c.tap("home")
        assert forged.callback_query
        forged = forged.model_copy(
            update={
                "callback_query": forged.callback_query.model_copy(
                    update={"data": c.dialog.nonce + ":save"}
                )
            }
        )
        await c.feed(forged)
        assert c.store.calls == 0
        await c.say(BUTTONS["manage"].label)
        assert c.dialog.page == "home"

    asyncio.run(scenario())


def test_full_owner_edit_and_duplicate_save() -> None:
    async def scenario() -> None:
        c = ChatApp()
        await c.say(BUTTONS["manage"].label)
        await c.clicks("panel")
        assert "خصوصی" in (c.bot.edits[-1].text or "")
        await c.clicks("back", "appearance", "catalog:main", "button:guide", "title")
        await c.say("راهنمای فروشگاه")
        await c.clicks("paint:primary", "icon")
        await c.say("🧭")
        await c.clicks("use_icon", "preview")
        await c.say("پیدا کردن راهنما راحت‌تر شود")
        save = c.tap("save")
        other = c.tap("save")
        await asyncio.gather(c.feed(save), c.feed(other), c.feed(save))
        assert c.dialog.page == "saved"
        assert c.store.calls == 1
        b = c.store.snap.appearance.buttons["guide"]
        assert b.title == "راهنمای فروشگاه" and b.emoji == "🧭" and b.color == "primary"
        kb = c.bot.sent[-2].reply_markup
        assert isinstance(kb, ReplyKeyboardMarkup)
        assert kb.keyboard[3][0].text == b.label
        assert len(kb.keyboard) == 5
        await c.clicks("button:guide", "reset")
        await c.say("بازگشت به حالت اولیه")
        await c.clicks("save")
        assert c.store.snap.appearance.buttons["guide"] == BUTTONS["guide"]

    asyncio.run(scenario())


def test_revoked_manager_loses_draft_and_retains_web_only() -> None:
    async def scenario() -> None:
        c = ChatApp(MANAGER)
        await c.edit()
        await c.clicks("hide", "preview")
        await c.say("دلیل نمونه")
        stale = c.tap("save")
        snap = c.store.snap
        c.store.snap = replace(
            snap,
            revision=2,
            policy=replace(snap.policy, grants=frozenset({Permission.VIEW_SETTINGS})),
        )
        await c.feed(stale)
        assert c.dialog.page == "denied" and not c.dialog.draft
        assert "appearance" not in c.actions() and "panel" in c.actions()
        await c.clicks("panel", "back")
        assert "appearance" not in c.actions() and c.store.calls == 0

    asyncio.run(scenario())


def test_emoji_fallback_layout_and_cancel() -> None:
    async def scenario() -> None:
        c = ChatApp()
        await c.edit()
        await c.clicks("icon")
        await c.say("🧭🌟")
        assert c.dialog.hint and c.dialog.page == "icon"
        await c.say(
            "🧭",
            [
                MessageEntity(
                    type="custom_emoji", offset=0, length=2, custom_emoji_id="1234"
                )
            ],
        )
        await c.clicks("fallback")
        await c.say("⭐")
        await c.clicks("use_icon", "layout", "place:1", "preview")
        draft = c.dialog.draft
        assert draft
        b = draft.buttons["guide"]
        assert (b.custom_emoji_id, b.emoji, b.position) == ("1234", "⭐", 1)
        await c.clicks("cancel")
        assert c.dialog.page == "button" and c.dialog.draft == c.store.snap.appearance

    asyncio.run(scenario())


def test_message_template_and_invalid_variable() -> None:
    async def scenario() -> None:
        c = ChatApp()
        await c.say("/start appearance")
        await c.clicks("messages", "message:welcome")
        await c.say("سلام {name}")
        assert c.dialog.page == "message" and "{first_name}" in c.dialog.hint
        await c.say(
            "سلام {first_name} به {shop_name}",
            [MessageEntity(type="bold", offset=0, length=4)],
        )
        assert "<b>سلام</b> سارا" in (c.bot.edits[-1].text or "")
        await c.say("تغییر پیام")
        await c.clicks("save")
        assert c.store.snap.appearance.messages["welcome"].html.startswith("<b>سلام")

    asyncio.run(scenario())


def test_known_failure_fallback_unknown_no_repeat() -> None:
    async def scenario() -> None:
        c = ChatApp()
        c.bot.fail = "can't parse entities"
        await c.say("/start")
        assert len(c.bot.sent) == 2
        assert c.bot.sent[1].parse_mode is None and "<b>" not in c.bot.sent[1].text
        c.bot.fail = "network"
        await c.say(BUTTONS["guide"].label)
        assert len(c.bot.sent) == 3

    asyncio.run(scenario())


def test_uncertain_commit_checked_without_second_write() -> None:
    async def scenario() -> None:
        c = ChatApp()
        c.store.unknown = True
        await c.edit()
        await c.clicks("hide", "preview")
        await c.say("موقت")
        await c.clicks("save")
        assert c.dialog.page == "uncertain"
        await c.clicks("check")
        assert c.dialog.page == "saved" and c.store.calls == 1

    asyncio.run(scenario())


def test_wire_order_rtl_and_protected_recovery() -> None:
    async def scenario() -> None:
        c = ChatApp()
        for key in ("appearance", "manage", "hide", "preview", "reset"):
            c.store.snap.appearance.buttons[key].visible = False
        await c.say("/start")
        kb = c.bot.sent[-1].reply_markup
        assert isinstance(kb, ReplyKeyboardMarkup)
        assert len(kb.keyboard) == 4
        assert "/appearance" in c.bot.sent[-1].text
        assert [b.text for b in kb.keyboard[1]] == [
            BUTTONS["topup"].label,
            BUTTONS["account"].label,
        ]
        await c.say("/start appearance")
        await c.clicks("catalog:editor", "button:preview", "hide", "preview")
        await c.say("نمایش دوباره")
        await c.clicks("save")
        assert c.store.snap.appearance.buttons["preview"].visible
        await c.say(BUTTONS["account"].label)
        assert c.bot.inline
        assert [b.text for b in c.bot.inline.inline_keyboard[0]] == [
            BUTTONS["orders"].label,
            BUTTONS["topup"].label,
        ]

    asyncio.run(scenario())


def test_switch_group_cancel_preview_and_pending_input() -> None:
    async def scenario() -> None:
        c = ChatApp()
        await c.edit()
        await c.clicks("layout", "row:1", "cancel")
        assert c.dialog.draft == c.store.snap.appearance
        await c.clicks("icon")
        await c.say("🦋")
        await c.clicks("cancel")
        assert c.dialog.draft == c.store.snap.appearance
        await c.clicks("group", "switch:admin", "preview")
        await c.say("تغییر گروه")
        await c.clicks("save")
        assert c.store.snap.appearance.buttons["guide"].group == "admin"
        await c.say(BUTTONS["manage"].label)
        assert "guide" in c.actions()
        await c.clicks("appearance", "catalog:shared", "button:home", "title")
        await c.say("برگشت به خانه")
        await c.clicks("paint:default", "preview")
        assert "هفت بخش" in (c.bot.edits[-1].text or "")
        await c.clicks("cancel")
        assert c.dialog.page == "button" and c.dialog.draft == c.store.snap.appearance
        await c.clicks("title")
        await c.say(BUTTONS["services"].label)
        assert c.dialog.page == "services" and c.dialog.draft is None

    asyncio.run(scenario())


def test_old_label_and_stale_revision_do_not_replay() -> None:
    async def scenario() -> None:
        c = ChatApp()
        await c.say("/start")
        app = Appearance()
        app.buttons["guide"].title = "راهنمای جدید"
        c.store.snap = replace(c.store.snap, appearance=app, revision=2)
        await c.say(BUTTONS["guide"].label)
        assert c.dialog.page == "home" and c.dialog.hint
        await c.edit()
        await c.clicks("hide", "preview")
        await c.say("علت")
        c.store.snap = replace(c.store.snap, revision=3)
        await c.clicks("save")
        assert c.store.calls == 0 and c.dialog.page == "appearance"

    asyncio.run(scenario())


def test_read_outage_only_retries_public_page() -> None:
    async def scenario() -> None:
        c = ChatApp(CUSTOMER_ID)
        await c.say("/start")
        c.store.offline = True
        await c.say(BUTTONS["services"].label)
        assert c.dialog.page == "unavailable"
        c.store.offline = False
        await c.clicks("retry")
        assert c.dialog.page == "services" and c.store.calls == 0

    asyncio.run(scenario())


def test_premium_button_explicit_rejection_uses_unicode() -> None:
    async def scenario() -> None:
        c = ChatApp(CUSTOMER_ID)
        b = c.store.snap.appearance.buttons["guide"]
        b.custom_emoji_id = "123"
        c.bot.fail = "CUSTOM_EMOJI_ID_INVALID"
        await c.say("/start")
        rich, plain = [m.reply_markup for m in c.bot.sent]
        assert isinstance(rich, ReplyKeyboardMarkup) and isinstance(
            plain, ReplyKeyboardMarkup
        )
        assert rich.keyboard[3][0].icon_custom_emoji_id == "123"
        assert plain.keyboard[3][0].text == b.label
        assert plain.keyboard[3][0].icon_custom_emoji_id is None
        await c.say(b.title)
        assert c.dialog.page == "guide"

    asyncio.run(scenario())


@pytest.mark.parametrize("actor", [OWNER, MANAGER])
def test_editor_shortcut_respects_live_access_and_saves_custom_layout(
    actor: int,
) -> None:
    async def scenario() -> None:
        c = ChatApp(actor)
        await c.say("/start")
        home = c.bot.sent[-1]
        assert "/appearance" in home.text
        assert isinstance(home.reply_markup, ReplyKeyboardMarkup)
        shortcut = BUTTONS["appearance"].label
        assert shortcut in [b.text for b in home.reply_markup.keyboard[-1]]
        await c.say(shortcut)
        assert c.dialog.page == "appearance"
        await c.clicks("catalog:main", "button:account")
        assert {"title", "color", "layout"} <= c.actions().keys()
        await c.clicks("title")
        await c.say("حساب من")
        await c.clicks("paint:success", "layout", "place:2", "preview")
        await c.say("آزمون منوی حساب")
        await c.clicks("save")
        button = c.store.snap.appearance.buttons["account"]
        assert (button.title, button.color, button.position) == (
            "حساب من",
            "success",
            2,
        )
        await c.say("/appearance")
        assert c.dialog.page == "appearance"
        await c.clicks("back")
        assert c.dialog.page == "manage"
        await c.clicks("appearance")
        assert c.dialog.page == "appearance"

    asyncio.run(scenario())


@pytest.mark.parametrize("actor", [CUSTOMER_ID, MANAGER])
def test_non_editor_has_no_shortcut_or_command_access(actor: int) -> None:
    async def scenario() -> None:
        c = ChatApp(actor)
        snap = c.store.snap
        c.store.snap = replace(
            snap,
            policy=replace(snap.policy, grants=frozenset({Permission.VIEW_SETTINGS})),
        )
        await c.say("/start")
        assert "/appearance" not in c.bot.sent[-1].text
        assert "appearance" not in c.dialog.previous_labels.values()
        await c.say(BUTTONS["appearance"].label)
        assert c.dialog.page == "home"
        for command in ("/appearance", "/start appearance"):
            await c.say(command)
            assert c.dialog.page == "denied" and "appearance" not in c.actions()
        assert c.store.calls == 0

    asyncio.run(scenario())


def test_keyboard_switch_sends_last_and_retires_only_superseded_bot_menus() -> None:
    async def scenario() -> None:
        c = ChatApp(CUSTOMER_ID)
        await c.say("/start")
        anchor = c.dialog.anchor
        await c.say(BUTTONS["services"].label)
        old = c.dialog.active
        stale = c.tap("home")
        receipt = await c.bot.send_message(CUSTOMER_ID, "رسید پرداخت")
        note = await c.bot.send_message(CUSTOMER_ID, "پیام مهم")
        c.bot.fail_delete = True
        await c.say(BUTTONS["account"].label)
        assert c.dialog.active == note.message_id + 1
        assert c.bot.deleted == [old]
        assert c.bot.disabled == [old]
        await c.feed(stale)
        assert c.dialog.page == "account"
        c.bot.fail_delete = False
        await c.clicks("topup", "back")
        assert c.dialog.page == "account" and c.dialog.active == note.message_id + 1
        old = c.dialog.active
        await asyncio.gather(
            *(
                c.say(BUTTONS[k].label)
                for k in ("services", "account", "services", "account")
            )
        )
        assert c.bot.deleted[1:] == list(range(old, old + 4))
        assert c.dialog.active == old + 4 and c.dialog.page == "account"
        assert c.dialog.anchor == anchor
        assert not {anchor, receipt.message_id, note.message_id} & set(c.bot.deleted)
        assert len(c.bot.edits) == 2
        await c.clicks("home")
        assert c.dialog.page == "home"
        assert not {receipt.message_id, note.message_id} & set(c.bot.deleted)

    asyncio.run(scenario())


def test_failed_keyboard_send_preserves_active_menu_and_nonce() -> None:
    async def scenario() -> None:
        c = ChatApp(CUSTOMER_ID)
        await c.say(BUTTONS["account"].label)
        previous = c.dialog
        c.bot.fail = "network"
        choice = c.update(BUTTONS["services"].label)
        await c.feed(choice)
        await c.feed(choice)
        assert not c.bot.deleted and c.dialog == previous
        assert len(c.bot.sent) == 3
        await c.clicks("topup", "back")
        assert c.dialog.page == "account"

    asyncio.run(scenario())


def test_no_generic_help_on_submenus_and_direct_vs_nested_back() -> None:
    async def scenario() -> None:
        c = ChatApp(CUSTOMER_ID)
        await c.say("/start")
        kb = c.bot.sent[-1].reply_markup
        assert isinstance(kb, ReplyKeyboardMarkup)
        assert [b.style for b in kb.keyboard[1]] == ["primary", "primary"]
        assert BUTTONS["guide"].label in [b.text for b in kb.keyboard[3]]
        for k in CUSTOMER:
            await c.say(BUTTONS[k].label)
            assert "guide" not in c.actions()
            if k != "guide":
                assert "راهنما" not in c.bot.sent[-1].text
            if k in ("services", "support", "topup", "invite"):
                assert set(c.actions()) == {"home"}
            if k == "services":
                assert "هنوز خدمتی برای سفارش در دسترس نیست." in c.bot.sent[-1].text
        await c.say(BUTTONS["orders"].label)
        await c.clicks("services")
        assert set(c.actions()) == {"back"}
        await c.clicks("back")
        assert c.dialog.page == "orders"
        await c.say(BUTTONS["topup"].label)
        await c.clicks("home")
        assert c.dialog.page == "home"

    asyncio.run(scenario())


def test_keyboard_replaces_stale_draft_after_settings_change() -> None:
    async def scenario() -> None:
        c = ChatApp()
        await c.edit()
        await c.clicks("title")
        c.store.snap = replace(c.store.snap, revision=2)
        await c.say(BUTTONS["services"].label)
        assert c.dialog.page == "services" and not c.dialog.draft
        assert c.store.calls == 0 and c.bot.sent[-1].text.endswith(
            "هنوز خدمتی برای سفارش در دسترس نیست."
        )

    asyncio.run(scenario())
