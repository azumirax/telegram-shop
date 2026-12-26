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


class _Formatting(HTMLParser):
    """Translate the existing validated Telegram markup, including premium emoji."""

    def __init__(self) -> None:
        super().__init__()
        self.parts: list[RichTextUnion] = []
        self.stack: list[tuple[list[RichTextUnion], dict[str, str | None]]] = []

    def handle_data(self, data: str) -> None:
        self.parts.append(data)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.stack.append((self.parts, dict(attrs)))
        self.parts = []

    def handle_endtag(self, tag: str) -> None:
        if not self.stack:
            raise ValueError("Unbalanced formatting")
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
            self.parts.append(RichTextCode(text=content))


def rich_text(html: str) -> RichTextUnion:
    if "<" not in html:
        return unescape(html)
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
