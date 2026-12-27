"""بررسی مدیریت با دیسپچر اصلی تلگرام و گزارش و سفارش ساختگی."""

import asyncio
from dataclasses import replace
from datetime import UTC, datetime
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from test_bot import MANAGER, OWNER, ChatApp, customer_store

from app.bot import service_management as admin
from app.service_settings import Service, ServiceSettings, Versioned

pytestmark = pytest.mark.usefixtures(customer_store.__name__)
_CURRENT = Versioned(
    2,
    ServiceSettings(
        enabled=True,
        stock=1200,
        min_units=1,
        max_units=12,
        unit_cost=1000,
        markup_toman=300,
        fee=100,
        max_fee_toman=200,
    ),
    True,
)
_AT = datetime(2026, 12, 27, 9, 30, tzinfo=UTC)


@pytest.fixture
def owner(monkeypatch: pytest.MonkeyPatch) -> ChatApp:
    chat = ChatApp()
    chat.store.snap = replace(chat.store.snap, trial_owner_id=OWNER)
    monkeypatch.setattr(chat.store, "trial_owner_id", OWNER, raising=False)
    monkeypatch.setattr(admin, "settings_for", AsyncMock(return_value=_CURRENT))
    info = admin.Overview(_CURRENT, 1100, 70, 30, 1, 2, _AT)
    monkeypatch.setattr(admin, "_overview", AsyncMock(return_value=info))
    chat.worker.panel_url = "https://panel.example/admin/"
    return chat


async def _open(c: ChatApp, service: Service) -> None:
    await c.say(c.store.snap.appearance.buttons["manage"].label)
    await c.clicks("service_admin", "sa_" + service)
    assert "sa_orders" in c.actions()


@pytest.mark.parametrize("service", ["stars", "premium", "gift", "boost", "reaction"])
def test_each_service_uses_own_panel_stock_and_editor(
    owner: ChatApp, service: Service, monkeypatch: pytest.MonkeyPatch
) -> None:
    if service == "gift":
        single = replace(
            _CURRENT, value=_CURRENT.value.model_copy(update={"max_units": 1})
        )
        monkeypatch.setattr(
            admin,
            "_overview",
            AsyncMock(return_value=admin.Overview(single, 1100, 70, 30, 1, 2, _AT)),
        )

    async def scenario() -> None:
        await _open(owner, service)
        assert owner.bot.inline
        buttons = [b for row in owner.bot.inline.inline_keyboard for b in row]
        assert any(
            b.url == owner.worker.panel_url + "#services/" + service for b in buttons
        )
        assert "۱٬۱۰۰" in (owner.bot.edits[-1].text or "")
        await owner.clicks("sa_stock")
        expected = "۳٬۳۰۰" if service == "premium" else "۱٬۳۰۰"
        assert expected in (owner.bot.edits[-1].text or "")
        await owner.clicks(
            "service_admin_back",
            "service_admin_editor",
            "messages",
            "texts:service_admin",
        )
        assert owner.dialog.page == "texts"

    asyncio.run(scenario())


def test_pause_does_not_replace_settings_or_run_twice(
    owner: ChatApp, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario() -> None:
        change = AsyncMock()
        monkeypatch.setattr(admin, "change_settings", change)
        await _open(owner, "stars")
        await owner.clicks("service_admin_pause")
        for invalid in [" ", "trial_" + "1" * 32, "a\nb", "x" * 161]:
            await owner.say(invalid)
            assert not owner.dialog.service_admin_reason
            assert "service_admin_confirm" not in owner.actions()
        await owner.say("بررسی سفارش‌ها")
        stale = owner.tap("service_admin_confirm")
        await owner.clicks("service_admin_cancel")
        await owner.feed(stale)
        assert not change.called and not owner.dialog.service_admin_reason
        await owner.clicks("service_admin_pause")
        await owner.say("بررسی هزینه")
        first, second = (
            owner.tap("service_admin_confirm"),
            owner.tap("service_admin_confirm"),
        )
        await owner.feed(first)
        await owner.feed(second)
        change.assert_awaited_once_with(
            owner.store,
            OWNER,
            "stars",
            2,
            _CURRENT.value.model_copy(update={"enabled": False}),
            "بررسی هزینه",
            confirmed=True,
            data_key=owner.worker.customer.data_key,
        )
        assert not owner.dialog.service_admin_reason and "sa_pending" in owner.actions()

    asyncio.run(scenario())


def test_stale_settings_and_revoked_access(
    owner: ChatApp, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario() -> None:
        change = AsyncMock()
        monkeypatch.setattr(admin, "change_settings", change)
        await _open(owner, "gift")
        await owner.clicks("service_admin_pause")
        await owner.say("خطای ارتباط")
        monkeypatch.setattr(
            admin, "settings_for", AsyncMock(return_value=replace(_CURRENT, revision=3))
        )
        await owner.clicks("service_admin_confirm")
        assert not owner.dialog.service_admin_reason and not change.called
        manager = ChatApp(MANAGER)
        manager.store.snap = replace(manager.store.snap, trial_owner_id=OWNER)
        await manager.say(manager.store.snap.appearance.buttons["manage"].label)
        assert "service_admin" not in manager.actions()
        await _open(owner, "gift")
        monkeypatch.setattr(owner.store, "trial_owner_id", 0)
        await owner.clicks("service_admin_pause")
        assert set(owner.actions()) == {"service_admin_back"}
        assert not change.called

    asyncio.run(scenario())


def test_lookup_pins_order_and_original_provider(
    owner: ChatApp, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario() -> None:
        entry = admin.Entry(
            uuid4(), "unknown", _AT, _AT, 90000, 10, 1, "trial-b", "dispatch"
        )
        fetch = AsyncMock(return_value=(entry, True))
        monkeypatch.setattr(admin, "_entry", fetch)
        await _open(owner, "reaction")
        await owner.clicks("sa_orders", "sa_pending", "sa_next")
        fetch.assert_awaited_with(owner.store, OWNER, "reaction", "unknown", 2, None)
        await owner.clicks("sa_detail")
        assert owner.bot.inline
        assert any(
            b.copy_text and b.copy_text.text == str(entry.id)
            for row in owner.bot.inline.inline_keyboard
            for b in row
        )
        assert "شبیه‌ساز دوم" in (owner.bot.edits[-1].text or "")
        owner.restart()
        fetch.return_value = (replace(entry, state="delivered"), False)
        await owner.clicks("sa_check")
        fetch.assert_awaited_with(owner.store, OWNER, "reaction", None, 1, entry.id)
        assert "sa_check" not in owner.actions()
        await owner.clicks("service_admin_back", "sa_failed", "sa_find")
        await owner.say("invalid")
        assert owner.dialog.service_admin == "find"
        fetch.return_value = (
            replace(entry, state="failed", reason="preflight_failed"),
            False,
        )
        await owner.say(str(entry.id))
        fetch.assert_awaited_with(owner.store, OWNER, "reaction", None, 1, entry.id)
        assert "sa_check" not in owner.actions()
        await owner.clicks(
            "service_admin_back",
            "service_admin_back",
            "service_admin_back",
            "service_admin_back",
        )
        assert owner.dialog.page == "manage"

    asyncio.run(scenario())


def test_closed_service_allows_lookup_without_restart_or_price(
    owner: ChatApp, monkeypatch: pytest.MonkeyPatch
) -> None:
    disabled = replace(
        _CURRENT, value=_CURRENT.value.model_copy(update={"enabled": False})
    )
    info = admin.Overview(disabled, 0, 30, 40, 1, 1, _AT)
    monkeypatch.setattr(admin, "_overview", AsyncMock(return_value=info))
    monkeypatch.setattr(admin, "_entry", AsyncMock(return_value=(None, False)))

    async def scenario() -> None:
        await _open(owner, "premium")
        assert "service_admin_pause" not in owner.actions()
        await owner.clicks("sa_stock")
        assert "قیمت فروش" not in (owner.bot.edits[-1].text or "")
        await owner.clicks("service_admin_back", "sa_orders", "sa_failed")
        assert "sa_detail" not in owner.actions()
        assert "sa_find" in owner.actions()

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "available,fee,warning", [(0, 0, "sa_short"), (30, 300, "sa_no_price")]
)
def test_invalid_sample_never_displays_price(
    available: int, fee: int, warning: str
) -> None:
    app = ChatApp().store.snap.appearance
    value = _CURRENT.value.model_copy(update={"fee": fee, "max_fee_toman": fee})
    summary = admin.Overview(replace(_CURRENT, value=value), available, 0, 0, 0, 0, _AT)
    stock = admin._summary(app, "استارز", "stars", summary, "", True)
    assert app.messages[warning].plain in stock.plain
    assert app.messages["sa_price"].plain not in stock.plain
