import asyncio
import json
from datetime import UTC, datetime

import httpx
import pytest
from aiogram.types import Message
from pydantic import SecretStr, ValidationError

from app.phone import PhoneResult, SmsIr, SmsPolicy, own_mobile
from app.private_data import PrivateData


@pytest.mark.parametrize("key", ["", "a" * 63, "x" * 64, "ab " * 32])
def test_invalid_private_data_key(key: str) -> None:
    with pytest.raises(ValueError, match="^Invalid data encryption key$"):
        PrivateData(SecretStr(key))


def test_encryption_preserves_context_and_uses_fresh_nonces() -> None:
    secret = SecretStr("ab" * 32)
    data = PrivateData(secret)
    mobile = "+989" + "0" * 9
    first = data.encrypt(mobile, purpose="phone", user_id=1)
    second = data.encrypt(mobile, purpose="phone", user_id=1)
    assert first != second and mobile.encode() not in first
    assert PrivateData(secret).decrypt(first, purpose="phone", user_id=1) == mobile
    for purpose, uid in (("phone_otp:1", 1), ("phone", 2)):
        with pytest.raises(ValueError, match="^Invalid encrypted data$"):
            data.decrypt(first, purpose=purpose, user_id=uid)
    with pytest.raises(ValueError, match="^Invalid encrypted data$"):
        data.decrypt(first[:-1], purpose="phone", user_id=1)


def _message(phone: str = "09" + "0" * 9, /, **changes: object) -> Message:
    return Message.model_validate(
        {
            "message_id": 8,
            "date": datetime.now(UTC),
            "chat": {"id": 20, "type": "private"},
            "from": {"id": 20, "is_bot": False, "first_name": "A"},
            "contact": {"phone_number": phone, "first_name": "A", "user_id": 20},
            **changes,
        }
    )


@pytest.mark.parametrize("prefix", ["09", "۹۸۹", "+989", "۰۰۹۸۹", "٠٩"])
def test_normalized_mobile(prefix: str) -> None:
    message = _message(prefix + "0" * 9)
    assert own_mobile(message, waiting_for_contact=True) == "+989" + "0" * 9
    assert own_mobile(message, waiting_for_contact=False) is None


@pytest.mark.parametrize(
    "message",
    [
        _message("+1" + "0" * 10),
        _message("09" + "0" * 8),
        _message("09" + "0" * 10),
        _message("021" + "0" * 8),
        _message("09" + "0" * 8 + "a"),
        _message(contact=None, text="09" + "0" * 9),
        _message(contact={"first_name": "A", "phone_number": "09" + "0" * 9}),
        _message(
            contact={"first_name": "A", "phone_number": "09" + "0" * 9, "user_id": 2}
        ),
        _message(chat={"id": 2, "type": "private"}),
        _message(chat={"id": 20, "type": "group"}),
        _message(**{"from": None}),
        _message(forward_date=datetime.now(UTC)),
        _message(edit_date=1),
        _message(business_connection_id="test"),
    ],
)
def test_invalid_contact(message: Message) -> None:
    assert own_mobile(message, waiting_for_contact=True) is None


@pytest.mark.parametrize(
    "settings",
    [
        {"max_attempts": 0},
        {"max_attempts": True},
        {"hourly_limit": 11},
        {"ttl_seconds": 901},
        {"resend_seconds": 0},
        {"template_id": "1"},
        {"template_id": 0},
        {"parameter": "\nCODE"},
        {"api_key": "test"},
    ],
)
def test_invalid_policy(settings: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        SmsPolicy.model_validate(settings)


@pytest.mark.parametrize(
    ("response", "expected"),
    [
        (
            httpx.Response(
                200, json={"status": 1, "data": {"messageId": 2, "cost": 3}}
            ),
            PhoneResult.SENT,
        ),
        (
            httpx.Response(200, json={"Status": 1, "Data": {"MessageId": 3}}),
            PhoneResult.SENT,
        ),
        (httpx.Response(200, json={"status": 0}), PhoneResult.REJECTED),
        (httpx.Response(400, json={"status": 4}), PhoneResult.REJECTED),
        (httpx.Response(200, json={"status": 1}), PhoneResult.UNKNOWN),
        (
            httpx.Response(200, json={"status": 1, "data": {"messageId": True}}),
            PhoneResult.UNKNOWN,
        ),
        (httpx.Response(200, text="bad response"), PhoneResult.UNKNOWN),
        (httpx.Response(502, json={"status": 0}), PhoneResult.UNKNOWN),
        (
            httpx.Response(307, headers={"location": "https://example.invalid"}),
            PhoneResult.UNKNOWN,
        ),
        (None, PhoneResult.UNKNOWN),
    ],
)
def test_sms_ir(response: httpx.Response | None, expected: PhoneResult) -> None:
    calls = 0

    def send(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        assert request.method == "POST"
        assert request.url == "https://api.sms.ir/v1/send/verify"
        assert request.headers["x-api-key"] == "test-key"
        assert json.loads(request.content) == {
            "Mobile": "09" + "0" * 9,
            "TemplateId": 7,
            "Parameters": [{"Name": "Pin", "Value": "0" * 6}],
        }
        if response is None:
            raise httpx.ReadTimeout("timeout")
        return response

    async def exercise() -> None:
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(send), follow_redirects=True
        ) as client:
            sms = SmsIr(SecretStr("test-key"), client)
            mobile = "+989" + "0" * 9
            assert await sms.send(mobile, "0" * 6, SmsPolicy()) is PhoneResult.DISABLED
            assert calls == 0
            policy = SmsPolicy(template_id=7, parameter="Pin")
            assert await sms.send(mobile, "0" * 6, policy) is expected
            assert calls == 1

    asyncio.run(exercise())
