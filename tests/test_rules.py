import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram import Bot
from pydantic import ValidationError

from app.customers import MembershipRequired, verify_channels
from app.rules import Channel, Method, Rules

FIRST = Channel(chat_id=-111, title="اول", url="https://t.me/first_example")
SECOND = Channel(chat_id=-222, title="دوم", url="https://t.me/+aBCdeF012345")
OFF = FIRST.model_copy(update={"active": False})


def test_default_rules_and_roundtrip() -> None:
    defaults = Rules()
    assert not defaults.methods and defaults.sms.template_id is None
    assert defaults.phone_limit == 650_000 and defaults.full_limit == 10_000_000
    rules = Rules(
        channels=(SECOND, FIRST),
        methods=(Method.CARD,),
        minimum=100,
        maximum=1000,
        support=FIRST.url,
    )
    assert Rules.model_validate_json(rules.model_dump_json()) == rules
    assert "t.me" not in str(rules.audit())


@pytest.mark.parametrize(
    "data",
    [
        {"minimum": True},
        {"phone_limit": 0},
        {"full_limit": 0.1},
        {"maximum": 50, "minimum": 51},
        {"methods": ["manual"]},
        {"day_start_minutes": 1440},
        {"support": "https://t.me.attacker.invalid/a"},
        {"receipt": True},
        {"channels": (FIRST, OFF)},
        {"channels": ("bad",)},
    ],
)
def test_invalid_rules(data: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        Rules.model_validate(data)


def member(status: str, user: int = 100) -> SimpleNamespace:
    return SimpleNamespace(status=status, user=SimpleNamespace(id=user))


def test_check_every_action_and_fail_closed() -> None:
    bot = AsyncMock(spec=Bot)
    bot.id = 500
    statuses = iter(
        [
            member("member"),
            member("creator"),
            member("administrator"),
            member("left"),
            TimeoutError(),
            member("member"),
            member("member", 101),
        ]
    )

    def answer(chat: int, user: int, request_timeout: int) -> SimpleNamespace:
        if user == 500:
            return member("administrator", 500)
        status = next(statuses)
        if isinstance(status, BaseException):
            raise status
        assert isinstance(status, SimpleNamespace)
        return status

    bot.get_chat_member.side_effect = answer
    asyncio.run(verify_channels(bot, 100, (FIRST, SECOND)))
    for channels, missing, unavailable in [
        ((FIRST, SECOND), (SECOND,), False),
        ((FIRST, SECOND), (FIRST, SECOND), True),
        ((OFF, SECOND), (SECOND,), False),
    ]:
        with pytest.raises(MembershipRequired) as error:
            asyncio.run(
                verify_channels(
                    bot,
                    100,
                    channels,
                )
            )
        assert error.value.missing == missing
        assert error.value.unavailable is unavailable
    assert bot.get_chat_member.await_count == 14
