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


def test_stored_defaults_refresh_once_without_overwriting_custom_menu() -> None:
    from importlib import import_module

    migration = import_module("migrations.versions.0003_menu_defaults")
    data = Appearance().model_dump()
    for k, (old, _) in migration._MESSAGES.items():
        data["messages"][k] = {"html": old, "plain": old}
    data["buttons"]["account"]["color"] = "default"
    data["buttons"]["topup"]["color"] = "danger"
    data["messages"]["orders"] = {"html": "<b>سفارش</b>", "plain": "سفارش"}
    assert migration.refresh(data)[0]
    expected = Appearance()
    expected.buttons["topup"].color = "danger"
    expected.messages["orders"] = Message(html="<b>سفارش</b>", plain="سفارش")
    assert Appearance.model_validate(data) == expected
    assert migration.refresh(data) == ("", "")
    assert migration.refresh({}) == ("", "")


def test_display_defaults_have_no_vowel_marks() -> None:
    import re

    assert not re.search(r"[\u064b-\u065f\u0670]", Appearance().model_dump_json())
