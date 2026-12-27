"""Telegram transport. A keyboard anchor and at most one active inline page per chat."""

import asyncio
from contextlib import suppress

from aiogram import Bot
from aiogram.exceptions import (
    TelegramAPIError,
    TelegramBadRequest,
    TelegramNotFound,
    TelegramRetryAfter,
)
from aiogram.types import (
    CallbackQuery,
    CopyTextButton,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputRichBlockButtons,
    InputRichBlockParagraph,
    InputRichMessage,
    KeyboardButton,
    LinkPreviewOptions,
    Message,
    ReplyKeyboardMarkup,
    ReplyKeyboardRemove,
    RichBlockButtons,
    RichMessageButton,
    RichTextCustomEmoji,
    RichTextUnion,
)

from app.appearance import Appearance, Button
from app.bot.dialog import Dialog, keyboard
from app.bot.formatting import code_entities, plain_text, rich_text, rtl_prose
from app.bot.views import Option, View


def _key(
    b: Button, simple: bool, *, contact: bool = False, no_styles: bool = False
) -> KeyboardButton:
    icon = None if simple else b.custom_emoji_id or None
    return KeyboardButton(
        text=b.title if icon else b.label,
        icon_custom_emoji_id=icon,
        style=None
        if no_styles or b.color == "default" or (simple and b.color != "danger")
        else b.color,
        request_contact=True if contact else None,
    )


def reply(
    app: Appearance,
    manager: bool,
    simple: bool,
    *,
    editor: bool = False,
    no_styles: bool = False,
) -> ReplyKeyboardMarkup:
    # Telegram wire arrays run left-to-right. Domain position 1 is the right edge.
    buttons = [
        [_key(app.buttons[key], simple, no_styles=no_styles) for key in reversed(row)]
        for row in keyboard(app, manager, editor=editor)
    ]
    return ReplyKeyboardMarkup(
        keyboard=buttons, is_persistent=True, resize_keyboard=True
    )


def _contact(
    app: Appearance, simple: bool
) -> ReplyKeyboardMarkup | ReplyKeyboardRemove:
    keys = [
        [
            _key(
                app.buttons[key],
                simple,
                contact=key == "send_contact",
                no_styles=simple,
            )
        ]
        for key in ("send_contact", "cancel")
        if app.buttons[key].visible
    ]
    if not keys:
        return ReplyKeyboardRemove()
    return ReplyKeyboardMarkup(
        keyboard=keys, resize_keyboard=True, one_time_keyboard=True
    )


def inline(
    view: View, nonce: str, simple: bool, *, no_styles: bool = False
) -> InlineKeyboardMarkup:
    lines = [
        [
            InlineKeyboardButton(
                text=(item.fallback or item.title) if simple else item.title,
                callback_data=None
                if item.url or item.copy_value
                else nonce + ":" + item.action,
                copy_text=CopyTextButton(text=item.copy_value)
                if item.copy_value
                else None,
                url=item.url or None,
                style=None
                if no_styles
                or item.color == "default"
                or (simple and not item.is_back and item.action != "ton_cancel")
                else item.color,
                icon_custom_emoji_id=None if simple else item.custom or None,
            )
            for item in reversed(row)
        ]
        for row in view.keys
    ]
    return InlineKeyboardMarkup(inline_keyboard=lines)


def _rich_button(item: Option, nonce: str) -> RichMessageButton:
    title: RichTextUnion = item.title
    if item.custom:
        title = [
            RichTextCustomEmoji(
                custom_emoji_id=item.custom,
                alternative_text=item.fallback.removesuffix(item.title).strip(),
            ),
            " " + item.title,
        ]
    return RichMessageButton(
        text=title,
        callback_data=None
        if item.url or item.copy_value
        else nonce + ":" + item.action,
        copy_text=CopyTextButton(text=item.copy_value) if item.copy_value else None,
        url=item.url or None,
        style=None if item.color == "default" else item.color,
    )


def rich(view: View, nonce: str) -> InputRichMessage:
    blocks = list(view.blocks or [])
    for row in view.keys:
        if row:
            blocks.append(
                InputRichBlockButtons(
                    buttons=[_rich_button(item, nonce) for item in reversed(row)],
                    align="center",
                )
            )
    return InputRichMessage(blocks=blocks, is_rtl=True, skip_entity_detection=True)


def deposit_progress(query: CallbackQuery, app: Appearance) -> InputRichMessage | None:
    """One completed step (accepted), one outstanding read. Only touch the Rich button."""
    msg = query.message
    if not isinstance(msg, Message) or not msg.rich_message or not query.data:
        return None
    if query.data.partition(":")[2] != "ton_check_deposit":
        return None
    source = msg.rich_message
    for i, block in enumerate(source.blocks):
        if not isinstance(block, RichBlockButtons) or not any(
            b.callback_data == query.data for b in block.buttons
        ):
            continue
        # A callback during recovery may already contain this indicator.
        page = InputRichMessage.model_validate(
            {
                "blocks": [
                    b.model_dump(mode="json", exclude_none=True) for b in source.blocks
                ],
                "is_rtl": True,
                "skip_entity_detection": True,
            }
        )
        if not page.blocks:
            return None
        bar = "\n\u2066━━━━━ ─────\u2069"
        if any(
            isinstance(part, InputRichBlockParagraph)
            and isinstance(part.text, list)
            and bar in part.text
            for part in page.blocks
        ):
            return None
        page.blocks.insert(
            i + 1,
            InputRichBlockParagraph(
                text=[rich_text(app.messages["ton_progress"].html), bar]
            ),
        )
        return page
    return None


def same_channel_buttons(query: CallbackQuery, view: View) -> bool:
    """Compare the visible links, including prompts sent before the upgrade."""
    msg = query.message
    if not isinstance(msg, Message):
        return False
    options = [item for row in view.keys for item in row if item.url]
    if msg.rich_message:
        # Ignore aiogram's private bot binding on incoming custom emoji.
        def link(button: RichMessageButton) -> str:
            return button.model_dump_json(include={"url", "text"})

        shown = [
            link(button)
            for block in msg.rich_message.blocks
            if isinstance(block, RichBlockButtons)
            for button in block.buttons
            if button.url
        ]
        return shown == [link(_rich_button(item, "")) for item in options]
    if msg.reply_markup:
        links = [
            button
            for row in msg.reply_markup.inline_keyboard
            for button in row
            if button.url
        ]
        return len(links) == len(options) and all(
            button.url == item.url and button.text in {item.title, item.fallback}
            for button, item in zip(links, options, strict=True)
        )
    # Some callback messages omit the keyboard. No evidence of a changed menu.
    return True


def _unsupported(reason: str, *, using_rich: bool) -> bool:
    if using_rich:
        normalized = reason.replace("_", " ")
        feature = (
            "rich message",
            "rich text",
            "rich block",
            "richmessage",
            "richtext",
            "richblock",
        )
        unsupported = (
            "not supported",
            "unsupported",
            "invalid",
            "can't parse",
            "cannot parse",
            "not found",
        )
        if (
            reason == "not found"
            or "message text is empty" in reason
            or (
                any(name in normalized for name in feature)
                and any(error in normalized for error in unsupported)
            )
        ):
            return True
    return any(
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
    )


async def display(
    bot: Bot,
    actor: int,
    view: View,
    d: Dialog,
    *,
    anchor: Appearance | None = None,
    manager: bool = False,
    editor: bool = False,
    retry_delay: bool = True,
    edit_only: bool = False,
) -> int:
    """Retry only explicit rejections. Timeouts and unknown results propagate."""
    message = d.active if anchor is None else 0
    simple = False
    delayed = False
    no_styles = False
    while True:
        using_rich = view.blocks is not None and not simple
        text = rtl_prose(view.plain or plain_text(view.text)) if simple else view.text
        entities = code_entities(view.text, text) if simple else []
        markup: ReplyKeyboardMarkup | ReplyKeyboardRemove | InlineKeyboardMarkup | None
        if view.hide_keyboard:
            markup = ReplyKeyboardRemove()
        elif view.contact:
            if anchor is None:
                raise ValueError("Contact requests need an appearance")
            markup = _contact(anchor, simple)
        elif anchor is not None:
            markup = reply(anchor, manager, simple, editor=editor, no_styles=no_styles)
        else:
            markup = (
                None
                if using_rich
                else inline(view, d.nonce, simple, no_styles=no_styles)
            )
        mode = None if simple else "HTML"
        options = LinkPreviewOptions(is_disabled=True)
        try:
            if using_rich:
                page = rich(view, d.nonce)
                if message:
                    await bot.edit_message_text(
                        chat_id=actor,
                        message_id=message,
                        rich_message=page,
                        parse_mode=None,
                    )
                    return message
                sent = await bot.send_rich_message(actor, page, reply_markup=markup)
                return sent.message_id
            if message:
                await bot.edit_message_text(
                    text,
                    chat_id=actor,
                    message_id=message,
                    parse_mode=mode,
                    entities=entities or None,
                    reply_markup=markup
                    if isinstance(markup, InlineKeyboardMarkup)
                    else inline(view, d.nonce, simple, no_styles=no_styles),
                    link_preview_options=options,
                )
                return message
            sent = await bot.send_message(
                actor,
                text,
                parse_mode=mode,
                entities=entities or None,
                reply_markup=markup,
                link_preview_options=options,
            )
            break
        except TelegramRetryAfter as err:
            if not retry_delay or delayed or err.retry_after > 5:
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
                if edit_only:
                    raise
                message = 0
            elif not no_styles and "button style" in reason.replace("_", " "):
                simple = no_styles = True
            elif not simple and _unsupported(reason, using_rich=using_rich):
                simple = True
            else:
                raise

    # Legacy clients accept only one markup per send. Remove or restore the
    # keyboard first, then attach inline actions to that same message.
    if (view.hide_keyboard or anchor is not None) and view.keys:
        await bot.edit_message_reply_markup(
            chat_id=actor,
            message_id=sent.message_id,
            reply_markup=inline(view, d.nonce, simple, no_styles=no_styles),
        )
    return sent.message_id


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
