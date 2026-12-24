import asyncio
from io import BytesIO
from unittest.mock import AsyncMock

import pytest
from aiogram import Bot
from aiogram.exceptions import AiogramError
from aiogram.types import File, Message
from aiohttp import ClientConnectionError
from pydantic import SecretStr

from app.evidence import download, normalize_pan, validate_media
from app.private_data import PrivateData

_JPEG = b"\xff\xd8\xff\xe0test\xff\xd9"
_MP4 = b"\x00\x00\x00\x10ftypisom\x00\x00\x00\x00test"
_FILE = {"file_id": "sample", "file_unique_id": "synthetic"}


def test_normalized_card_digits() -> None:
    synthetic = "1234" * 3 + "1238"
    assert normalize_pan(synthetic) == synthetic
    assert normalize_pan("۱۲۳۴-۱۲۳۴-۱۲۳۴-۱۲۳۸") == synthetic
    assert normalize_pan(" ١٢٣٤ ١٢٣٤ ١٢٣٤ ١٢٣٨ ") == synthetic


@pytest.mark.parametrize(
    "invalid",
    ["0" * 16, "1234" * 4, "1" * 15, "1" * 17, "1234" * 3 + "1238!", "۱۲۳۴\n" * 4],
)
def test_invalid_card_has_generic_error(invalid: str) -> None:
    with pytest.raises(ValueError, match="^Invalid card number$"):
        normalize_pan(invalid)


def test_encrypted_media_is_bound_to_sender_and_purpose() -> None:
    data = PrivateData(SecretStr("ab" * 32))
    sealed = data.encrypt_bytes(_JPEG, purpose="card", user_id=1)
    assert sealed != data.encrypt_bytes(_JPEG, purpose="card", user_id=1)
    assert data.decrypt_bytes(sealed, purpose="card", user_id=1) == _JPEG
    for purpose, uid in (("pledge", 1), ("card", 2)):
        with pytest.raises(ValueError, match="^Invalid encrypted data$"):
            data.decrypt_bytes(sealed, purpose=purpose, user_id=uid)
    with pytest.raises(ValueError, match="^Invalid encrypted data$"):
        data.decrypt(sealed, purpose="card", user_id=1)
    assert (
        data.decrypt_bytes(
            data.encrypt("متن", purpose="caption", user_id=1),
            purpose="caption",
            user_id=1,
        )
        == "متن".encode()
    )


@pytest.mark.parametrize(
    ("kind", "raw"),
    [
        ("other", _JPEG),
        ("card", _MP4),
        ("pledge", _JPEG[:-1]),
        ("card", b"robot\xff\xd9"),
        ("video", _JPEG),
        ("video", _MP4.replace(b"isom", b"avif")),
        ("video", _MP4.replace(b"ftyp", b"test")),
        ("video", _MP4[:10]),
        ("video", _MP4.replace(b"\x10", b"\x80")),
    ],
)
def test_invalid_signatures(kind: str, raw: bytes) -> None:
    with pytest.raises(ValueError, match="^Invalid evidence$"):
        validate_media(kind, raw)


@pytest.mark.parametrize(("kind", "mb"), [("pledge", 5), ("video", 15)])
def test_media_boundary(kind: str, mb: int) -> None:
    header = _MP4 if kind == "video" else _JPEG
    data = header[:-2].ljust(mb * 1024**2 - 2, b"x") + header[-2:]
    validate_media(kind, data)
    with pytest.raises(ValueError):
        validate_media(kind, data[:-2] + b"x" + data[-2:])


def _message(**fields: object) -> Message:
    return Message.model_validate(
        {
            "message_id": 1,
            "date": 1,
            "chat": {"id": 9, "type": "private"},
            "from": {"id": 9, "first_name": "A", "is_bot": False},
            "photo": [
                {**_FILE, "width": 60, "height": 80},
                {**_FILE, "file_id": "smaller", "width": 12, "height": 15},
            ],
            **fields,
        }
    )


def _bot(path: str = "photos/file_1.jpg", size: int | None = None) -> AsyncMock:
    def stream(file_path: str, *, destination: BytesIO, timeout: int) -> None:
        assert file_path == path and timeout > 0
        data = _MP4 if path.endswith(".mp4") else _JPEG
        destination.write(data[:3])
        destination.write(data[3:])

    bot = AsyncMock(spec=Bot)
    bot.get_file.return_value = File(
        file_id="sample", file_unique_id="synthetic", file_path=path, file_size=size
    )
    bot.download_file.side_effect = stream
    return bot


@pytest.mark.parametrize("kind", ["card", "pledge"])
def test_fetches_largest_photo(kind: str) -> None:
    bot = _bot(size=len(_JPEG))
    assert asyncio.run(download(bot, _message(), kind)) == _JPEG
    assert bot.get_file.await_args.args == ("sample",)


@pytest.mark.parametrize("note", [True, False])
def test_video_and_video_note(note: bool) -> None:
    asset = {**_FILE, "duration": 3}
    if note:
        message = _message(photo=None, video_note={**asset, "length": 150})
    else:
        message = _message(
            photo=None,
            video={**asset, "width": 15, "height": 10, "mime_type": "video/mp4"},
        )
    assert asyncio.run(download(_bot("videos/file_2.mp4"), message, "video")) == _MP4


@pytest.mark.parametrize(
    ("message", "kind"),
    [
        (_message(caption="test"), "card"),
        (_message(forward_date=1), "card"),
        (
            _message(
                forward_origin={
                    "type": "hidden_user",
                    "sender_user_name": "B",
                    "date": 1,
                }
            ),
            "card",
        ),
        (_message(chat={"id": 9, "type": "group"}), "pledge"),
        (_message(chat={"id": 8, "type": "private"}), "card"),
        (_message(photo=None), "card"),
        (_message(), "other"),
        (_message(), "video"),
        (
            _message(
                photo=None,
                video={
                    **_FILE,
                    "width": 40,
                    "height": 30,
                    "duration": 3,
                    "mime_type": "video/webm",
                },
            ),
            "video",
        ),
        (
            _message(
                photo=[{**_FILE, "width": 60, "height": 80, "file_size": 6 * 1024**2}]
            ),
            "pledge",
        ),
    ],
)
def test_invalid_message_does_not_download(message: Message, kind: str) -> None:
    bot = _bot()
    with pytest.raises(ValueError):
        asyncio.run(download(bot, message, kind))
    bot.get_file.assert_not_awaited()


@pytest.mark.parametrize(
    ("path", "size"),
    [
        ("https://example.invalid/file.jpg", None),
        ("../file.jpg", None),
        ("photos/%2e/file.jpg", None),
        ("/photos/file.jpg", None),
        ("videos/file.mp4", None),
        ("photos/file.jpg", 5 * 1024**2 + 1),
    ],
)
def test_invalid_metadata_blocks_stream(path: str, size: int | None) -> None:
    bot = _bot(path, size)
    with pytest.raises(ValueError):
        asyncio.run(download(bot, _message(), "card"))
    bot.download_file.assert_not_awaited()


def test_size_is_enforced_during_stream_and_afterwards() -> None:
    bot = _bot(size=len(_JPEG) + 1)
    with pytest.raises(ValueError):
        asyncio.run(download(bot, _message(), "card"))

    def excessive(path: str, *, destination: BytesIO, timeout: int) -> None:
        for _ in range(80):
            assert destination.write(b"x" * 65536) == 65536
        destination.write(b"x")
        pytest.fail("Excessive byte was accepted")

    bot = _bot()
    bot.download_file.side_effect = excessive
    with pytest.raises(ValueError, match="^Invalid evidence$"):
        asyncio.run(download(bot, _message(), "pledge"))


@pytest.mark.parametrize(
    "error",
    [
        TimeoutError("private"),
        ClientConnectionError("private"),
        AiogramError("private"),
    ],
)
def test_network_failure_is_sanitized(error: Exception) -> None:
    bot = _bot()
    bot.download_file.side_effect = error
    with pytest.raises(OSError, match="^Evidence unavailable$"):
        asyncio.run(download(bot, _message(), "card"))
    bot.download_file.assert_awaited_once()
