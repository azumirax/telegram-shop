import asyncio
from datetime import UTC, datetime
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from test_bot import MANAGER, OWNER, ChatApp, customer_store

from app import ton_admin
from app.appearance import Appearance
from app.bot import ton_management
from app.ton_pricing import NANO, Pricing
from app.ton_reports import Summary
from app.ton_sales import Stock
from app.ton_settings import TonSettings, Versioned

pytestmark = pytest.mark.usefixtures(customer_store.__name__)
_POLICY = TonSettings(
    pricing=Pricing(
        min_nano=1,
        max_nano=NANO,
        markup_bps=500,
        min_profit_toman=200,
        max_fee_toman=2000,
        quote_seconds=120,
        max_age_seconds=300,
    ),
    sale_enabled=True,
    deposit_enabled=True,
    deposit_min_nano=1,
    deposit_max_nano=NANO,
)
_SAVED = Versioned(3, _POLICY)
_SUMMARY = Summary(
    Stock(2 * NANO, 900000, NANO), NANO, False, 1, 333000, 0, 0, 0, 0, 0, 0
)


@pytest.fixture
def owner(monkeypatch: pytest.MonkeyPatch) -> ChatApp:
    chat = ChatApp()
    monkeypatch.setattr(chat.store, "trial_owner_id", OWNER, raising=False)
    monkeypatch.setattr(ton_management, "settings_for", AsyncMock(return_value=_SAVED))
    monkeypatch.setattr(ton_management, "summary", AsyncMock(return_value=_SUMMARY))
    monkeypatch.setattr(
        ton_admin, "deposits", AsyncMock(return_value=ton_admin.Page([], 0))
    )
    return chat


async def _open(chat: ChatApp) -> None:
    await chat.say(chat.store.snap.appearance.buttons["manage"].label)
    await chat.clicks("ton_admin")
    assert "ta_pause" in chat.actions()


def test_suspension_requires_reason_version_and_owner(
    owner: ChatApp, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario() -> None:
        c = owner
        save = AsyncMock()
        monkeypatch.setattr(ton_management, "change_settings", save)
        await _open(c)
        await c.clicks("ta_pause")
        await c.say(" ")
        assert "ta_stop" not in c.actions()
        await c.say("اختلال موقت شبکه")
        assert c.dialog.ton_admin == "confirm"
        assert not save.called
        stale = c.tap("ta_stop")
        await c.clicks("ta_cancel")
        await c.feed(stale)
        assert not save.called and not c.dialog.ton_admin_reason
        await c.clicks("ta_stock", "ta_pause")
        await c.say("بررسی هزینه")
        monkeypatch.setattr(
            ton_management,
            "settings_for",
            AsyncMock(return_value=Versioned(4, _POLICY)),
        )
        await c.clicks("ta_stop")
        assert not save.called
        await c.clicks("ta_back", "ton_admin", "ta_pause")
        await c.say("توقف آزمایشی")
        first, second = c.tap("ta_stop"), c.tap("ta_stop")
        await c.feed(first)
        await c.feed(second)
        save.assert_awaited_once_with(
            c.store,
            OWNER,
            4,
            _POLICY.model_copy(update={"sale_enabled": False}),
            "توقف آزمایشی",
            confirmed=True,
        )
        assert not c.dialog.ton_admin_reason

    asyncio.run(scenario())


def test_receipt_lookup_never_switches_transfer(
    owner: ChatApp, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario() -> None:
        c = owner
        row = ton_admin.OrderRow(
            uuid4(),
            "unknown",
            datetime.now(UTC),
            NANO,
            500000,
            uuid4(),
            None,
            None,
            None,
            None,
            None,
            None,
        )
        orders = AsyncMock(return_value=ton_admin.Page([row], 2))
        monkeypatch.setattr(ton_admin, "orders", orders)
        await _open(c)
        await c.clicks("ta_orders", "ta_pending")
        assert "ta_copy" not in c.actions() and "ta_next" in c.actions()
        await c.clicks("ta_check")
        assert orders.await_args_list[-1].kwargs["q"] == str(row.id)
        await c.clicks("ta_find")
        await c.say("1234")
        assert c.dialog.ton_admin.startswith("find:")
        await c.say(str(row.id))
        assert orders.await_args_list[-1].kwargs["q"] == str(row.id)
        await c.clicks("ta_back")
        tx = "a" * 64
        issue = ton_admin.DepositRow(
            tx, uuid4(), "amount", datetime.now(UTC), 1, 2, 100, None
        )
        deposits = AsyncMock(return_value=ton_admin.Page([issue], 1))
        monkeypatch.setattr(ton_admin, "deposits", deposits)
        await c.clicks("ta_issues", "ta_check")
        assert deposits.await_args_list[-1].kwargs["q"] == tx
        await c.clicks("ta_back", "ta_editor", "messages", "texts:ton_admin")
        assert c.dialog.page == "texts"

    asyncio.run(scenario())


def test_non_owner_and_unbound_routes(
    owner: ChatApp, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario() -> None:
        c = ChatApp(MANAGER)
        await c.say(c.store.snap.appearance.buttons["manage"].label)
        assert "ton_admin" not in c.actions()
        monkeypatch.setattr(owner.store, "trial_owner_id", 0)
        await owner.say(owner.store.snap.appearance.buttons["manage"].label)
        await owner.clicks("ton_admin")
        assert set(owner.actions()) == {"ta_back"}

    asyncio.run(scenario())


def test_legacy_appearance_keeps_owner_changes() -> None:
    old = Appearance().model_dump()
    old["messages"]["welcome"] = {"plain": "سلام", "html": "سلام"}
    for k in list(old["buttons"]):
        if k.startswith(
            ("ton_", "ta_", "label_ton_", "label_ta_", "messages_ton", "buttons_ton")
        ):
            del old["buttons"][k]
    for k in list(old["messages"]):
        if k.startswith(("ton_", "ta_")):
            del old["messages"][k]
    loaded = Appearance.model_validate(old)
    assert loaded.messages["welcome"].plain == "سلام"
    assert loaded.buttons["ton_confirm"].color == "success"
    assert loaded.buttons["ta_pause"].color == "danger"
