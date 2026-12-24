import pytest

from app.appearance import Appearance, Button, Message
from app.bot.dialog import keyboard, move


def test_approved_keyboard_and_independent_defaults() -> None:
    app = Appearance()
    keys = [
        ["services"],
        ["account", "topup"],
        ["orders", "support"],
        ["invite", "guide"],
    ]
    assert keyboard(app, False) == keys
    assert keyboard(app, True) == keys + [["manage"]]
    assert Appearance.model_validate_json(app.model_dump_json()) == app
    app.buttons["guide"].title = "تازه"
    assert Appearance().buttons["guide"].title == "راهنما"


@pytest.mark.parametrize("emoji", ["🧭", "🏳️‍🌈", "👩🏽‍🚀", "🛍️", "🇮🇷", "1️⃣"])
def test_single_emoji(emoji: str) -> None:
    assert (
        Button(title="الف", group="main", position=1, row=1, emoji=emoji).label
        == emoji + " الف"
    )


@pytest.mark.parametrize(
    "field,value",
    [
        ("emoji", "🧭🧭"),
        ("emoji", "متن"),
        ("color", "yellow"),
        ("title", "/start"),
        ("custom_emoji_id", "no-id"),
        ("position", 0),
        ("row", 0),
        ("title", "\u202eالف"),
    ],
)
def test_reject_button(field: str, value: str | int) -> None:
    fields = Appearance().buttons["guide"].model_dump()
    fields[field] = value
    with pytest.raises(ValueError):
        Button.model_validate(fields)


@pytest.mark.parametrize(
    "bad",
    [
        "<script>bad</script>",
        "<b>bad",
        "{unknown}",
        "{first_name.attr}",
        '<a href="javascript:bad">bad</a>',
    ],
)
def test_html_whitelist(bad: str) -> None:
    with pytest.raises(ValueError):
        Message(html=bad, plain=bad)


def test_no_template_reparsing_or_html_injection() -> None:
    m = Message(
        html="<b>{shop_name}</b> {first_name}", plain="{shop_name} {first_name}"
    )
    result = m.render("<a>", "{shop_name}&")
    assert result.html == "<b>&lt;a&gt;</b> {shop_name}&amp;"
    assert result.plain == "<a> {shop_name}&"
    with pytest.raises(ValueError):
        Message(html="<b>one</b>", plain="other")


def test_positions_and_protected_groups() -> None:
    app = Appearance()
    move(app, "guide", "main", 4, 1)
    assert keyboard(app, False)[3] == ["guide", "invite"]
    move(app, "guide", "admin", 3, 1)
    assert keyboard(app, False)[3] == ["invite"]
    Appearance.model_validate(app.model_dump())
    app.buttons["appearance"].group = "main"
    with pytest.raises(ValueError):
        Appearance.model_validate(app.model_dump())
