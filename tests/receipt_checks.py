"""کنترل خروجی واقعی هر دو قالب تلگرام برای رسیدهای آزمایشی."""

from uuid import UUID

from aiogram.types import InputRichBlockButtons
from test_bot import ChatApp


def assert_receipt(
    c: ChatApp, order: UUID, total: int, evidence: bytes, *extra: str
) -> None:
    shown = c.bot.rich_edits[-1].rich_message
    assert shown and shown.blocks and c.bot.inline
    for body in (c.bot.edits[-1].text or "", shown.model_dump_json()):
        assert str(order) in body and "کد پیگیری" in body
        assert "مبلغ پرداختی" in body and "مانده کیف پول" in body
        assert evidence.hex() not in body and "مرجع تحویل" not in body
    for rows in (
        c.bot.inline.inline_keyboard,
        [b.buttons for b in shown.blocks if isinstance(b, InputRichBlockButtons)],
    ):
        assert {
            k.copy_text.text
            for row in rows
            for k in row
            if k.copy_text and not k.callback_data
        } == {str(order), str(total), *extra}
