"""Shared rendering for financial menus, review messages and delivery."""

import re
from dataclasses import replace
from html import escape

from aiogram.types import (
    InputRichBlockDetails,
    InputRichBlockFooter,
    InputRichBlockParagraph,
    InputRichBlockSectionHeading,
    InputRichBlockTable,
    RichBlockTableCell,
    RichTextBold,
    RichTextCode,
)

from app.appearance import MESSAGES, Appearance, Message
from app.bot.views import View, choice, rich_text

DIGITS = str.maketrans("0123456789,", "۰۱۲۳۴۵۶۷۸۹٬")


def parse_amount(value: str) -> int:
    value = value.strip().translate(
        str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩٬", "01234567890123456789,")
    )
    if not re.fullmatch(r"(?:[0-9]{1,16}|[0-9]{1,3}(?:,[0-9]{3}){1,5})", value):
        return 0
    return int(value.replace(",", ""))


def money(value: int, app: Appearance | None = None) -> str:
    return (
        (app.messages if app else MESSAGES)["acct_unit"]
        .render("", "", number=f"{value:,}".translate(DIGITS))
        .plain
    )


def phrase(app: Appearance, key: str, **fields: str) -> Message:
    if key in app.messages:
        return app.messages[key].render("", "", **fields)
    title = app.buttons[key].label
    return Message.model_construct(html=escape(title), plain=title)


def heading(app: Appearance, key: str, body: str = "", **fields: str) -> View:
    m = phrase(app, key, **fields)
    v = View(
        f"<b>{m.html}</b>",
        plain=m.plain,
        blocks=[InputRichBlockSectionHeading(text=rich_text(m.html), size=3)],
    )
    if body:
        line(v, app, body)
    return v


def append(v: View, html: str, plain: str) -> None:
    v.text += "\n" + html
    v.plain += "\n" + plain


def line(
    v: View,
    app: Appearance,
    key: str,
    *,
    footer: bool = False,
    details: str = "",
    **fields: str,
) -> None:
    m = phrase(app, key, **fields)
    assert v.blocks is not None
    if details:
        label = phrase(app, details)
        v.blocks.append(
            InputRichBlockDetails(
                summary=rich_text(label.html),
                blocks=[InputRichBlockParagraph(text=rich_text(m.html))],
            )
        )
        append(
            v,
            f"{label.html}\n<blockquote expandable>{m.html}</blockquote>",
            label.plain + "\n" + m.plain,
        )
    else:
        cls = InputRichBlockFooter if footer else InputRichBlockParagraph
        v.blocks.append(cls(text=rich_text(m.html)))
        append(v, m.html, m.plain)


def table(v: View, app: Appearance, *pairs: tuple[str, str], details: str = "") -> None:
    assert v.blocks is not None
    cells = []
    if details:
        label = phrase(app, details)
        append(v, label.html, label.plain)
    for key, value in pairs:
        m = phrase(app, key)
        code = key in {
            "acct_uid",
            "pay_trace",
            "ton_target",
            "ton_receiver",
            "ton_order_id",
            "ton_tx_id",
            "ton_code",
            "ton_memo",
            "ton_exact",
        }
        tag = "code" if code else "b"
        append(v, f"{m.html}  <{tag}>{escape(value)}</{tag}>", m.plain + "  " + value)
        cells.append(
            [
                RichBlockTableCell(
                    text=RichTextCode(text=value) if code else RichTextBold(text=value),
                    align="left",
                    valign="middle",
                ),
                RichBlockTableCell(
                    text=rich_text(m.html), align="right", valign="middle"
                ),
            ]
        )
    block = InputRichBlockTable(cells=cells)
    if details:
        v.blocks.append(
            InputRichBlockDetails(summary=rich_text(label.html), blocks=[block])
        )
    else:
        v.blocks.append(block)


def entry(
    v: View, app: Appearance, action: str, index: int, amount: int, reference: str
) -> None:
    b = app.buttons["f_open"]
    opt = choice(b, action)
    suffix = f" {index} · {money(amount, app)} · {reference[:8]}"
    suffix = suffix.translate(DIGITS)
    v.keys.append(
        [replace(opt, title=opt.title + suffix, fallback=opt.fallback + suffix)]
    )


def paginate(v: View, app: Appearance, page: int, more: bool) -> None:
    keys = []
    if page > 1:
        keys.append(choice(app.buttons["f_previous"], "f_previous"))
    if more:
        keys.append(choice(app.buttons["f_next"], "f_next"))
    if keys:
        line(v, app, "acct_page", footer=True, page=str(page).translate(DIGITS))
        v.keys.append(keys)
