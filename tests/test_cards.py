import pytest

from app.cards import replacement


def test_normalized_destination() -> None:
    card = replacement("۴۲۴۲-٤٢٤٢ 4242 4242", " دارنده آزمایشی ")
    assert card.ready and card.number.get_secret_value() == "4242" * 4
    assert "4242" not in repr(card)


@pytest.mark.parametrize(
    ("number", "holder"),
    [
        ("0" * 16, "تست"),
        ("4242" * 3 + "4243", "تست"),
        ("4242" * 4, ""),
        ("4242" * 4, "نام 123"),
        ("4242" * 4, "<نام>"),
        ("1", "نام"),
    ],
)
def test_invalid_destination(number: str, holder: str) -> None:
    with pytest.raises(ValueError):
        replacement(number, holder)
