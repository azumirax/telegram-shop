"""Exercise live catalogs, role checks and the two renderers without Telegram or stores."""

import ast
import re
from datetime import UTC, datetime
from pathlib import Path

import pytest
from aiogram.types import (
    Chat,
    InputRichBlockExpandableBlockQuotation,
    MessageEntity,
)
from aiogram.types import Message as Incoming

from app.access import AccessPolicy, Permission
from app.appearance import (
    BUTTONS,
    MESSAGE_GROUP,
    MESSAGES,
    Appearance,
    Message,
    optional_fields,
    required_fields,
    system,
    validate_message,
)
from app.bot.dialog import Dialog, keyboard
from app.bot.payment_views import heading, line
from app.bot.telegram import inline, rich
from app.bot.verification import Book
from app.bot.views import View, render, unavailable
from app.rules import Rules
from app.shop import Snapshot


def _snap(*grants: Permission) -> Snapshot:
    return Snapshot(
        1, AccessPolicy(1, 2, frozenset(grants)), "هما", Appearance(), "مالک", "مدیر"
    )


def _incoming(text: str, *entities: MessageEntity) -> Incoming:
    return Incoming(
        message_id=1,
        date=datetime.now(UTC),
        chat=Chat(id=1, type="private"),
        text=text,
        entities=list(entities),
    )


def _actions(v: View) -> set[str]:
    assert v.blocks and v.text
    assert all(
        len(("123456789012:" + b.action).encode()) <= 64 for row in v.keys for b in row
    )
    return {b.action for row in v.keys for b in row if not b.url}


@pytest.mark.parametrize(
    "family,selector,entry,defaults",
    [
        ("messages", "texts:", "message:", set(MESSAGES)),
        ("buttons", "catalog:", "button:", set(BUTTONS)),
    ],
)
def test_all_items_reachable_through_current_paged_editor(
    family: str,
    selector: str,
    entry: str,
    defaults: set[str],
) -> None:
    snap = _snap()
    app = snap.appearance
    d = Dialog(page="manage")
    for cmd in ("settings", "appearance", family):
        assert cmd in _actions(render(d, snap, 1, "سارا", ""))
        d.act(cmd, app)
    groups = _actions(render(d, snap, 1, "سارا", ""))
    seen = set()
    for group in groups:
        if not group.startswith(selector):
            continue
        d.act(group, app)
        while True:
            view = render(d, snap, 1, "سارا", "")
            options = _actions(view)
            assert sum(map(len, view.keys)) <= 100
            assert rich(view, "id").blocks and inline(view, "id", True).inline_keyboard
            for option in options:
                if option.startswith(entry):
                    key = option.removeprefix(entry)
                    assert key not in seen
                    seen.add(key)
            next_page = f"catalog_page:{d.catalog_page + 1}"
            if next_page not in options:
                break
            d.act(next_page, app)
        d.act("back", app)
        assert d.page == family
    assert seen == defaults


def test_all_templates_render_only_with_authorized_variables() -> None:
    for key, template in MESSAGES.items():
        validate_message(key, template)
        assert MESSAGE_GROUP[key]
        assert not optional_fields(key) & required_fields(key)
        m = template.sample("هما")
        assert not re.search(r"\{[a-z_]+\}", m.plain + m.html), key
        v = View(m.html, plain=m.plain)
        assert v.blocks and rich(v, "abc").is_rtl
        if required_fields(key):
            with pytest.raises(ValueError):
                validate_message(
                    key,
                    Message(
                        html=template.html, plain="جایگزین ناقص", custom_plain=True
                    ),
                )
            with pytest.raises(ValueError):
                validate_message(
                    key,
                    Message(html="متن ناقص", plain=template.plain, custom_plain=True),
                )


def test_premium_header_caption_variables_and_editable_replacement() -> None:
    snap = _snap()
    app = snap.appearance
    d = Dialog(page="manage")
    for cmd in (
        "settings",
        "appearance",
        "messages",
        "texts:captions",
        "message:notice_photo",
    ):
        assert cmd in _actions(render(d, snap, 1, "سارا", ""))
        d.act(cmd, app)
    fields = sorted(required_fields(d.key))
    assert {"amount", "reference", "uid"} <= set(fields)
    prompt = render(d, snap, 1, "سارا", "")
    assert all("{" + k + "}" in prompt.plain for k in fields)
    values = " ".join("{" + k + "}" for k in fields)
    d.input(_incoming(values.replace("{reference}", "")))
    assert (
        d.page == "message"
        and d.hint == "missing_fields"
        and d.hint_fields == ["reference"]
    )
    d.input(_incoming(values + " {phone}"))
    assert (
        d.page == "message" and d.hint == "extra_fields" and d.hint_fields == ["phone"]
    )
    d.input(
        _incoming(
            "⭐ رسید\n" + values,
            MessageEntity(
                type="custom_emoji", offset=0, length=1, custom_emoji_id="123456"
            ),
        )
    )
    assert d.page == "preview"
    preview = render(d, snap, 1, "سارا", "")
    assert preview.blocks and isinstance(
        preview.blocks[-1], InputRichBlockExpandableBlockQuotation
    )
    assert '"custom_emoji_id":"123456"' in rich(preview, "id").model_dump_json()
    assert "H-2754" in preview.plain
    d.act("back", app)
    d.act("plain", app)
    d.input(_incoming("نسخه جایگزین"))
    assert d.hint == "missing_fields" and d.page == "plain"
    d.input(_incoming("نسخه جایگزین " + values))
    assert d.draft and d.page == "preview"
    draft = Appearance.model_validate_json(d.draft.model_dump_json())
    stored = draft.messages["notice_photo"]
    assert stored.custom_plain and stored.plain.startswith("نسخه جایگزین")
    assert "tg-emoji" in stored.html and not app.messages["notice_photo"].custom_plain
    result = stored.render("", "", **{k: "<b>نمونه</b>" for k in fields})
    assert "&lt;b&gt;" in result.html and "<b>نمونه</b>" in result.plain
    d.act("back", app)
    assert render(d, snap, 1, "سارا", "").accepts("auto_plain")
    d.act("auto_plain", app)
    assert d.draft and not d.draft.messages[d.key].custom_plain
    assert d.draft.messages[d.key].plain == stored.source


def test_join_toasts_upgrade_legacy_catalog_without_overwriting_custom_text() -> None:
    old = Appearance().model_dump()
    for key in ("acct_not_joined", "acct_join_retry"):
        del old["messages"][key]
        del old["buttons"]["label_" + key]
    old["messages"]["acct_join"] = {"plain": "راهنمای من", "html": "راهنمای من"}
    restored = Appearance.model_validate(old)
    assert system(restored, "acct_join") == "راهنمای من"
    assert system(restored, "acct_not_joined") == "شما هنوز عضو نشدید"
    assert system(restored, "acct_join_retry") != system(restored, "acct_not_joined")
    for key in ("acct_not_joined", "acct_join_retry"):
        assert restored.buttons["label_" + key] == BUTTONS["label_" + key]
        text = "آ" * 200
        validate_message(key, Message(html=text, plain=text))
        with pytest.raises(ValueError):
            validate_message(key, Message(html=text + "ب", plain=text + "ب"))


def test_system_and_short_responses_use_the_same_stored_catalog() -> None:
    snap = _snap()
    app = snap.appearance
    current = Message(html="<b>پیام آزمایشی</b>", plain="نسخه ساده", custom_plain=True)
    for key in (
        "stale",
        "unavailable",
        "saving",
        "load_error",
        "kyc_bank_warning",
        "pay_zero",
        "pay_lower",
    ):
        app.messages[key] = current
    assert system(app, "unavailable") == system(app, "saving") == "نسخه ساده"
    with pytest.raises(ValueError):
        validate_message("stale", Message(html="الف" * 90, plain="الف" * 90))
    view = render(Dialog(hint="stale"), snap, 1, "سارا", "")
    assert view.text.startswith(current.html) and view.plain.startswith(current.plain)
    assert unavailable(app).plain == current.plain
    assert current.plain in Book(snap, Rules()).form("card").plain
    v = heading(app, "pay_zero")
    line(v, app, "pay_lower")
    assert v.plain == current.plain + "\n" + current.plain
    assert "پیام آزمایشی" in rich(v, "id").model_dump_json()


def test_each_financial_permission_has_its_own_route() -> None:
    for granted, other in (
        ("receipt_queue", "manual_credit"),
        ("manual_credit", "receipt_queue"),
    ):
        permission = (
            Permission.REVIEW_RECEIPT
            if granted == "receipt_queue"
            else Permission.MANUAL_CREDIT
        )
        snap = _snap(permission)
        a = snap.appearance
        assert keyboard(a, True, editor=True) == [*keyboard(a, False), ["manage"]]
        manage = _actions(render(Dialog(page="manage"), snap, 2, "مدیر", ""))
        assert {granted, "settings", "panel", "home"} == manage and other not in manage
        settings = render(Dialog(page="settings"), snap, 2, "مدیر", "")
        assert not settings.accepts("appearance")
        assert "appearance" not in _actions(
            render(Dialog(page="manage"), snap, 1, "مالک", "")
        )
        assert not Dialog(page="finance").editing and not Dialog(page="payment").editing
    fresh = Dialog(
        page="finance",
        finance_step="review",
        finance_amount=100,
        finance_user=105,
        finance_data="encrypted",
        finance_page=2,
        history_page=4,
    )
    fresh.start()
    assert fresh == Dialog()


def test_bot_output_has_no_unregistered_persian_literals() -> None:
    # Test direct captions and short toasts too, including new handlers added later.
    root = Path(__file__).resolve().parents[1] / "app"
    for source in [
        *(root / "bot").glob("*.py"),
        root / "notifications.py",
        root / "receipt_delivery.py",
    ]:
        tree = ast.parse(source.read_text(encoding="utf-8"))
        docs = {
            node.value
            for node in ast.walk(tree)
            if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant)
        }
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Constant)
                and node not in docs
                and isinstance(node.value, str)
            ):
                assert not re.search(r"[آ-غف-يپچژکگی]{2,}", node.value), (
                    f"{source.name}:{node.lineno}"
                )
