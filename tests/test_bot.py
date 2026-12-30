"""Exercise the real aiogram dispatcher without a network, database or credentials."""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any, cast
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from aiogram import Bot, Dispatcher
from aiogram.exceptions import TelegramBadRequest, TelegramNetworkError
from aiogram.methods import (
    AnswerCallbackQuery,
    DeleteMessage,
    EditMessageReplyMarkup,
    EditMessageText,
    SendMessage,
    SendRichMessage,
    TelegramMethod,
)
from aiogram.types import (
    CallbackQuery,
    Chat,
    Contact,
    InlineKeyboardMarkup,
    InputRichBlockButtons,
    InputRichBlockDetails,
    InputRichBlockDivider,
    InputRichBlockSectionHeading,
    InputRichBlockTable,
    Message,
    MessageEntity,
    PhotoSize,
    ReplyKeyboardMarkup,
    RichMessage,
    Update,
    User,
)
from pydantic import SecretStr
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncConnection

from app import evidence, identity, wallet
from app.access import AccessPolicy, Permission
from app.appearance import BUTTONS, CUSTOMER, Appearance
from app.appearance import Message as Template
from app.bot import Worker, checkout
from app.bot.dialog import Dialog
from app.bot.telegram import rich
from app.bot.views import View
from app.cards import Card
from app.customers import CustomerAction, Customers, MembershipRequired, Profile
from app.gateway import BezanCard, Payment
from app.identity import Case, Identity
from app.phone import PhoneResult, PhoneVerification, SmsPolicy
from app.rules import Channel, Method, Policy, Rules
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
        self.policy = Policy(1, Rules())
        self.joined = True
        self.missing: tuple[Channel, ...] = (
            Channel(chat_id=-55, title="فروشگاه", url="https://t.me/example"),
        )
        self.join_unavailable = False
        self.checks = 0
        self.verified = False
        self.trial = False
        self.pending: list[wallet.Deposit] = []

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
        if (
            appearance.messages["kyc_pledge_text"]
            != self.snap.appearance.messages["kyc_pledge_text"]
        ):
            assert reason.strip()
        else:
            assert not reason
        assert appearance != self.snap.appearance
        self.snap = replace(self.snap, appearance=appearance, revision=revision + 1)
        if self.unknown:
            raise TimeoutError
        return self.snap


@pytest.fixture(autouse=True)
def customer_store(monkeypatch: pytest.MonkeyPatch) -> None:
    @asynccontextmanager
    async def action(self: Customers, uid: int) -> AsyncIterator[CustomerAction]:
        store = cast(Store, self.shop)
        store.checks += 1
        if not store.joined or store.join_unavailable:
            raise MembershipRequired(store.missing, unavailable=store.join_unavailable)
        now = datetime.now(UTC)
        profile = Profile(
            uid,
            now,
            "1234" if store.verified else None,
            now if store.verified else None,
            None,
            trial=store.trial,
        )
        yield CustomerAction(cast(AsyncConnection, store), profile, store.policy)

    async def statement(
        a: CustomerAction, *, sandbox: bool = False
    ) -> wallet.Statement:
        return wallet.Statement(0, 0, 0, 0, 250000)

    async def recent(
        a: CustomerAction, *, sandbox: bool = False
    ) -> list[wallet.Deposit]:
        return cast(Store, a.db).pending

    monkeypatch.setattr(Customers, "action", action)
    monkeypatch.setattr(wallet, "statement", statement)
    monkeypatch.setattr(wallet, "recent", recent)
    monkeypatch.setattr(wallet, "history", AsyncMock(return_value=([], False)))
    monkeypatch.setattr("app.bot.customer.sms_enabled", AsyncMock(return_value=True))


class FakeBot(Bot):
    def __init__(self) -> None:
        super().__init__("999:dummy")
        self.sent: list[SendMessage] = []
        self.rich_sent: list[SendRichMessage] = []
        self.rich_edits: list[EditMessageText] = []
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
        if isinstance(method, SendRichMessage) or (
            isinstance(method, EditMessageText) and method.rich_message is not None
        ):
            if isinstance(method, SendRichMessage):
                self.rich_sent.append(method)
            else:
                self.rich_edits.append(method)
            failure = "Bad Request: rich messages are not supported"
            if self.fail in {"can't parse entities", "CUSTOM_EMOJI_ID_INVALID"}:
                failure, self.fail = self.fail, ""
            raise TelegramBadRequest(
                method=cast(TelegramMethod[object], method),
                message=failure,
            )
        if isinstance(method, AnswerCallbackQuery):
            self.answered.append(method)
        elif isinstance(method, EditMessageReplyMarkup):
            assert method.message_id
            if method.reply_markup is None:
                self.disabled.append(method.message_id)
            else:
                self.inline = method.reply_markup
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
        self.worker = worker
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
                message_id=self.dialog.active,
                chat=self.chat,
                date=datetime.now(UTC),
                reply_markup=self.bot.inline,
            ),
            data=self.actions()[action],
        )
        return Update(update_id=self.index, callback_query=query)

    async def clicks(self, *actions: str) -> None:
        for action in actions:
            await self.feed(self.tap(action))

    async def edit(self, key: str = "guide") -> None:
        await self.say("/start appearance")
        await self.clicks("buttons", "catalog:main", "button:" + key)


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
        assert "topup" not in c.actions()
        await c.clicks("history")
        assert c.dialog.active == original
        c.restart()
        c.bot.fail = "message to edit not found"
        await c.clicks("back")
        assert c.dialog.active != original and c.dialog.page == "account"
        assert "orders" not in c.actions()
        await c.say(BUTTONS["orders"].label)
        await c.clicks("services", "back")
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
        await c.clicks(
            "back",
            "settings",
            "appearance",
            "buttons",
            "catalog:main",
            "button:guide",
            "title",
        )
        await c.say("راهنمای فروشگاه")
        await c.clicks("paint:primary", "icon")
        await c.say("🧭")
        await c.clicks("use_icon", "preview")
        assert "save" in c.actions() and "reason" not in c.actions()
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
        assert "save" in c.actions() and "reason" not in c.actions()
        await c.clicks("save")
        assert c.store.snap.appearance.buttons["guide"] == BUTTONS["guide"]

    asyncio.run(scenario())


def test_revoked_manager_loses_draft_and_retains_web_only() -> None:
    async def scenario() -> None:
        c = ChatApp(MANAGER)
        await c.edit()
        await c.clicks("hide", "preview")
        assert "save" in c.actions() and "reason" not in c.actions()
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
        await c.clicks("messages", "texts:main", "message:welcome")
        await c.say("سلام {name}")
        assert c.dialog.page == "message" and c.dialog.hint
        assert "{first_name}" in (c.bot.edits[-1].text or "")
        await c.say(
            "سلام {first_name} به {shop_name}",
            [MessageEntity(type="bold", offset=0, length=4)],
        )
        assert "سلام سارا" in (c.bot.edits[-1].text or "")
        shown = c.bot.rich_edits[-1].rich_message
        assert shown and '"type":"bold"' in shown.model_dump_json()
        assert "save" in c.actions() and "reason" not in c.actions()
        await c.clicks("save")
        assert c.store.snap.appearance.messages["welcome"].html.startswith("<b>سلام")

    asyncio.run(scenario())


def test_known_failure_fallback_unknown_no_repeat() -> None:
    async def scenario() -> None:
        c = ChatApp()
        c.bot.fail = "can't parse entities"
        await c.say("/start")
        assert len(c.bot.rich_sent) == 1 and len(c.bot.sent) == 1
        assert c.bot.sent[0].parse_mode is None and "<b>" not in c.bot.sent[0].text
        c.bot.fail = "network"
        await c.say(BUTTONS["guide"].label)
        assert len(c.bot.sent) == 2 and len(c.bot.rich_sent) == 2

    asyncio.run(scenario())


def test_uncertain_commit_checked_without_second_write() -> None:
    async def scenario() -> None:
        c = ChatApp()
        c.store.unknown = True
        await c.edit()
        await c.clicks("hide", "preview")
        assert "save" in c.actions() and "reason" not in c.actions()
        await c.clicks("save")
        assert c.dialog.page == "uncertain"
        await c.clicks("check")
        assert c.dialog.page == "saved" and c.store.calls == 1

    asyncio.run(scenario())


def test_preview_sample_and_unchanged_save_only_answer_callback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def scenario() -> None:
        c = ChatApp()
        await c.edit()
        await c.clicks("hide", "preview")
        draft = c.dialog
        edits = len(c.bot.edits)
        await c.clicks("sample")
        assert (
            c.bot.answered[-1].text
            == c.store.snap.appearance.messages["sample_button"].plain
        )
        assert c.dialog == draft and len(c.bot.edits) == edits
        commit = AsyncMock(side_effect=TimeoutError)
        monkeypatch.setattr(c.store, "change_appearance", commit)
        await c.clicks("save")
        pending = c.dialog
        assert pending.page == "uncertain"
        edits = len(c.bot.edits)
        await c.clicks("check", "check")
        assert (
            c.bot.answered[-1].text
            == c.store.snap.appearance.messages["edit_wait"].plain
        )
        assert c.dialog == pending and len(c.bot.edits) == edits
        commit.assert_awaited_once()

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
        await c.clicks("buttons", "catalog:editor", "button:preview", "hide", "preview")
        assert "save" in c.actions() and "reason" not in c.actions()
        await c.clicks("save")
        assert c.store.snap.appearance.buttons["preview"].visible
        await c.say(BUTTONS["account"].label)
        assert c.bot.inline
        assert "history" in c.actions() and "orders" not in c.actions()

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
        assert "save" in c.actions() and "reason" not in c.actions()
        await c.clicks("save")
        assert c.store.snap.appearance.buttons["guide"].group == "admin"
        await c.say(BUTTONS["manage"].label)
        assert "guide" in c.actions()
        await c.clicks(
            "settings",
            "appearance",
            "buttons",
            "catalog:shared",
            "button:home",
            "title",
        )
        await c.say("برگشت به خانه")
        await c.clicks("paint:default", "preview")
        assert "مسیرهای مشترک" in (c.bot.edits[-1].text or "")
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
        assert "save" in c.actions() and "reason" not in c.actions()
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
        rich, plain = c.bot.rich_sent[-1].reply_markup, c.bot.sent[-1].reply_markup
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
def test_editor_via_settings_respects_access_and_saves_custom_layout(
    actor: int,
) -> None:
    async def scenario() -> None:
        c = ChatApp(actor)
        await c.say("/start")
        home = c.bot.sent[-1]
        assert "/appearance" not in home.text
        assert isinstance(home.reply_markup, ReplyKeyboardMarkup)
        assert [b.text for b in home.reply_markup.keyboard[-1]] == [
            BUTTONS["manage"].label
        ]
        await c.say(BUTTONS["manage"].label)
        assert "appearance" not in c.actions() and "settings" in c.actions()
        await c.clicks(
            "settings", "appearance", "buttons", "catalog:main", "button:account"
        )
        assert {"title", "color", "layout"} <= c.actions().keys()
        await c.clicks("title")
        await c.say("حساب من")
        await c.clicks("paint:success", "layout", "place:2", "preview")
        assert "save" in c.actions() and "reason" not in c.actions()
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
        assert c.dialog.page == "settings"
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
        await c.clicks("history", "back")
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
        await c.clicks("history", "back")
        assert c.dialog.page == "account"

    asyncio.run(scenario())


def test_no_generic_help_on_submenus_and_direct_vs_nested_back() -> None:
    async def scenario() -> None:
        c = ChatApp(CUSTOMER_ID)
        await c.say("/start")
        kb = c.bot.sent[-1].reply_markup
        assert isinstance(kb, ReplyKeyboardMarkup)
        full = c.bot.rich_sent[-1].reply_markup
        assert isinstance(full, ReplyKeyboardMarkup)
        assert [b.style for b in full.keyboard[1]] == ["primary", "primary"]
        assert all(b.style is None for b in kb.keyboard[1])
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


def test_membership_guard_rechecks_callbacks_and_hides_customer_keyboard() -> None:
    async def scenario() -> None:
        c = ChatApp(CUSTOMER_ID)
        await c.say(BUTTONS["account"].label)
        prev = c.tap("history")
        c.store.joined = False
        await c.feed(prev)
        assert c.dialog.page == "join" and not c.dialog.anchor
        assert set(c.actions()) == {"check_join"}
        at = c.dialog.active
        await c.clicks("check_join")
        assert c.dialog.page == "join" and c.dialog.active == at
        for txt in ("/appearance", BUTTONS["topup"].label, "/start"):
            await c.say(txt)
            assert c.dialog.page == "join" and not c.dialog.anchor
        c.store.joined = True
        await c.clicks("check_join")
        assert c.dialog.page == "home" and c.dialog.anchor
        assert c.store.checks == 7

    asyncio.run(scenario())


def test_membership_recheck_and_outage_preserve_prompt_and_nonce() -> None:
    async def scenario() -> None:
        c = ChatApp(CUSTOMER_ID)
        c.store.joined = False
        await c.say(BUTTONS["account"].label)
        prompt = c.dialog
        first, second = c.tap("check_join"), c.tap("check_join")
        await asyncio.gather(c.feed(first), c.feed(second))
        assert [a.text for a in c.bot.answered] == ["شما هنوز عضو نشدید"] * 2
        c.store.join_unavailable = True
        c.restart()
        await c.clicks("check_join")
        assert len(c.bot.answered) == 3 and all(
            not a.show_alert for a in c.bot.answered
        )
        assert (
            c.bot.answered[-1].text
            == c.store.snap.appearance.messages["acct_join_retry"].plain
        )
        assert c.dialog == prompt and c.store.checks == 4
        assert len(c.bot.sent) == len(c.bot.rich_sent) == 1
        assert not c.bot.edits and not c.bot.rich_edits and not c.bot.deleted
        c.store.join_unavailable = False
        c.store.joined = True
        await c.clicks("check_join")
        assert c.dialog.page == "account" and c.dialog.keyboard_shown
        assert len(c.bot.answered) == 4 and c.bot.answered[-1].text is None

    asyncio.run(scenario())


def test_partial_membership_updates_the_existing_prompt_with_custom_feedback() -> None:
    async def scenario() -> None:
        c = ChatApp(CUSTOMER_ID)
        c.store.snap.appearance.messages["acct_not_joined"] = Template(
            html="<b>عضویت ناقص</b>", plain="عضویت کامل نیست", custom_plain=True
        )
        c.store.joined = False
        c.store.missing += (
            Channel(chat_id=-56, title="دوم", url="https://t.me/second"),
        )
        await c.say("/start")
        prompt = c.dialog
        stale = c.tap("check_join")
        c.store.missing = c.store.missing[1:]
        await c.clicks("check_join")
        assert c.bot.answered[-1].text == "عضویت کامل نیست"
        assert c.dialog.active == prompt.active and c.dialog.nonce != prompt.nonce
        assert len(c.bot.sent) == 1 and len(c.bot.edits) == 1 and not c.bot.deleted
        assert (
            c.bot.inline
            and c.bot.inline.inline_keyboard[0][0].url == "https://t.me/second"
        )
        assert "https://t.me" not in str(c.cache.data)
        await c.feed(stale)
        assert (
            c.store.checks == 2
            and c.bot.answered[-1].text
            == c.store.snap.appearance.messages["stale"].plain
        )
        await c.clicks("check_join")
        assert c.store.checks == 3 and len(c.bot.edits) == 1

    asyncio.run(scenario())


def test_old_rich_membership_prompt_recheck_and_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def scenario() -> None:
        c = ChatApp(CUSTOMER_ID)
        c.store.joined = False
        button = c.store.snap.appearance.buttons["channel"]
        button.emoji, button.custom_emoji_id = "📣", "1234"
        await c.say("/start")
        prompt = c.dialog
        assert "join_unavailable" not in prompt.model_dump(exclude_defaults=True)
        markup = c.bot.rich_sent[-1].rich_message
        page = RichMessage.model_validate(markup.model_dump(exclude_none=True))
        tap = c.tap("check_join")
        assert tap.callback_query and isinstance(tap.callback_query.message, Message)
        msg = tap.callback_query.message.model_copy(
            update={"reply_markup": None, "rich_message": page}
        )
        event = tap.callback_query.model_copy(update={"message": msg})
        await c.feed(tap.model_copy(update={"callback_query": event}))
        assert c.bot.answered[-1].text == "شما هنوز عضو نشدید"
        monkeypatch.setattr(
            c.worker.customer, "render", AsyncMock(side_effect=TimeoutError)
        )
        await c.clicks("check_join")
        assert len(c.bot.answered) == 2
        assert (
            c.bot.answered[-1].text
            == c.store.snap.appearance.messages["acct_join_retry"].plain
        )
        assert c.dialog == prompt and not c.bot.rich_edits and not c.bot.edits

    asyncio.run(scenario())


def enable_charges(c: ChatApp) -> None:
    c.store.policy = Policy(
        2,
        Rules(
            sms=SmsPolicy(template_id=1234),
            phone_limit=650000,
            full_limit=3000000,
            methods=(Method.CARD,),
            minimum=50000,
            maximum=500000,
            support="https://t.me/support_example",
        ),
    )
    c.worker.customer.data_key = SecretStr("3" * 64)
    c.worker.customer.card = Card(
        SecretStr("0" * 16), SecretStr("نمونه"), SecretStr("x" * 32)
    )


def test_private_contact_and_sms_return_to_charge() -> None:
    async def scenario() -> None:
        c = ChatApp(CUSTOMER_ID)
        enable_charges(c)
        phone = AsyncMock(spec=PhoneVerification)
        phone.request.return_value = PhoneResult.SENT
        c.worker.customer.phone = phone
        await c.say(BUTTONS["topup"].label)
        await c.clicks("verify_phone")
        assert c.dialog.page == "contact" and not c.dialog.anchor
        kb = c.bot.sent[-1].reply_markup
        assert isinstance(kb, ReplyKeyboardMarkup) and kb.keyboard[0][0].request_contact
        before = len(c.bot.sent)
        await c.say(BUTTONS["cancel"].label)
        assert len(c.bot.sent) == before + 1
        assert c.dialog.page == "topup" and c.dialog.keyboard_shown
        await c.clicks("verify_phone")
        mobile = "0912000" + "1234"
        await c.say(mobile)
        assert c.dialog.page == "contact"
        phone.request.assert_not_awaited()
        update = c.update("")
        assert update.message
        contact = Contact(user_id=CUSTOMER_ID, phone_number=mobile, first_name="نمونه")
        await c.feed(
            update.model_copy(
                update={
                    "message": update.message.model_copy(
                        update={"text": None, "contact": contact}
                    )
                }
            )
        )
        assert c.dialog.page == "otp"
        challenge = c.dialog.challenge
        assert challenge == update.message.message_id
        phone.confirm.return_value = PhoneResult.WRONG_CODE
        await c.say("wrong")
        assert c.dialog.page == "otp"

        def verified(*args: object, **kwargs: object) -> PhoneResult:
            c.store.verified = True
            return PhoneResult.VERIFIED

        phone.confirm.side_effect = verified
        await c.say("test-code")
        phone.confirm.assert_awaited_with(CUSTOMER_ID, challenge, "test-code")
        assert c.dialog.page == "topup" and "card" in c.actions()
        assert "test-code" not in str(c.cache.data) and mobile not in str(c.cache.data)

    asyncio.run(scenario())


def test_disabled_and_changed_charge_configuration() -> None:
    async def scenario() -> None:
        c = ChatApp(CUSTOMER_ID)
        c.store.verified = True
        await c.say(BUTTONS["topup"].label)
        assert set(c.actions()) == {"home"}
        enable_charges(c)
        await c.say(BUTTONS["topup"].label)
        assert "gateway" not in c.actions()
        await c.clicks("card")
        for text in ("۱,۰۰", "۳.۴", "-100000", "۱", "ok"):
            await c.say(text)
            assert c.dialog.page == "amount" and not c.dialog.deposit
        await c.say("۲۵۱٬۰۰۰")
        assert set(c.actions()) == {"cancel"}
        assert "پشتیبانی" not in (c.bot.edits[-1].text or "")
        assert c.dialog.page == "amount"
        await c.say("۲۰۰٬۰۰۰")
        assert c.dialog.page == "quote"
        await c.clicks("edit_amount")
        await c.say("250000")
        assert c.dialog.page == "quote" and c.dialog.amount == 250000
        c.store.policy = replace(c.store.policy, revision=3)
        await c.clicks("get_card")
        assert c.dialog.page == "topup" and not c.dialog.deposit

    asyncio.run(scenario())


def test_replace_unpaid_card(monkeypatch: pytest.MonkeyPatch) -> None:
    async def scenario() -> None:
        c = ChatApp(CUSTOMER_ID)
        enable_charges(c)
        c.store.verified = True
        key = uuid4()
        record = wallet.Deposit(
            key,
            CUSTOMER_ID,
            Method.CARD,
            200000,
            wallet.State.OPEN,
            datetime.now(UTC),
            None,
            c.worker.customer.card.fingerprint,
        )
        c.store.pending = [record]
        held = wallet.Statement(0, 0, 0, 200000, 50000)
        statement = AsyncMock(return_value=held)
        cancel = AsyncMock(return_value=wallet.State.REJECTED)
        lookup = AsyncMock(return_value=record)
        monkeypatch.setattr(wallet, "statement", statement)
        monkeypatch.setattr(wallet, "get_deposit", lookup)
        monkeypatch.setattr(wallet, "cancel_invoice", cancel)
        await c.say(BUTTONS["topup"].label)
        assert "resume_card" in c.actions()
        await c.clicks("unpaid", "back")
        assert c.dialog.page == "payment"
        cancel.assert_not_awaited()
        await c.clicks("unpaid")
        assert "cancel_invoice" in c.actions()
        statement.return_value = wallet.Statement(0, 0, 0, 0, 250000)
        await c.clicks("replace_card")
        cancel.assert_awaited_once()
        assert cancel.await_args_list[0].args[1] == key
        assert c.dialog.page == "amount" and c.dialog.deposit is None
        await c.say("220000")
        assert c.dialog.page == "quote" and c.dialog.deposit not in (None, key)
        statement.return_value = held
        await c.say(BUTTONS["topup"].label)
        await c.clicks("unpaid")
        lookup.return_value = replace(record, state=wallet.State.REVIEW, has_image=True)
        await c.clicks("replace_card")
        cancel.assert_awaited_once()
        assert "track" in c.actions() and "unpaid" not in c.actions()

    asyncio.run(scenario())


def test_invoice_replay_receipt_and_tracking(monkeypatch: pytest.MonkeyPatch) -> None:
    async def scenario() -> None:
        c = ChatApp(CUSTOMER_ID)
        enable_charges(c)
        c.store.verified = True
        await c.say(BUTTONS["topup"].label)
        await c.clicks("card")
        await c.say("۲۰۰۰۰۰")
        key = c.dialog.deposit
        assert key
        now = datetime.now(UTC)
        record = wallet.Deposit(
            key,
            CUSTOMER_ID,
            Method.CARD,
            200000,
            wallet.State.OPEN,
            now,
            None,
            c.worker.customer.card.fingerprint,
        )
        issue = AsyncMock(return_value=record)
        lookup = AsyncMock(return_value=record)

        from app.receipts import Photo

        monkeypatch.setattr(
            Photo,
            "fetch",
            AsyncMock(
                side_effect=lambda bot, m: Photo(
                    m.message_id, "photo", "fake", b"image"
                )
            ),
        )

        async def submit(
            action: CustomerAction, ref: UUID, photo: Photo, secret: SecretStr
        ) -> wallet.State:
            mid = photo.message_id
            assert ref == key
            lookup.return_value = replace(
                record, state=wallet.State.REVIEW, receipt_message=mid
            )
            return wallet.State.REVIEW

        post = AsyncMock(side_effect=submit)
        monkeypatch.setattr(wallet, "invoice", issue)
        monkeypatch.setattr(wallet, "get_deposit", lookup)
        monkeypatch.setattr(wallet, "submit_receipt", post)
        c.bot.fail = "network"
        await c.clicks("get_card")
        assert c.dialog.page == "quote" and c.dialog.deposit == key
        first, second = c.tap("get_card"), c.tap("get_card")
        await asyncio.gather(c.feed(first), c.feed(second))
        assert issue.await_count == 2
        assert all(call.args[1] == key for call in issue.await_args_list)
        assert c.dialog.page == "payment" and "unpaid" in c.actions()
        assert issue.await_args_list[-1].kwargs["destination"] == record.destination
        assert c.bot.inline
        shown = c.bot.rich_edits[-1].rich_message
        assert shown and shown.blocks
        for rows in (
            c.bot.inline.inline_keyboard,
            [b.buttons for b in shown.blocks if isinstance(b, InputRichBlockButtons)],
        ):
            assert {
                k.copy_text.text
                for row in rows
                for k in row
                if k.copy_text and not k.callback_data
            } == {"0" * 16, str(key)}
        assert "0" * 16 not in str(c.cache.data)
        c.worker.customer.card = replace(
            c.worker.customer.card, number=SecretStr("1" * 16)
        )
        await c.clicks("unpaid", "back")
        body = c.bot.edits[-1].text or ""
        assert "1" * 16 not in body and "واریز نکن" in body
        assert {
            k.copy_text.text
            for row in c.bot.inline.inline_keyboard
            for k in row
            if k.copy_text
        } == {str(key)}
        await c.say("not a photo")
        post.assert_not_awaited()
        update = c.update("")
        assert update.message
        photo = PhotoSize(file_id="photo", file_unique_id="fake", width=100, height=100)
        event = update.model_copy(
            update={
                "message": update.message.model_copy(
                    update={"text": None, "photo": [photo]}
                )
            }
        )
        await c.feed(event)
        await c.feed(event)
        assert "track" in c.actions()
        await c.clicks("track", "home")
        post.assert_awaited_once()
        assert update.message.message_id not in c.bot.deleted
        assert "0" * 16 not in str(c.cache.data)

    asyncio.run(scenario())


def test_rejoin_recovers_payment_menu_without_replaying_confirm(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def scenario() -> None:
        c = ChatApp(CUSTOMER_ID)
        enable_charges(c)
        c.store.verified = True
        issue = AsyncMock()
        monkeypatch.setattr(wallet, "invoice", issue)
        await c.say(BUTTONS["topup"].label)
        await c.clicks("card")
        await c.say("200000")
        assert c.dialog.page == "quote"
        c.store.joined = False
        stale = c.tap("get_card")
        await c.clicks("get_card")
        assert c.dialog.page == "join"
        c.store.joined = True
        await c.clicks("check_join")
        assert c.dialog.page == "topup" and c.dialog.keyboard_shown
        assert "card" in c.actions() and not c.dialog.deposit
        await c.feed(stale)
        issue.assert_not_awaited()

    asyncio.run(scenario())


def test_rich_account_contains_daily_details_and_no_charge_shortcut() -> None:
    async def scenario() -> None:
        c = ChatApp(CUSTOMER_ID)
        enable_charges(c)
        c.store.verified = True
        d = Dialog()
        d.start("account")
        view = await c.worker.customer.render(
            c.bot, CUSTOMER_ID, "سارا", d, c.store.snap, "", None
        )
        assert view and view.blocks
        message = rich(view, "token")
        assert message.is_rtl and message.blocks
        assert [type(x) for x in message.blocks[:5]] == [
            InputRichBlockSectionHeading,
            InputRichBlockTable,
            InputRichBlockDivider,
            InputRichBlockTable,
            InputRichBlockDetails,
        ]
        assert (
            view.accepts("history")
            and not view.accepts("orders")
            and not view.accepts("topup")
        )
        for text in ("سارا", "۶۵۰٬۰۰۰", "۲۵۰٬۰۰۰", "1234"):
            assert text in view.text and text in message.model_dump_json()

    asyncio.run(scenario())


def test_no_support_redirect_when_support_unconfigured() -> None:
    async def scenario() -> None:
        c = ChatApp(CUSTOMER_ID)
        await c.say(BUTTONS["support"].label)
        assert "فعال نشده" in c.bot.sent[-1].text
        assert set(c.actions()) == {"home"}
        enable_charges(c)
        await c.say(BUTTONS["support"].label)
        assert (
            c.bot.inline
            and c.bot.inline.inline_keyboard[0][0].url == c.store.policy.rules.support
        )

    asyncio.run(scenario())


def test_edit_kyc_pledge_with_custom_emoji_in_telegram() -> None:
    async def scenario() -> None:
        c = ChatApp()
        await c.say("/appearance")
        await c.clicks("messages", "texts:kyc", "message:kyc_pledge_text")
        await c.say(
            "⭐ متن نمونه {shop_name}",
            [
                MessageEntity(
                    type="custom_emoji", offset=0, length=1, custom_emoji_id="999"
                )
            ],
        )
        assert c.dialog.page == "preview"
        assert "save" not in c.actions() and "reason" in c.actions()
        await c.clicks("reason")
        await c.say("تغییر متن نمونه")
        await c.clicks("save")
        pledge = c.store.snap.appearance.messages["kyc_pledge_text"]
        assert 'emoji-id="999"' in pledge.html
        assert pledge.render("هما", "").plain == "⭐ متن نمونه هما"
        assert c.store.calls == 1

    asyncio.run(scenario())


class CaseService:
    def __init__(self, c: ChatApp, monkeypatch: pytest.MonkeyPatch):
        c.store.verified = True
        enable_charges(c)
        self.case: Case | None = None
        self.service = AsyncMock(spec=Identity)
        c.worker.customer.verification_service = self.service
        self.service.begin.side_effect = self.begin
        self.service.save.side_effect = self.save
        self.service.submit.side_effect = self.submit
        self.service.cancel.side_effect = self.cancel
        monkeypatch.setattr(identity, "current", self.current)
        self.download = AsyncMock(return_value=b"synthetic-image")
        monkeypatch.setattr(evidence, "download", self.download)

    async def current(self, a: CustomerAction) -> Case | None:
        return self.case

    async def begin(self, a: CustomerAction) -> Case:
        self.case = Case(
            id=12,
            revision=1,
            state="draft",
            missing=("card", "pledge", "video", "pan"),
            suffix=None,
            correction=None,
            reason="",
            expires_at=datetime.now(UTC),
            policy=a.policy.rules.kyc,
            pledge=Template(
                html="متن پرونده اول {shop_name}", plain="متن پرونده اول {shop_name}"
            ),
        )
        return self.case

    def change(self, case_id: int, revision: int, **values: Any) -> Case:
        assert self.case
        assert self.case.id == case_id and self.case.revision == revision
        self.case = replace(self.case, revision=revision + 1, **values)
        return self.case

    async def save(
        self,
        a: CustomerAction,
        case_id: int,
        revision: int,
        kind: str,
        data: str | bytes,
        message_id: int,
    ) -> Case:
        assert self.case
        return self.change(
            case_id,
            revision,
            state="draft",
            missing=tuple(k for k in self.case.missing if k != kind),
            suffix=str(data)[-4:] if kind == "pan" else self.case.suffix,
            correction=None,
        )

    async def submit(self, a: CustomerAction, case_id: int, revision: int) -> Case:
        return self.change(case_id, revision, state="pending")

    async def cancel(self, a: CustomerAction, case_id: int, revision: int) -> Case:
        return self.change(case_id, revision, state="cancelled")


def test_kyc_draft_edit_resume_and_single_submit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def scenario() -> None:
        c = ChatApp(CUSTOMER_ID)
        service = CaseService(c, monkeypatch)
        await c.say(BUTTONS["account"].label)
        await c.clicks("upgrade")
        assert c.dialog.case_step == "intro" and not service.case
        c.store.policy = replace(c.store.policy, revision=3)
        await c.clicks("kyc_start")
        service.service.begin.assert_not_awaited()
        await c.clicks("kyc_start")
        assert c.dialog.case_step == "card"
        await c.say("sample-card")
        assert "متن پرونده اول هما" in (c.bot.edits[-1].text or "")
        assert c.dialog.case_step == "pledge" and c.index in c.bot.deleted
        await c.clicks("kyc_pause", "kyc_account", "kyc_status", "kyc_resume")
        assert c.dialog.case_step == "pledge"
        await c.say("sample-pledge")
        assert c.dialog.case_step == "video"
        await c.say("sample-video")
        assert c.dialog.case_step == "pan"
        await c.say("123")
        assert c.dialog.case_step == "pan" and "CVV2" in (c.bot.edits[-1].text or "")
        pan = "1234" * 3 + "1238"
        await c.say(pan)
        assert c.dialog.case_step == "review" and c.index in c.bot.deleted
        assert pan not in str(c.cache.data) and "synthetic-image" not in str(
            c.cache.data
        )
        await c.clicks("kyc_edit", "kyc_card")
        await c.say("sample-replacement")
        assert c.dialog.case_step == "review"
        first, second = c.tap("kyc_submit"), c.tap("kyc_submit")
        await asyncio.gather(c.feed(first), c.feed(second))
        service.service.submit.assert_awaited_once()
        assert c.dialog.case_step == "pending"
        await c.clicks("kyc_account", "kyc_status")
        assert c.dialog.case_step == "pending" and set(c.actions()) == {"kyc_account"}

    asyncio.run(scenario())


def test_kyc_trial_edit_back_and_resume(monkeypatch: pytest.MonkeyPatch) -> None:
    async def scenario() -> None:
        c = ChatApp()
        service = CaseService(c, monkeypatch)
        c.store.verified = False
        c.store.trial = True
        await c.say(BUTTONS["account"].label)
        await c.clicks("upgrade", "kyc_start")
        for sample in (
            "sample-card",
            "sample-pledge",
            "sample-video",
            "1234" * 3 + "1238",
        ):
            await c.say(sample)
        assert c.dialog.case_step == "review" and "kyc_submit" not in c.actions()
        draft = service.case

        await c.clicks("kyc_edit", "kyc_card", "back", "back")
        assert c.dialog.case_step == "review"
        await c.clicks("back", "back")
        assert c.dialog.case_step == "video"
        await c.clicks("kyc_pause", "kyc_resume", "kyc_edit", "kyc_pledge")
        await c.clicks("cancel", "back")
        assert c.dialog.case_step == "pledge"
        await c.clicks("back")
        assert c.dialog.case_step == "edit"
        await c.clicks("kyc_video", "kyc_pause", "kyc_resume", "back", "back")
        assert c.dialog.case_step == "video"
        await c.clicks("kyc_pause", "kyc_account", "kyc_status", "kyc_resume")
        assert c.dialog.case_step == "review" and "kyc_submit" not in c.actions()
        assert service.case == draft
        service.service.cancel.assert_not_awaited()
        service.service.submit.assert_not_awaited()

    asyncio.run(scenario())


def test_kyc_rapid_back_ignores_stale_pause(monkeypatch: pytest.MonkeyPatch) -> None:
    async def scenario() -> None:
        c = ChatApp()
        service = CaseService(c, monkeypatch)
        c.store.verified = False
        c.store.trial = True
        await c.say(BUTTONS["account"].label)
        await c.clicks("upgrade", "kyc_start")
        assert service.case
        draft = service.change(
            service.case.id, service.case.revision, missing=(), suffix="1234"
        )
        await c.clicks("kyc_pause", "kyc_resume", "kyc_edit", "kyc_card")
        stale_pause = c.tap("kyc_pause")
        await c.clicks("back", "back")
        assert c.dialog.case_step == "review"

        remember = c.worker._remember
        published: list[str] = []

        async def delayed_publish(key: str, d: Dialog) -> None:
            # Other taps arrive after editing the message, before saving its nonce.
            await asyncio.sleep(0)
            await remember(key, d)
            published.append(d.case_step)

        monkeypatch.setattr(c.worker, "_remember", delayed_publish)
        for expected in ("pan", "video"):
            page = c.bot.rich_edits[-1].rich_message
            assert page and page.blocks
            assert {
                b.callback_data
                for row in page.blocks
                if isinstance(row, InputRichBlockButtons)
                for b in row.buttons
            } == set(c.actions().values())
            back, repeat = c.tap("back"), c.tap("back")
            pause, late_pause = c.tap("kyc_pause"), c.tap("kyc_pause")
            await asyncio.gather(
                c.feed(stale_pause),
                c.feed(back),
                c.feed(repeat),
                c.feed(pause),
                c.feed(back),
            )
            assert c.dialog.case_step == expected
            stale_pause = late_pause

        assert published == ["pan", "video"]
        assert service.case == draft
        service.service.save.assert_not_awaited()
        service.service.submit.assert_not_awaited()
        service.service.cancel.assert_not_awaited()

    asyncio.run(scenario())


def test_kyc_limit_and_membership_loss_before_persist(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def scenario() -> None:
        c = ChatApp(CUSTOMER_ID)
        service = CaseService(c, monkeypatch)
        await c.say(BUTTONS["topup"].label)
        await c.clicks("card")
        await c.say("300000")
        assert "upgrade" in c.actions()
        await c.clicks("upgrade", "back")
        assert c.dialog.page == "amount"
        await c.say("300000")
        await c.clicks("upgrade", "kyc_start")

        async def leave(bot: Bot, message: Message, kind: str) -> bytes:
            c.store.joined = False
            return b"synthetic-image"

        service.download.side_effect = leave
        await c.say("sample-document")
        assert c.dialog.page == "join" and c.index in c.bot.deleted
        service.service.save.assert_not_awaited()

    asyncio.run(scenario())


def test_kyc_revoked_access_and_preventing_evidence_replay(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def scenario() -> None:
        c = ChatApp(CUSTOMER_ID)
        service = CaseService(c, monkeypatch)
        await c.say(BUTTONS["account"].label)
        await c.clicks("upgrade", "kyc_start")
        msg = c.update("")
        assert msg.message
        await c.feed(
            msg.model_copy(
                update={"message": msg.message.model_copy(update={"caption": "نمونه"})}
            )
        )
        service.download.assert_not_awaited()
        assert c.dialog.case_step == "card"
        service.change(12, 1, state="expired")
        await c.say("stale-input")
        assert c.dialog.case_step == "expired"
        service.download.assert_not_awaited()
        service.service.save.assert_not_awaited()
        await c.clicks("kyc_restart", "kyc_start")
        await c.clicks("cancel", "back", "cancel", "kyc_discard")
        assert c.dialog.case_step == "cancelled"
        service.service.cancel.assert_awaited_once()
        await c.clicks("kyc_account", "upgrade")
        c.worker.customer.verification_service = None
        await c.clicks("kyc_start")
        assert c.dialog.case_step == "off"
        service.service.begin.assert_awaited()

    asyncio.run(scenario())


def test_kyc_correction_and_unknown_submit_status_read_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def scenario() -> None:
        c = ChatApp(CUSTOMER_ID)
        service = CaseService(c, monkeypatch)
        await c.say(BUTTONS["account"].label)
        await c.clicks("upgrade", "kyc_start")
        service.change(
            12,
            1,
            state="correction",
            correction="pledge",
            reason="عکس ناخواناست",
            suffix="1234",
            missing=("pledge",),
        )
        await c.say(BUTTONS["account"].label)
        await c.clicks("kyc_status")
        assert c.dialog.case_step == "correction"
        await c.clicks("kyc_fix")
        assert c.dialog.case_step == "pledge" and "kyc_edit" not in c.actions()
        await c.say("replacement")
        assert c.dialog.case_step == "review"
        assert service.service.save.await_args.args[3] == "pledge"
        service.service.submit.side_effect = TimeoutError
        await c.clicks("kyc_submit")
        assert c.dialog.case_step == "unknown" and "kyc_submit" not in c.actions()
        service.change(12, 3, state="pending")
        await c.clicks("kyc_check")
        assert c.dialog.case_step == "pending"
        service.service.submit.assert_awaited_once()

    asyncio.run(scenario())


def test_kyc_failed_download_keeps_only_the_current_step_and_cleans_input(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def scenario() -> None:
        c = ChatApp(CUSTOMER_ID)
        service = CaseService(c, monkeypatch)
        await c.say(BUTTONS["account"].label)
        await c.clicks("upgrade", "kyc_start")
        service.download.side_effect = OSError()
        await c.say("synthetic-document")
        assert c.dialog.case_step == "card"
        service.service.save.assert_not_awaited()
        assert c.index in c.bot.deleted
        c.store.offline = True
        await c.say("synthetic-document")
        assert c.index in c.bot.deleted

    asyncio.run(scenario())


def test_manual_credit_private_summary_double_confirmation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def scenario() -> None:
        from app import operations

        c = ChatApp()
        enable_charges(c)
        info = AsyncMock(
            return_value={
                "enabled": True,
                "minimum": 1,
                "maximum": 200000,
                "sales_revision": 3,
                "customer": {"verified_at": "ok", "remaining": 99000, "balance": 4000},
            }
        )
        post = AsyncMock(return_value=wallet.State.SETTLED)
        monkeypatch.setattr(operations, "credit_info", info)
        monkeypatch.setattr(wallet, "manual_credit", post)
        await c.say(BUTTONS["manage"].label)
        await c.clicks("manual_credit")
        await c.say("۱۲۳۴۵۶۷")
        info.assert_awaited_once_with(c.store, OWNER, 1234567)
        await c.say("100000")
        assert c.dialog.finance_step == "m.amount"
        await c.say("۱۲۳۴۵")
        await c.say("SAMPLE123456")
        await c.say("bank checked")
        assert "SAMPLE123456" not in str(c.cache.data) and "bank checked" not in str(
            c.cache.data
        )
        ref = c.dialog.finance_id
        assert ref and "f_match" in c.actions()
        first, second = c.tap("f_match"), c.tap("f_match")
        await asyncio.gather(c.feed(first), c.feed(second))
        post.assert_awaited_once_with(
            c.store,
            OWNER,
            1234567,
            ref,
            12345,
            "SAMPLE123456",
            "bank checked",
            sales_revision=3,
        )
        assert not c.dialog.finance_data

    asyncio.run(scenario())


def test_history_selects_only_specific_owned_record_after_restart(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def scenario() -> None:
        c = ChatApp(CUSTOMER_ID)
        c.store.verified = True
        ref = uuid4()
        record = wallet.Deposit(
            ref,
            CUSTOMER_ID,
            Method.CARD,
            300,
            wallet.State.EXPIRED,
            datetime.now(UTC),
            None,
        )
        history = AsyncMock(
            side_effect=[([record], True), ([record], False), ([record], False)]
        )
        lookup = AsyncMock(return_value=record)
        monkeypatch.setattr(wallet, "history", history)
        monkeypatch.setattr(wallet, "get_deposit", lookup)
        await c.say(BUTTONS["account"].label)
        await c.clicks("history", "f_next")
        c.restart()
        await c.clicks("h." + ref.hex)
        assert c.dialog.deposit == ref and "unpaid" not in c.actions()
        assert str(ref) in (c.bot.edits[-1].text or "")
        await c.clicks("back")
        assert c.dialog.page == "history" and c.dialog.history_page == 2
        assert [x.args[1] for x in history.await_args_list] == [1, 2, 2]

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("code", "amount"), [("a", 150), ("a", 170), ("r", 0), ("i", 0), ("x", 0)]
)
def test_receipt_photo_routes_use_shared_decision(
    monkeypatch: pytest.MonkeyPatch, code: str, amount: int
) -> None:
    async def scenario() -> None:
        from app import operations
        from app.bot import finance

        c = ChatApp()
        enable_charges(c)
        key = uuid4()
        d = Dialog(
            page="finance", finance_step=code, finance_id=key, finance_revision=3
        )
        decision = AsyncMock(
            return_value=wallet.State.SETTLED if code == "a" else wallet.State.REJECTED
        )
        discrepancy = AsyncMock()
        row = {
            "method": "card",
            "state": "review",
            "user_id": 42,
            "amount": 150,
            "id": str(key),
            "has_receipt": True,
            "issue": code == "x",
            "revision": 3,
        }
        monkeypatch.setattr(
            operations, "report", AsyncMock(return_value={"items": [row]})
        )
        monkeypatch.setattr(wallet, "review", decision)
        monkeypatch.setattr(wallet, "discrepancy", discrepancy)

        async def show(cmd: str = "", input_text: str = "") -> View:
            msg = c.update(input_text).message if input_text else None
            return await finance.render(
                c.worker.shop,
                c.bot,
                OWNER,
                d,
                c.store.snap,
                cmd,
                msg,
                c.worker.customer.data_key,
            )

        await show("photo")
        if amount:
            await show(input_text=str(amount))
            await show(input_text="ABC12345")
        v = await show(input_text="checked")
        assert "ABC12345" not in d.model_dump_json()
        decision.assert_not_awaited()
        discrepancy.assert_not_awaited()
        final = (
            "f_match"
            if amount == 150
            else "f_final_reject"
            if code == "r"
            else "f_confirm"
        )
        assert v.accepts(final)
        await show(final)
        fn = decision if amount == 150 or code == "r" else discrepancy
        fn.assert_awaited_once()
        assert fn.await_args and fn.await_args.args == (c.store, OWNER, 42, key)
        assert fn.await_args.kwargs["revision"] == 3 and fn.await_args.kwargs[
            "bank_amount"
        ] == (amount or None)
        assert fn.await_args.kwargs["resolved"] == (code in {"x", "r"})
        if amount == 170:
            decision.assert_not_awaited()
        assert not d.finance_data

    asyncio.run(scenario())


def _enable_gateway(c: ChatApp) -> AsyncMock:
    c.store.policy = Policy(
        2, Rules(methods=(Method.GATEWAY,), minimum=1, maximum=500_000_000)
    )
    service = AsyncMock(spec=BezanCard)
    service.mode.return_value = "sandbox"
    c.worker.customer.gateway = service
    return service


def test_gateway_from_topup_to_link_history_and_status(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def scenario() -> None:
        c = ChatApp()
        c.store.verified = True
        service = _enable_gateway(c)
        original = Customers.action
        locked = False

        @asynccontextmanager
        async def action(self: Customers, uid: int) -> AsyncIterator[CustomerAction]:
            nonlocal locked
            async with original(self, uid) as a:
                locked = True
                yield a
                locked = False

        async def call(key: UUID) -> wallet.State:
            assert not locked
            return wallet.State.UNKNOWN

        async def statement(
            a: CustomerAction, *, sandbox: bool = False
        ) -> wallet.Statement:
            return wallet.Statement(0, 0, 0, 0, 250_000 if sandbox else 0)

        monkeypatch.setattr(Customers, "action", action)
        monkeypatch.setattr(wallet, "statement", statement)
        await c.say(BUTTONS["topup"].label)
        assert "gateway" in c.actions() and "card" not in c.actions()
        await c.clicks("gateway")
        assert "۱٬۰۰۰" in (c.bot.edits[-1].text or "")
        await c.say("۹۹۹")
        assert c.dialog.page == "amount" and not c.dialog.deposit
        await c.say("۲۲۰٬۰۰۰")
        await c.clicks("edit_amount")
        await c.say("۲۰۰٬۰۰۰")
        key = c.dialog.deposit
        assert key and c.dialog.amount == 200000
        assert "۵۰٬۰۰۰" in (c.bot.edits[-1].text or "")
        assert set(c.actions()) == {"gw_create", "edit_amount", "cancel"}
        service.reserve.assert_not_awaited()
        record = wallet.Deposit(
            key,
            OWNER,
            Method.GATEWAY,
            200000,
            wallet.State.UNKNOWN,
            datetime.now(UTC),
            None,
            sandbox=True,
        )
        url = "https://bezanbecard.com/checkout/demo"
        payment = Payment(url, 2000127, 200000, "requires_payment", 0, 2000127)
        lookup = AsyncMock(return_value=record)
        monkeypatch.setattr(wallet, "get_deposit", lookup)
        monkeypatch.setattr(
            wallet, "history", AsyncMock(return_value=([record], False))
        )
        service.payment.return_value = payment
        service.dispatch.side_effect = service.reconcile.side_effect = call
        first, replay = c.tap("gw_create"), c.tap("gw_create")
        await c.feed(first)
        await c.feed(replay)
        service.reserve.assert_awaited_once()
        assert service.reserve.await_args.args[1:] == (key, 200000)
        service.dispatch.assert_awaited_once_with(key)
        assert set(c.actions()) == {"gw_check", "gw_history"}
        assert url not in str(c.cache.data)
        assert c.bot.inline
        assert c.bot.inline.inline_keyboard[0][0].url == url
        text = c.bot.edits[-1].text or ""
        assert "۲٬۰۰۰٬۱۲۷ ریال" in text and "۲۰۰٬۰۰۰ تومان" in text
        rich_page = c.bot.rich_edits[-1].rich_message
        assert (
            rich_page
            and rich_page.blocks
            and any(isinstance(b, InputRichBlockDetails) for b in rich_page.blocks)
        )
        assert url in rich_page.model_dump_json()
        await c.clicks("gw_history")
        assert "آزمایشی" in (c.bot.edits[-1].text or "")
        c.restart()
        c.worker.customer.gateway = service
        await c.clicks("h." + key.hex)
        lookup.return_value = replace(record, state=wallet.State.SETTLED)
        service.payment.return_value = replace(
            payment, status="succeeded", received_rial=2000127, remaining_rial=0
        )
        await c.clicks("gw_check")
        service.reconcile.assert_awaited_once_with(key)
        assert "موجودی واقعی" in (c.bot.edits[-1].text or "")
        assert set(c.actions()) == {"gw_history"}
        service.dispatch.assert_awaited_once()

    asyncio.run(scenario())


def test_gateway_permission_disable_and_pending_recovery() -> None:
    async def scenario() -> None:
        for actor in (CUSTOMER_ID, MANAGER, OWNER):
            c = ChatApp(actor)
            c.store.verified = actor != OWNER
            service = _enable_gateway(c)
            await c.say(BUTTONS["topup"].label)
            assert "gateway" not in c.actions()
            service.reserve.assert_not_awaited()
        c = ChatApp()
        c.store.verified = True
        service = _enable_gateway(c)
        await c.say(BUTTONS["topup"].label)
        await c.clicks("gateway")
        await c.say("۲۰۰۰۰۰")
        service.mode.return_value = None
        await c.clicks("gw_create")
        service.reserve.assert_not_awaited()
        assert set(c.actions()) == {"gw_back"}
        await c.clicks("gw_back")
        assert "gateway" not in c.actions()
        service.mode.return_value = "sandbox"
        await c.say(BUTTONS["topup"].label)
        await c.clicks("gateway")
        await c.say("۲۰۰۰۰۰")
        c.store.policy = replace(c.store.policy, revision=3)
        await c.clicks("gw_create")
        service.reserve.assert_not_awaited()
        assert c.dialog.page == "topup"
        key = uuid4()
        c.store.pending = [
            wallet.Deposit(
                key,
                OWNER,
                Method.GATEWAY,
                100000,
                wallet.State.UNKNOWN,
                datetime.now(UTC),
                None,
                sandbox=True,
            )
        ]
        service.payment.return_value = None
        await c.clicks("gateway")
        assert c.dialog.deposit == key and set(c.actions()) == {
            "gw_check",
            "gw_history",
        }
        service.dispatch.assert_not_awaited()
        c.store.joined = False
        await c.clicks("gw_check")
        assert c.dialog.page == "join"
        service.reconcile.assert_not_awaited()

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "status,expected",
    [
        ("processing", "در حال بررسی پرداخت"),
        ("partially_paid", "۵۰۰٬۱۲۷ ریال"),
        ("overpaid", "۱۰۰٬۰۰۰ ریال"),
        ("late", "دیرتر"),
        ("expired", "تموم شد"),
        ("canceled", "لغو کرد"),
        ("requires_review", "نیاز به بررسی"),
        ("duplicate_transfer", "مغایرت"),
        ("mismatch", "مغایرت"),
        ("unknown", "مشخص نیست"),
        ("succeeded", "مشخص نیست"),
    ],
)
def test_gateway_never_reissues_link_or_credits_ambiguous_payments(
    status: str, expected: str
) -> None:
    r = wallet.Deposit(
        uuid4(),
        OWNER,
        Method.GATEWAY,
        200000,
        wallet.State.UNKNOWN,
        datetime.now(UTC),
        None,
        sandbox=True,
    )
    p = Payment(
        "https://bezanbecard.com/checkout/test",
        2000127,
        r.amount,
        status,
        2100127 if status == "overpaid" else 1500000,
        500127,
    )
    v = checkout.payment(Appearance(), r, p)
    assert expected in v.plain and expected in rich(v, "nonce").model_dump_json()
    assert not any(item.url for row in v.keys for item in row)
    assert v.accepts("gw_check") and v.accepts("gw_history")
    assert not v.accepts("cancel_invoice") and "شارژ شد" not in v.plain


def test_gateway_catalog_preserves_existing_layout_and_premium_text() -> None:
    old = Appearance().model_dump()
    for k in list(old["buttons"]):
        if k.startswith(("gw_", "label_gw_", "label_notice_gateway_test")):
            old["buttons"].pop(k)
    for k in list(old["messages"]):
        if k.startswith("gw_") or k == "notice_gateway_test":
            old["messages"].pop(k)
    b = old["buttons"]["gateway"]
    b.update(title="روش پرداخت من", row=11, custom_emoji_id="100")
    old["buttons"]["pay_gateway"]["title"] = "پرداخت در درگاه"
    app = Appearance.model_validate(old)
    assert app.buttons["gateway"].model_dump() == b
    assert app.buttons["pay_gateway"].title == BUTTONS["pay_gateway"].title
    assert app.buttons["gw_create"].row != 11
    app.messages["gw_new"] = Template(
        html='<tg-emoji emoji-id="1234">⭐</tg-emoji> تست', plain="⭐ تست"
    )
    r = wallet.Deposit(
        uuid4(),
        OWNER,
        Method.GATEWAY,
        200000,
        wallet.State.UNKNOWN,
        datetime.now(UTC),
        None,
        sandbox=True,
    )
    p = Payment(
        "https://bezanbecard.com/checkout/test",
        2000127,
        200000,
        "requires_payment",
        0,
        2000127,
    )
    v = checkout.payment(app, r, p)
    assert (
        "⭐ تست" in v.plain
        and '"custom_emoji_id":"1234"' in rich(v, "n").model_dump_json()
    )
    assert checkout.limits(Rules(minimum=1, maximum=10**10)) == (1000, 200_000_000)


def test_live_checkout_cannot_switch_mode_after_preview() -> None:
    async def scenario() -> None:
        c = ChatApp(CUSTOMER_ID)
        c.store.verified = True
        service = _enable_gateway(c)
        service.mode.return_value = "production"
        await c.say(BUTTONS["topup"].label)
        assert "gateway" not in c.actions()
        await c.clicks("gw_production")
        await c.say("200000")
        assert c.dialog.live_checkout and c.dialog.amount == 200_000
        service.mode.return_value = "sandbox"
        await c.clicks("gw_create")
        service.reserve.assert_not_awaited()
        assert set(c.actions()) == {"gw_back"}

    asyncio.run(scenario())


def test_trial_account_is_labeled_and_cannot_pay_live() -> None:
    async def scenario() -> None:
        c = ChatApp()
        c.store.trial = True
        service = _enable_gateway(c)
        service.mode.return_value = "production"
        await c.say(BUTTONS["account"].label)
        page = c.bot.sent[-1].text or ""
        assert "آزمایشی" in page and "۶۵۰٬۰۰۰" in page
        assert "verify_phone" not in c.actions()
        await c.say(BUTTONS["topup"].label)
        assert "gw_production" not in c.actions()
        service.reserve.assert_not_awaited()
        service.mode.return_value = "sandbox"
        await c.say(BUTTONS["topup"].label)
        assert "gateway" in c.actions()

    asyncio.run(scenario())


def test_mixed_direction_and_raw_copy_entities() -> None:
    from aiogram.types import RichTextCode

    from app.bot.formatting import code_entities, plain_text, rtl_prose
    from app.bot.payment_views import table
    from app.bot.views import View

    v = View("💎 TON آزمایشی")
    v.plain = v.text
    app = Appearance()
    note = "a💎<raw>&۱۲"
    table(v, app, ("acct_uid", "10245"), ("acct_level", "آزمایشی"), ("ton_memo", note))
    page = rich(v, "t")
    assert page.is_rtl and page.blocks
    grid = next(
        block for block in page.blocks if isinstance(block, InputRichBlockTable)
    )
    label, value = grid.cells[0]
    assert label.text == "شناسه کاربری" and label.align == "right"
    assert value.align == "left" and isinstance(value.text, RichTextCode)
    assert value.text.text == "10245" and label.valign == value.valign == "middle"
    raw = rtl_prose(v.plain)
    assert raw.startswith("\u200f") and note in raw
    assert [x.extract_from(raw) for x in code_entities(v.text, raw)] == ["10245", note]
    card = "0123456789012345"
    html = (
        "💳 شماره کارت\n"
        + app.messages["pay_copy"].render("", "", card_number=card).html
    )
    simple = plain_text(html)
    assert code_entities(html, simple)[0].extract_from(simple) == card
    repeated = "💎 12:00\n<code>12</code>"
    assert code_entities(repeated, plain_text(repeated))[0].offset == 9


def test_home_uses_verified_ledger_and_escapes_names(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def scenario() -> None:
        c = ChatApp(CUSTOMER_ID)
        c.store.verified = True
        c.user = c.user.model_copy(update={"first_name": "\u202e<A>&\n{shop_name}"})
        statement = AsyncMock(return_value=wallet.Statement(35600, 35600, 35600, 0, 0))
        monkeypatch.setattr(wallet, "statement", statement)
        await c.say("/start")
        statement.assert_awaited_once()
        assert statement.await_args and statement.await_args.kwargs["sandbox"] is False
        msg = c.bot.rich_sent[-1].rich_message
        assert msg and msg.is_rtl and msg.blocks
        table = next(b for b in msg.blocks if isinstance(b, InputRichBlockTable))
        assert [row[0].text for row in table.cells] == ["موجودی کیف پول", "وضعیت حساب"]
        assert all(l.align == "right" and r.align == "left" for l, r in table.cells)
        text = c.bot.sent[-1].text
        assert "\u202e" not in text and "<A>& {shop_name}" in text
        assert "۳۵٬۶۰۰ تومان" in text and "سطح اول" in text and "خرید کنی" not in text
        assert "<A>& {shop_name}" in msg.model_dump_json()
        c.user = c.user.model_copy(update={"first_name": "  \u200c\u200f "})
        statement.return_value = wallet.Statement(35600, 0, 0, 0, 0)
        await c.say("/start")
        text = c.bot.sent[-1].text
        assert "سلام دوست عزیز" in text and "موجودی در حال بررسیه" in text
        assert "۳۵٬۶۰۰" not in text and "۰ تومان" not in text
        c.store.joined = False
        await c.say("/start")
        assert c.dialog.page == "join" and statement.await_count == 2

    asyncio.run(scenario())


def test_trial_greeting_respects_service_flags_and_hidden_routes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.ton_runtime import TonRuntime
    from app.ton_settings import Versioned, trial_defaults

    async def scenario() -> None:
        c = ChatApp()
        c.store.trial = True
        monkeypatch.setattr(c.store, "trial_owner_id", OWNER, raising=False)
        c.worker.customer.ton = cast(TonRuntime, object())
        config = trial_defaults().model_copy(
            update={"sale_enabled": True, "deposit_enabled": True}
        )
        settings = AsyncMock(return_value=Versioned(1, config))
        monkeypatch.setattr("app.bot.customer.load_settings", settings)
        statement = AsyncMock(return_value=wallet.Statement(1234, 1234, 1234, 0, 0))
        monkeypatch.setattr(wallet, "statement", statement)
        await c.say("/start")
        text = c.bot.sent[-1].text
        assert statement.await_args and statement.await_args.kwargs["sandbox"] is True
        assert (
            "سلام سارا عزیز، خوش اومدی!" in text
            and "به هما، فروشگاه خدمات تلگرام" in text
        )
        assert "۱٬۲۳۴ تومان" in text and "سطح اول · آزمایشی" in text
        assert "پول واقعی نفرست" in text and "خرید کنی" in text
        settings.return_value = Versioned(
            2, config.model_copy(update={"sale_enabled": False})
        )
        await c.say("/start")
        assert "خرید کنی" not in c.bot.sent[-1].text
        settings.return_value = Versioned(3, config)
        c.store.snap.appearance.buttons["topup"].visible = False
        await c.say("/start")
        assert "خرید کنی" not in c.bot.sent[-1].text

    asyncio.run(scenario())


def test_editor_only_duplicates_removed() -> None:
    async def scenario() -> None:
        c = ChatApp()
        await c.edit()
        await c.clicks("reset")
        assert "cancel" in c.actions() and "back" not in c.actions()
        await c.clicks("cancel", "icon")
        assert "cancel" in c.actions() and "back" not in c.actions()
        await c.say("🍀")
        assert {"cancel", "back"} <= c.actions().keys()
        await c.clicks("back")
        assert c.dialog.page == "icon"
        await c.clicks("cancel")
        assert c.dialog.page == "button"

    asyncio.run(scenario())
