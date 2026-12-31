"""تلگرام فقط قطعه‌های نسخهٔ رمز‌شده و امضاشده را می‌گیرد."""

import hashlib
import json
import secrets
import time
from http.client import HTTPSConnection
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from deploy.operations.backup_archive import verify

_PART = 19_000_000  # sendDocument <= 50 MB و getFile <= 20 MB


class Destination(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", hide_input_in_errors=True)
    sender: int = Field(gt=0, lt=2**52, repr=False)
    token: str = Field(pattern=r"^[0-9]{1,16}:[A-Za-z0-9_-]{30,64}$", repr=False)
    chat: int = Field(gt=0, lt=2**52, repr=False)
    recipient_bot: str = Field(
        default="", pattern=r"^([A-Za-z][A-Za-z0-9_]{4,31})?$", repr=False
    )


def _call(
    target: Destination, method: str, body: bytes, content_type: str
) -> dict[str, Any]:
    # URL حاوی توکن است. بدون پراکسی، گزارش درخواست یا دنبال کردن redirect.
    for attempt in range(3):
        client = HTTPSConnection("api.telegram.org", timeout=35)
        try:
            try:
                client.connect()
            except (TimeoutError, ConnectionError):
                if attempt == 2:
                    raise
                time.sleep(2**attempt)
                continue
            client.request(
                "POST",
                f"/bot{target.token}/{method}",
                body,
                {"Content-Type": content_type},
            )
            response = client.getresponse()
            data = json.loads(response.read(65536))
            if response.status == 429 and data.get("ok") is False and attempt < 2:
                delay = data.get("parameters", {}).get("retry_after")
                if type(delay) is int and 0 < delay <= 30:
                    time.sleep(delay)
                    continue
            result = data.get("result")
            if (
                response.status == 200
                and data.get("ok") is True
                and isinstance(result, dict)
            ):
                return result
            raise ValueError
        finally:
            client.close()
    raise RuntimeError


def _validate(target: Destination) -> None:
    if target.chat == target.sender or target.token.partition(":")[0] != str(
        target.sender
    ):
        raise ValueError
    me = _call(target, "getMe", b"{}", "application/json")
    if me.get("id") != target.sender or me.get("is_bot") is not True:
        raise ValueError
    # نام کاربری ربات علاوه بر شناسهٔ ثابت تطبیق داده می‌شود. ارسال هرگز با نام متغیر نیست.
    info = _call(
        target,
        "getChat",
        json.dumps({"chat_id": target.chat}).encode(),
        "application/json",
    )
    if (
        info.get("type") != "private"
        or info.get("id") != target.chat
        or (
            target.recipient_bot
            and info.get("username", "").lower() != target.recipient_bot.lower()
        )
    ):
        raise ValueError


def deliver(target: Destination, bundle: Path, public: bytes) -> None:
    with bundle.open("rb") as file:
        size = verify(file, public) + 64
        total = (size + _PART - 1) // _PART
        _validate(target)
        for index in range(1, total + 1):
            body = file.read(_PART)
            if len(body) != min(_PART, size - (index - 1) * _PART):
                raise ValueError
            digest = hashlib.sha256(body).hexdigest()
            name = f"{bundle.name}.{index:06d}-of-{total:06d}.{digest}"
            boundary = secrets.token_hex(32)
            fields = (
                f'--{boundary}\r\nContent-Disposition: form-data; name="chat_id"\r\n\r\n{target.chat}\r\n'
                f'--{boundary}\r\nContent-Disposition: form-data; name="document"; filename="{name}"\r\n'
                "Content-Type: application/octet-stream\r\n\r\n"
            )
            sent = _call(
                target,
                "sendDocument",
                fields.encode() + body + f"\r\n--{boundary}--\r\n".encode(),
                f"multipart/form-data; boundary={boundary}",
            )
            chat, document = sent.get("chat", {}), sent.get("document", {})
            if (
                chat.get("type") != "private"
                or chat.get("id") != target.chat
                or not sent.get("message_id")
                or document.get("file_size") != len(body)
                or document.get("file_name") != name
            ):
                raise ValueError
