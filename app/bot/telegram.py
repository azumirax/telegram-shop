"""Telegram transport. A keyboard anchor and at most one active inline page per chat."""

import asyncio
import re
from contextlib import suppress
from html import unescape

from aiogram import Bot
from aiogram.exceptions import (
    TelegramAPIError,
    TelegramBadRequest,
    TelegramNotFound,
    TelegramRetryAfter,
)
from aiogram.types import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    LinkPreviewOptions,
    ReplyKeyboardMarkup,
)

from app.appearance import Appearance
from app.bot.dialog import Dialog, keyboard
from app.bot.views import View


def reply(
    app: Appearance, manager: bool, simple: bool, *, editor: bool = False
) -> ReplyKeyboardMarkup:
    buttons = []
    for row in keyboard(app, manager, editor=editor):
        line = []
        # Telegram wire arrays run left-to-right. Domain position 1 is the right edge.
        for key in reversed(row):
            b = app.buttons[key]
            icon = None if simple else b.custom_emoji_id or None
            line.append(
                KeyboardButton(
                    text=b.title if icon else b.label,
                    icon_custom_emoji_id=icon,
                    style=None if simple or b.color == "default" else b.color,
                )
            )
        buttons.append(line)
    return ReplyKeyboardMarkup(
        keyboard=buttons, is_persistent=True, resize_keyboard=True
    )


def inline(view: View, nonce: str, simple: bool) -> InlineKeyboardMarkup:
    lines = [
        [
            InlineKeyboardButton(
                text=(item.fallback or item.title) if simple else item.title,
                callback_data=None if item.url else nonce + ":" + item.action,
                url=item.url or None,
                style=None if simple or item.color == "default" else item.color,
                icon_custom_emoji_id=None if simple else item.custom or None,
            )
            for item in reversed(row)
        ]
        for row in view.keys
    ]
    return InlineKeyboardMarkup(inline_keyboard=lines)


async def display(
    bot: Bot,
    actor: int,
    view: View,
    d: Dialog,
    *,
    anchor: Appearance | None = None,
    manager: bool = False,
    editor: bool = False,
) -> int:
    """Retry only explicit rejections. Timeouts and unknown results propagate."""
    message = d.active if anchor is None else 0
    simple = False
    delayed = False
    while True:
        text = (
            (view.plain or unescape(re.sub("<[^>]+>", "", view.text)))
            if simple
            else view.text
        )
        markup = inline(view, d.nonce, simple)
        mode = None if simple else "HTML"
        options = LinkPreviewOptions(is_disabled=True)
        try:
            if message:
                await bot.edit_message_text(
                    text,
                    chat_id=actor,
                    message_id=message,
                    parse_mode=mode,
                    reply_markup=markup,
                    link_preview_options=options,
                )
                return message
            sent = await bot.send_message(
                actor,
                text,
                parse_mode=mode,
                reply_markup=markup
                if anchor is None
                else reply(anchor, manager, simple, editor=editor),
                link_preview_options=options,
            )
            return sent.message_id
        except TelegramRetryAfter as err:
            if delayed or err.retry_after > 5:
                raise
            delayed = True
            await asyncio.sleep(err.retry_after)
        except (TelegramBadRequest, TelegramNotFound) as err:
            reason = err.message.lower()
            if message and "message is not modified" in reason:
                return message
            if message and any(
                fragment in reason
                for fragment in (
                    "message to edit not found",
                    "message can't be edited",
                    "message_id_invalid",
                )
            ):
                message = 0
            elif not simple and any(
                fragment in reason
                for fragment in (
                    "parse entities",
                    "custom emoji",
                    "custom_emoji",
                    "customemoji",
                    "button_style",
                    "button_icon_invalid",
                    "button style",
                    "emoji_invalid",
                    "unsupported start tag",
                )
            ):
                simple = True
            else:
                raise


async def remove(
    bot: Bot, actor: int, message: int, *, inline_menu: bool = False
) -> None:
    if not message:
        return
    try:
        await bot.delete_message(actor, message)
    except TelegramBadRequest as error:
        if inline_menu and "not found" not in error.message.lower():
            # A rejected deletion can still leave an editable inline menu.
            with suppress(TelegramAPIError, OSError):
                await bot.edit_message_reply_markup(chat_id=actor, message_id=message)
    except (TelegramAPIError, OSError):
        # Cleanup is best effort. Never resend a page after a cleanup failure.
        return
