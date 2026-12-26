import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram import Bot
from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import SendRichMessage
from aiogram.types import (
    InlineKeyboardMarkup,
    InputRichBlockButtons,
    InputRichBlockParagraph,
    InputRichMessage,
    ReplyKeyboardMarkup,
    ReplyKeyboardRemove,
    RichTextCustomEmoji,
)

from app.appearance import Appearance
from app.bot.dialog import Dialog
from app.bot.telegram import display
from app.bot.views import Option, View, choice


def _bot() -> AsyncMock:
    bot = AsyncMock(spec=Bot)
    bot.send_rich_message.return_value = SimpleNamespace(message_id=7)
    bot.send_message.return_value = SimpleNamespace(message_id=8)
    return bot


def _error(reason: str) -> TelegramBadRequest:
    return TelegramBadRequest(
        method=SendRichMessage(chat_id=1, rich_message=InputRichMessage(html="test")),
        message=reason,
    )


def _gate() -> View:
    check = Appearance().buttons["check_join"]
    check.emoji = "🔍"
    check.custom_emoji_id = "123"
    return View(
        "<b>عضویت</b>",
        [
            [
                choice(check, "verify"),
                Option("join", "کانال", url="https://t.me/example"),
            ]
        ],
        "عضویت",
        blocks=[InputRichBlockParagraph(text="عضویت")],
        hide_keyboard=True,
    )


def test_native_rtl_message_has_live_actions_and_removes_keyboard() -> None:
    bot, gate = _bot(), _gate()
    assert asyncio.run(display(bot, 1, gate, Dialog(nonce="a"))) == 7
    sent = bot.send_rich_message.await_args
    assert isinstance(sent.kwargs["reply_markup"], ReplyKeyboardRemove)
    page: InputRichMessage = sent.args[1]
    assert page.is_rtl and page.skip_entity_detection
    assert page.blocks and len(page.blocks) == 2
    assert gate.blocks and len(gate.blocks) == 1
    actions = page.blocks[1]
    assert isinstance(actions, InputRichBlockButtons)
    link, check = actions.buttons
    assert link.url == "https://t.me/example" and link.callback_data is None
    assert check.callback_data == "a:verify" and check.style == "primary"
    assert isinstance(check.text, list)
    icon = check.text[0]
    assert isinstance(icon, RichTextCustomEmoji)
    assert icon.custom_emoji_id == "123" and icon.alternative_text == "🔍"
    assert asyncio.run(display(bot, 1, gate, Dialog(nonce="b", active=7))) == 7
    edit = bot.edit_message_text.await_args.kwargs
    assert edit["message_id"] == 7 and "text" not in edit
    assert edit["rich_message"].blocks[-1].buttons[1].callback_data == "b:verify"
    bot.send_rich_message.assert_awaited_once()
    bot.send_message.assert_not_awaited()


def test_legacy_fallback_keeps_actions_on_one_message() -> None:
    bot = _bot()
    bot.send_rich_message.side_effect = _error(
        "Bad Request: rich messages are not supported"
    )
    assert asyncio.run(display(bot, 1, _gate(), Dialog(nonce="abc"))) == 8
    bot.send_rich_message.assert_awaited_once()
    bot.send_message.assert_awaited_once()
    sent = bot.send_message.await_args
    assert sent.args[1] == "عضویت" and sent.kwargs["parse_mode"] is None
    assert isinstance(sent.kwargs["reply_markup"], ReplyKeyboardRemove)
    edit = bot.edit_message_reply_markup.await_args.kwargs
    assert edit["message_id"] == 8
    markup = edit["reply_markup"]
    assert isinstance(markup, InlineKeyboardMarkup)
    check = markup.inline_keyboard[0][1]
    assert check.text == "🔍 بررسی عضویت" and check.callback_data == "abc:verify"
    assert not check.style and not check.icon_custom_emoji_id


@pytest.mark.parametrize(
    "error",
    [TimeoutError(), _error("chat not found"), _error("rich message access denied")],
)
def test_no_resend_on_unknown_or_unrelated_error(error: Exception) -> None:
    bot = _bot()
    bot.send_rich_message.side_effect = error
    with pytest.raises(type(error)):
        asyncio.run(display(bot, 1, _gate(), Dialog(nonce="abc")))
    bot.send_rich_message.assert_awaited_once()
    bot.send_message.assert_not_awaited()


def test_contact_replaces_keyboard_with_request_and_configured_cancel() -> None:
    app, bot = Appearance(), _bot()
    app.buttons["cancel"].title = "لغو"
    view = View("ارسال شماره", contact=True)
    assert asyncio.run(display(bot, 1, view, Dialog(active=7), anchor=app)) == 7
    keyboard = bot.send_rich_message.await_args.kwargs["reply_markup"]
    assert isinstance(keyboard, ReplyKeyboardMarkup) and keyboard.one_time_keyboard
    (request,), (cancel,) = keyboard.keyboard
    assert request.request_contact and request.style == "primary"
    assert request.text == "📱 ارسال شماره من"
    assert cancel.text == "لغو" and not cancel.request_contact
    bot.edit_message_text.assert_not_awaited()


def test_private_decisions_and_pledge_support_premium_emoji_and_redaction() -> None:
    from app.access import AccessPolicy
    from app.appearance import Message
    from app.bot.verification import Book, decision_view
    from app.rules import Rules
    from app.shop import Snapshot

    app = Appearance()
    snap = Snapshot(1, AccessPolicy(1, None), "هما", app, "مالک", "مدیر")
    rules = Rules(full_limit=950000)
    app.messages["kyc_pledge_text"] = Message(
        html='<tg-emoji emoji-id="999">⭐</tg-emoji> تعهد {shop_name}',
        plain="⭐ تعهد {shop_name}",
    )
    app.messages["kyc_pledge"] = Message(html="متن من", plain="متن من")
    view = Book(snap, rules).form("pledge")
    assert view.blocks and '"custom_emoji_id":"999"' in "".join(
        b.model_dump_json() for b in view.blocks
    )
    assert "⭐ تعهد هما" in view.plain
    assert "کد ملی" in view.plain and "CVV2" in view.plain and "عکس‌دار" in view.plain
    app.messages["kyc_approved"] = Message(
        html='<tg-emoji emoji-id="888">✅</tg-emoji> تایید شد\n{full_limit}',
        plain="✅ تایید شد\n{full_limit}",
    )
    result = decision_view(snap, rules, "approved")
    assert (
        result.blocks
        and '"custom_emoji_id":"888"' in result.blocks[0].model_dump_json()
    )
    assert "۹۵۰٬۰۰۰" in result.plain
    fix = decision_view(snap, rules, "correction", "<b>نمونه</b>", "pan")
    assert "&lt;b&gt;" in fix.text and "شماره کارت" in fix.plain and not fix.keys
    with pytest.raises(ValueError):
        decision_view(snap, rules, "draft")


def test_button_style_rejection_retains_code_and_drops_all_colors() -> None:
    from app.bot.telegram import inline

    app = Appearance()
    v = View(
        "💎 شناسه <code>ABC123</code>",
        [[choice(app.buttons["back"], "back"), choice(app.buttons["f_reject"], "r")]],
    )
    reject, back = inline(v, "n", True).inline_keyboard[0]
    assert reject.style is None and back.style == "danger"
    bot = _bot()
    bot.send_rich_message.side_effect = _error("BUTTON_STYLE_INVALID")
    assert asyncio.run(display(bot, 1, v, Dialog(nonce="n"))) == 8
    kwargs = bot.send_message.await_args.kwargs
    assert all(b.style is None for b in kwargs["reply_markup"].inline_keyboard[0])
    assert (
        kwargs["entities"][0].extract_from(bot.send_message.await_args.args[1])
        == "ABC123"
    )
    assert kwargs["reply_markup"].inline_keyboard[0][1].callback_data == "n:back"
