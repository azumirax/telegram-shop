"""Render the validated Telegram markup as native Rich blocks without interpreting data."""

import re
from html import unescape
from html.parser import HTMLParser

from aiogram.types import (
    InputRichBlockBlockQuotation,
    InputRichBlockExpandableBlockQuotation,
    InputRichBlockParagraph,
    InputRichBlockSectionHeading,
    InputRichBlockUnion,
    MessageEntity,
    RichBlockTableCell,
    RichTextBold,
    RichTextCode,
    RichTextCustomEmoji,
    RichTextItalic,
    RichTextSpoiler,
    RichTextStrikethrough,
    RichTextUnderline,
    RichTextUnion,
    RichTextUrl,
)

_FA = re.compile(r"[\u0621-\u064a\u067e\u0686\u0698\u06a9\u06af\u06cc]")
_LATIN = re.compile(r"[A-Za-z]")
_CODE = re.compile(r"<code>(.*?)</code>", re.DOTALL)


def rtl_row(label: RichTextUnion, value: RichTextUnion) -> list[RichBlockTableCell]:
    """An RTL rich table places its first logical cell on the right."""
    return [
        RichBlockTableCell(text=label, align="right", valign="middle"),
        RichBlockTableCell(text=value, align="left", valign="middle"),
    ]


def rtl_prose(text: str) -> str:
    """Give mixed lines starting with Latin a Persian base direction."""

    def line(value: str) -> str:
        fa, latin = _FA.search(value), _LATIN.search(value)
        if (
            fa
            and latin
            and latin.start() < fa.start()
            and not value.startswith("\u200f")
        ):
            return "\u200f" + value
        return value

    return "\n".join(line(value) for value in text.split("\n"))


def code_entities(html: str, plain: str) -> list[MessageEntity]:
    """Keep the exact copy targets when Rich is rejected. Telegram counts UTF-16."""
    entities: list[MessageEntity] = []
    offset = 0
    aligned = rtl_prose(plain_text(html)) == plain
    for match in _CODE.finditer(html):
        value = plain_text(match[1])
        if aligned:
            # The same digits can occur in the balance or deadline before the code.
            offset = len(rtl_prose(plain_text(html[: match.start()])))
        start = plain.find(value, offset)
        if not value or start < 0:
            continue
        entities.append(
            MessageEntity(
                type="code",
                offset=len(plain[:start].encode("utf-16-le")) // 2,
                length=len(value.encode("utf-16-le")) // 2,
            )
        )
        offset = start + len(value)
    return entities


class _Formatting(HTMLParser):
    """Translate the existing validated Telegram markup, including premium emoji."""

    def __init__(self) -> None:
        super().__init__()
        self.code = False
        self.parts: list[RichTextUnion] = []
        self.stack: list[tuple[list[RichTextUnion], dict[str, str | None]]] = []

    def handle_data(self, data: str) -> None:
        self.parts.append(data if self.code else rtl_prose(data))

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.code = tag in {"code", "pre"}
        self.stack.append((self.parts, dict(attrs)))
        self.parts = []

    def handle_endtag(self, tag: str) -> None:
        if not self.stack:
            raise ValueError("Unbalanced formatting")
        self.code = False
        content = self.parts
        self.parts, attrs = self.stack.pop()
        if tag == "tg-emoji":
            value = "".join(p for p in content if isinstance(p, str))
            if value:
                self.parts.append(
                    RichTextCustomEmoji(
                        custom_emoji_id=attrs["emoji-id"] or "", alternative_text=value
                    )
                )
            else:
                self.parts.extend(content)
        elif tag == "a":
            self.parts.append(RichTextUrl(text=content, url=attrs["href"] or ""))
        elif tag in {"b", "strong"}:
            self.parts.append(RichTextBold(text=content))
        elif tag in {"i", "em", "blockquote"}:
            self.parts.append(RichTextItalic(text=content))
        elif tag in {"u", "ins"}:
            self.parts.append(RichTextUnderline(text=content))
        elif tag in {"s", "strike", "del"}:
            self.parts.append(RichTextStrikethrough(text=content))
        elif tag == "tg-spoiler":
            self.parts.append(RichTextSpoiler(text=content))
        else:
            self.parts.append(
                RichTextCode(text=content[0] if len(content) == 1 else content)
            )


def rich_text(html: str) -> RichTextUnion:
    if "<" not in html:
        return rtl_prose(unescape(html))
    parser = _Formatting()
    parser.feed(html)
    parser.close()
    return parser.parts


_QUOTES = re.compile(r"<blockquote( expandable)?>|</blockquote>")


def plain_text(source: str) -> str:
    return unescape(re.sub("<[^>]+>", "", source))


def rich_blocks(source: str) -> list[InputRichBlockUnion]:
    """Separate only complete top-level blocks. Keep formatting across lines intact."""
    blocks: list[InputRichBlockUnion] = []
    offset = 0

    def paragraph(text: str) -> None:
        text = text.strip("\n")
        if not text:
            return
        heading, _, body = text.partition("\n")
        if (
            not blocks
            and heading
            and heading.count("<") == 2 * heading.count("</")
            and (body or heading.startswith(("<b>", "<strong>")))
        ):
            blocks.append(InputRichBlockSectionHeading(text=rich_text(heading), size=3))
            text = body.strip("\n")
        if text:
            blocks.append(InputRichBlockParagraph(text=rich_text(text)))

    depth = 0
    start = content_start = 0
    expandable = False
    for match in _QUOTES.finditer(source):
        if not match[0].startswith("</"):
            if depth == 0:
                start, content_start = match.span()
                expandable = bool(match[1])
            depth += 1
            continue
        depth -= 1
        if depth != 0:
            continue
        prefix = source[offset:start]
        if prefix.count("<") != 2 * prefix.count("</"):
            continue
        paragraph(prefix)
        cls = (
            InputRichBlockExpandableBlockQuotation
            if expandable
            else InputRichBlockBlockQuotation
        )
        content = source[content_start : match.start()]
        blocks.append(cls(blocks=[InputRichBlockParagraph(text=rich_text(content))]))
        offset = match.end()
    paragraph(source[offset:])
    return blocks
