from uuid import uuid4

import pytest
from pydantic import ValidationError

from app.finance_api import Credit, Review


def payment() -> dict[str, object]:
    return {
        "user_id": 101,
        "id": uuid4(),
        "amount": 50000,
        "confirmed": True,
        "reason": "تطبیق بانک",
        "transfer": "TEST1234",
    }


@pytest.mark.parametrize(
    "changes",
    [
        {"matched": False},
        {"matched": "true"},
        {"transfer": None},
        {"approve": False},
        {"amount": True},
        {"amount": "50000"},
        {"confirmed": False},
        {"user_id": 0},
        {"actor_id": 101},
        {"id": "invalid"},
        {"amount": -50},
    ],
)
def test_review_requires_explicit_match(changes: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        Review.model_validate(
            {**payment(), "approve": True, "matched": True, **changes}
        )


def test_valid_review_and_credit_are_distinct() -> None:
    data = payment()
    assert Credit.model_validate(data).confirmed
    assert Review.model_validate({**data, "approve": True, "matched": True}).approve
    assert not Review.model_validate(
        {**data, "approve": False, "matched": False, "transfer": None}
    ).approve
    with pytest.raises(ValidationError):
        Review.model_validate({**data, "approve": True})
    with pytest.raises(ValidationError):
        Credit.model_validate({**data, "approve": True})
