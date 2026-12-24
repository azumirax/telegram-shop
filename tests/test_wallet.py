from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from app.customers import Profile
from app.rules import Method, Rules
from app.shop import ConflictError
from app.wallet import (
    LimitExceeded,
    Statement,
    check_request,
    start_of_day,
    transfer_key,
)

NOW = datetime(2026, 12, 25, 0, 45, tzinfo=UTC)
PROFILE = Profile(123, NOW, "1111", NOW, None)
RULES = Rules(
    methods=(Method.CARD,),
    minimum=1,
    maximum=1_000_000,
    invoice_minutes=20,
    phone_limit=650_000,
)
WALLET = Statement(400_000, 400_000, 400_000, 0, 250_000)


def test_midnight_and_custom_boundary() -> None:
    assert start_of_day(NOW, 0) == datetime(2026, 12, 24, 20, 30, tzinfo=UTC)
    assert start_of_day(NOW, 255) == NOW
    assert start_of_day(NOW - timedelta(microseconds=1), 255) == NOW - timedelta(days=1)


@pytest.mark.parametrize("value", [False, True, 0, -1, 200_000.0, "200", 1_000_001])
def test_strict_whole_toman(value: Any) -> None:
    with pytest.raises(ValueError):
        check_request(RULES, PROFILE, Method.CARD, value, WALLET)


def test_sample_limits_and_reconciliation() -> None:
    check_request(RULES, PROFILE, Method.CARD, 250_000, WALLET)
    with pytest.raises(LimitExceeded) as error:
        check_request(RULES, PROFILE, Method.CARD, 251_000, WALLET)
    assert error.value.remaining == 250_000 and not error.value.full
    with pytest.raises(PermissionError):
        check_request(Rules(), PROFILE, Method.CARD, 1, WALLET)
    with pytest.raises(ConflictError):
        check_request(RULES, PROFILE, Method.CARD, 10, Statement(500, 500, 0, 0, 1))


def test_bank_reference_is_shared_and_normalized() -> None:
    assert transfer_key(Method.CARD, "test۰۱٢") == transfer_key(
        Method.MANUAL, "TEST012"
    )
    for value in ("", "T-EST012", "test 012", "test012\u200c"):
        with pytest.raises(ValueError):
            transfer_key(Method.MANUAL, value)
