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


def test_saved_appearance_gains_identity_templates_and_protected_actions() -> None:
    from app.appearance import KYC_MESSAGES, MESSAGES

    old = Appearance().model_dump()
    for key in KYC_MESSAGES:
        old["messages"].pop(key)
    for key in tuple(old["buttons"]):
        if key.startswith("kyc_"):
            del old["buttons"][key]
    old["messages"]["account"] = {"plain": "حساب من", "html": "حساب من"}
    restored = Appearance.model_validate(old)
    assert restored.messages["account"].plain == "حساب من"
    assert restored.messages["kyc_pledge_text"] == MESSAGES["kyc_pledge_text"]
    assert restored.buttons["kyc_discard"].color == "danger"
    restored.messages["kyc_pledge_text"] = Message(
        plain="متن تازه", html="<b>متن تازه</b>"
    )
    assert Appearance.model_validate_json(restored.model_dump_json()) == restored
    restored.buttons["kyc_submit"].group = "main"
    with pytest.raises(ValueError):
        Appearance.model_validate(restored.model_dump())


def test_kyc_variables_cannot_leak_into_other_templates_or_be_lost() -> None:
    app = Appearance()
    app.messages["welcome"] = Message(html="{reason}", plain="{reason}")
    with pytest.raises(ValueError):
        Appearance.model_validate(app.model_dump())
    app = Appearance()
    app.messages["kyc_pending"] = Message(html="در صف بررسی", plain="در صف بررسی")
    with pytest.raises(ValueError):
        Appearance.model_validate(app.model_dump())


def test_back_defaults_survive_old_settings_and_personal_colors() -> None:
    from aiogram.types import InputRichBlockButtons

    from app.appearance import BACK_ACTIONS
    from app.bot.dialog import Dialog
    from app.bot.telegram import _key, inline, rich
    from app.bot.views import View, choice

    old = Appearance().model_dump()
    for key in BACK_ACTIONS:
        old["buttons"][key]["color"] = (
            "primary" if key == "ton_buy_again" else "default"
        )
    old["buttons"].pop("ton_copy_address")
    old["buttons"]["ton_copy_quantity"] = old["buttons"]["ton_back"].copy()
    original = Appearance.model_validate(old)
    assert original.buttons["ton_copy_address"].title == "کپی آدرس"
    assert "ton_copy_quantity" not in original.buttons
    for key in BACK_ACTIONS:
        b = original.buttons[key]
        assert b.color == "danger"
        v = View("فاکتور", keys=[[choice(b, key)]])
        for simple in (False, True):
            assert _key(b, simple).style == "danger"
            assert inline(v, "id", simple).inline_keyboard[0][0].style == "danger"
        blocks = rich(v, "id").blocks
        assert blocks and isinstance(blocks[-1], InputRichBlockButtons)
        assert blocks[-1].buttons[0].style == "danger"
    assert original.buttons["cancel"].color == "default"
    assert original.buttons["ton_confirm"].color == "success"
    assert original.buttons["ton_cancel"].color == "danger"
    d = Dialog(page="color", target="back", draft=original)
    d._edit("paint", "default")
    original.buttons["ta_back"].color = "success"
    saved = Appearance.model_validate_json(original.model_dump_json())
    assert saved.buttons["back"].color == "default"
    assert saved.buttons["ta_back"].color == "success"


def test_refresh_only_default_greeting_and_invoice_action() -> None:
    original = Appearance().model_dump()
    old = "<b>سلام {first_name}، به فروشگاه {shop_name} خوش اومدی!</b> 👋\nیکی از گزینه‌های پایین رو انتخاب کن."
    original["messages"]["welcome"] = {
        "html": old,
        "plain": old.replace("<b>", "").replace("</b>", ""),
    }
    original["messages"].pop("welcome_guest")
    original["buttons"].pop("label_welcome_guest")
    original["buttons"]["ton_new"]["title"] = "ساخت فاکتور تازه"
    app = Appearance.model_validate(original)
    assert app.messages["welcome"] == Appearance().messages["welcome"]
    assert app.buttons["ton_new"].title == "واریز مجدد"
    app.messages["welcome"] = Message(html="سلام", plain="سلام")
    app.buttons["ton_new"].title = "فاکتور جدید من"
    assert Appearance.model_validate_json(app.model_dump_json()) == app


def test_upgrade_packed_label_columns_preserves_previous_layout() -> None:
    # Rebuild the saved phase-four label coordinates from before the countdown.
    data = Appearance().model_dump()
    buttons = data["buttons"]
    for key in list(data["messages"]):
        if key in {"ton_remaining", "ton_minutes", "ton_timeout"} or key.startswith(
            "welcome_"
        ):
            del data["messages"][key]
            del buttons["label_" + key]
    for i, key in enumerate(data["messages"]):
        row, col = divmod(i % 396, 4)
        buttons["label_" + key].update(row=row + 1, position=col + 1 + 4 * (i // 396))
    buttons["label_ton_progress"]["title"] = "عنوان سفارشی"
    updated = Appearance.model_validate(data)
    for key, spec in buttons.items():
        if key.startswith("label_"):
            assert updated.buttons[key].model_dump() == spec
    assert "label_ton_timeout" in updated.buttons
    assert Appearance.model_validate_json(updated.model_dump_json()) == updated


@pytest.mark.parametrize("original", ["✅ تحویل انجام شد", "سفارش شما انجام شد"])
def test_direct_completion_migrates_only_original_catalog_text(original: str) -> None:
    from app.appearance import Message

    old = Appearance().model_dump()
    old["messages"]["fg_live_receipt"] = Message(
        html=original, plain=original
    ).model_dump()
    assert (
        Appearance.model_validate(old).messages["fg_live_receipt"].plain
        == "سفارش انجام شد"
    )
    saved = "سفارش تکمیل شده"
    old["messages"]["fg_live_receipt"] = Message(html=saved, plain=saved).model_dump()
    assert Appearance.model_validate(old).messages["fg_live_receipt"].plain == saved
