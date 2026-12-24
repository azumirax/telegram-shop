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
    # 0003 باید همان متن نسخه دوم را بنویسد، حتی با تغییر پیش‌فرض نسخه جاری.
    for k, (_, new) in migration._MESSAGES.items():
        expected.messages[k] = Message(html=new, plain=new)
    expected.buttons["topup"].color = "danger"
    expected.messages["orders"] = Message(html="<b>سفارش</b>", plain="سفارش")
    assert Appearance.model_validate(data) == expected
    assert migration.refresh(data) == ("", "")
    assert migration.refresh({}) == ("", "")


def test_legacy_and_partial_catalogs_gain_only_missing_new_buttons() -> None:
    old = Appearance().model_dump()
    buttons = old["buttons"]
    buttons["guide"]["title"] = "راهنمای من"
    old["messages"]["account"] = {"html": "حساب من", "plain": "حساب من"}
    for key in list(buttons):
        if buttons[key]["group"] in ("payments", "identity"):
            del buttons[key]
    restored = Appearance.model_validate(old)
    assert restored.buttons["guide"].title == "راهنمای من"
    assert restored.messages["account"].plain == "حساب من"
    assert restored.buttons["verify_phone"].label == "📱 تایید شماره"
    assert restored.buttons["cancel_invoice"].color == "danger"
    restored.buttons["card"].title = "روش کارت"
    partial = restored.model_dump()
    del partial["buttons"]["retry"]
    assert Appearance.model_validate(partial) == restored
    assert Appearance().buttons["card"].title == "کارت به کارت"
    assert "retry" not in buttons
    del buttons["guide"]
    with pytest.raises(ValueError):
        Appearance.model_validate(old)


def test_new_buttons_stay_out_of_role_keyboards() -> None:
    app = Appearance()
    app.buttons["get_card"].group = "main"
    with pytest.raises(ValueError):
        Appearance.model_validate(app.model_dump())
    assert "از کیبورد پایین «افزایش موجودی»" in app.messages["guide"].plain


def test_display_defaults_have_no_vowel_marks() -> None:
    import re

    assert not re.search(r"[\u064b-\u065f\u0670]", Appearance().model_dump_json())
