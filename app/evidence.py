"""اعتبارسنجی کارت و دریافت محدود مدارک از پیام خصوصی تلگرام."""

import asyncio
import re
from collections.abc import Buffer
from io import BytesIO

from aiogram import Bot
from aiogram.enums import ChatType
from aiogram.exceptions import (
    AiogramError,
    TelegramBadRequest,
    TelegramEntityTooLarge,
    TelegramNotFound,
)
from aiogram.types import Message, PhotoSize, Video, VideoNote
from aiohttp import ClientError

_DIGITS = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")
_INVALID = "Invalid evidence"
_FILE_PATH = re.compile(
    r"(?:[a-zA-Z0-9_-]+/)*[a-zA-Z0-9_-]+\.(?:jpg|jpeg|mp4)", re.IGNORECASE | re.ASCII
)


def normalize_pan(raw: str) -> str:
    if not isinstance(raw, str) or len(raw) > 64:
        raise ValueError("Invalid card number")
    number = raw.translate(_DIGITS).strip(" ")
    if not re.fullmatch(r"[0-9]{4}(?:[ -]?[0-9]{4}){3}", number):
        raise ValueError("Invalid card number")
    number = number.replace(" ", "").replace("-", "")
    total = 0
    for i, digit in enumerate(number):
        value = int(digit) * (2 if i % 2 == 0 else 1)
        total += value - 9 if value > 9 else value
    if len(set(number)) == 1 or total % 10:
        raise ValueError("Invalid card number")
    return number


def _limit(kind: str) -> int:
    if kind in ("card", "pledge"):
        return 5 * 1024**2
    if kind == "video":
        return 15 * 1024**2
    raise ValueError(_INVALID)


def validate_media(kind: str, data: bytes) -> None:
    """کنترل اندازه و امضای ظرف فایل، بدون رمزگشایی محتوای رسانه."""
    if not isinstance(data, bytes) or not 6 <= len(data) <= _limit(kind):
        raise ValueError(_INVALID)
    if kind == "video":
        # ftyp با نوع اصلی و نسخه، به دنبال آن داده ویدیو
        size = int.from_bytes(data[:4], "big")
        if (
            not 16 <= size < len(data)
            or size % 4
            or data[4:8] != b"ftyp"
            or not re.fullmatch(
                rb"isom|iso[2-9]|mp4[12]|avc1|[hH]vc1|hev1|M4V |dash", data[8:12]
            )
        ):
            raise ValueError(_INVALID)
    elif not (data.startswith(b"\xff\xd8\xff") and data.endswith(b"\xff\xd9")):
        raise ValueError(_INVALID)


class _LimitedFile(BytesIO):
    def __init__(self, limit: int):
        super().__init__()
        self.limit = limit

    def write(self, data: Buffer, /) -> int:
        if self.tell() + memoryview(data).nbytes > self.limit:
            raise ValueError(_INVALID)
        return super().write(data)


def _media(message: Message, kind: str) -> PhotoSize | Video | VideoNote:
    user = message.from_user
    if (
        message.chat.type != ChatType.PRIVATE
        or not user
        or user.is_bot
        or not 0 < user.id < 2**52
        or message.chat.id != user.id
        or message.message_id <= 0
        or message.forward_origin
        or message.forward_date
        or message.is_automatic_forward
        or message.via_bot
        or message.business_connection_id
        or message.edit_date
        or message.caption is not None
        or message.caption_entities
        or message.text is not None
        or message.document
        or message.animation
        or sum(map(bool, (message.photo, message.video, message.video_note))) != 1
    ):
        raise ValueError(_INVALID)
    if kind != "video" and message.photo:
        photo = max(message.photo, key=lambda p: p.width * p.height)
        if photo.width > 0 and photo.height > 0:
            return photo
    if kind == "video":
        video = message.video
        if (
            video
            and video.width > 0
            and video.height > 0
            and video.duration > 0
            and video.mime_type in (None, "video/mp4")
        ):
            return video
        note = message.video_note
        if note and note.duration > 0 and note.length > 0:
            return note
    raise ValueError(_INVALID)


async def download(bot: Bot, message: Message, kind: str) -> bytes:
    limit = _limit(kind)
    media = _media(message, kind)
    if (
        not re.fullmatch(r"[a-zA-Z0-9_-]+={0,2}", media.file_id)
        or not media.file_unique_id
        or (media.file_size is not None and not 0 < media.file_size <= limit)
    ):
        raise ValueError(_INVALID)
    try:
        async with asyncio.timeout(30):
            file = await bot.get_file(media.file_id, request_timeout=10)
            path = file.file_path
            if (
                file.file_unique_id != media.file_unique_id
                or (file.file_size is not None and not 0 < file.file_size <= limit)
                or not path
                or not _FILE_PATH.fullmatch(path)
                or path.lower().endswith(".mp4") != (kind == "video")
            ):
                raise ValueError(_INVALID)
            with _LimitedFile(limit) as dest:
                await bot.download_file(path, destination=dest, timeout=20)
                data = dest.getvalue()
    except (TelegramBadRequest, TelegramEntityTooLarge, TelegramNotFound, ValueError):
        raise ValueError(_INVALID) from None
    except (AiogramError, ClientError, OSError):
        raise OSError("Evidence unavailable") from None
    if any(n is not None and n != len(data) for n in (media.file_size, file.file_size)):
        raise ValueError(_INVALID)
    validate_media(kind, data)
    return data
