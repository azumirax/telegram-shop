"""ورودی واقعی دیسپچر تلگرام با داده شامل فقط سفارش‌های ساختگی."""

import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from pydantic import SecretStr
from receipt_checks import assert_receipt
from test_bot import OWNER, ChatApp, customer_store

from app import orders, wallet
from app.appearance import BUTTONS, MESSAGE_GROUP, MESSAGES
from app.bot import fragment_customer, service_customer
from app.bot.dialog import Dialog
from app.bot.views import Option, View, choice
from app.customers import CustomerAction
from app.fragment_notice_text import NOTICE_TEXT
from app.fragment_policy import KINDS, Limits, Policy, Version
from app.fragment_sales import Offer, Sale, _invoice
from app.fragment_source import STARS_GIVEAWAY_PACKAGES, Kind, Product
from app.fragment_text import FRAGMENT_TEXT
from app.orders import Order, Stage
from app.shop import ConflictError

pytestmark = pytest.mark.usefixtures(customer_store.__name__)


class Trial:
    customer_owner = 0
    sandbox = True

    def authorize(self, a: CustomerAction) -> None:
        assert a.profile.trial

    def __init__(self, m: pytest.MonkeyPatch):
        self.c = ChatApp()
        self.c.store.snap = replace(self.c.store.snap, trial_owner_id=OWNER)
        m.setattr(self.c.store, "trial_owner_id", OWNER, raising=False)
        self.c.store.verified = self.c.store.trial = True
        self.c.worker.customer.data_key = SecretStr("ac" * 32)
        self.funds = 1000000
        self.clock = datetime.now(UTC)
        self.confirmations = 0
        self.transferred = False
        self.incomplete = False
        self.blocked = False
        self.sales: dict[UUID, Sale] = {}
        p = Limits(
            enabled=True,
            min_units=1,
            max_units=25000,
            markup_bps=100,
            markup_toman=0,
            max_fee_toman=500,
            min_profit_toman=0,
            quote_seconds=120,
        )
        self.version = Version(
            1,
            Policy(
                order_nano=100000,
                auto_nano=1000,
                minute_nano=100000,
                hour_nano=100000,
                day_nano=100000,
                drift_bps=5,
                failures=2,
                window_seconds=90,
                warn_bps=7500,
                products=dict.fromkeys(KINDS, p),
            ),
            False,
            "",
        )
        m.setattr(
            fragment_customer,
            "current",
            AsyncMock(side_effect=lambda db, **kwargs: self.version),
        )
        m.setattr(fragment_customer, "tracking", self.track)
        m.setattr(fragment_customer, "history", self.history)
        m.setattr(
            service_customer,
            "menu_rows",
            AsyncMock(return_value=[[Option("sv_buy_stars", "تکراری")]]),
        )
        m.setattr(wallet, "statement", self.statement)
        m.setattr(wallet, "_now", AsyncMock(side_effect=lambda db: self.clock))
        m.setattr("app.bot.customer.Sales", lambda _: self)
        m.setattr(orders, "cancel", self.cancel)
        m.setattr(orders, "expire", self.expire)

    async def statement(self, a: CustomerAction, *, sandbox: bool) -> wallet.Statement:
        assert a.profile.trial and sandbox
        return wallet.Statement(self.funds, self.funds, self.funds, 0, 0)

    async def preview(self, a: CustomerAction, item: Product) -> int:
        assert a.profile.trial
        if self.blocked:
            raise ConflictError
        return item.amount * 50 + self.version.revision

    async def issue(self, a: CustomerAction, key: UUID, item: Product) -> Sale:
        assert key not in self.sales
        order = Order(
            key,
            OWNER,
            True,
            "fragment_" + item.kind,
            await self.preview(a, item),
            uuid4(),
            self.clock,
            self.clock + timedelta(seconds=120),
            Stage.QUOTED,
        )
        sale = Sale(
            order,
            item,
            self.version.revision,
            Offer(1000, 1, 2, 100),
            _invoice(item, order.payment_id, 1000, order.expires_at, 2),
            False,
        )
        self.sales[key] = sale
        return sale

    async def read(self, a: CustomerAction, key: UUID) -> Sale:
        assert a.profile.trial
        if key not in self.sales:
            raise PermissionError
        return self.sales[key]

    def move(self, key: UUID, state: Stage) -> Stage:
        sale = self.sales[key]
        self.sales[key] = replace(
            sale,
            order=replace(sale.order, state=state),
            needs_approval=state == Stage.RESERVED and bool(sale.product.winners),
        )
        return state

    async def confirm(self, a: CustomerAction, key: UUID) -> Stage:
        assert (await self.read(a, key)).order.state == Stage.QUOTED
        if self.blocked:
            raise ConflictError
        self.confirmations += 1
        return self.move(key, Stage.RESERVED)

    async def expire(self, a: CustomerAction, order: Order) -> Stage:
        return self.move(order.id, Stage.EXPIRED)

    async def cancel(self, a: CustomerAction, key: UUID) -> Stage:
        return self.move(key, Stage.CANCELLED)

    async def track(self, a: CustomerAction, key: UUID) -> dict[str, object]:
        sale = await self.read(a, key)
        return {
            "at": self.clock,
            "transferred": self.transferred,
            "receipt": b"x" * 32,
            "paid": 0 if self.incomplete else sale.order.total,
            "balance_after": self.funds - sale.order.total,
        }

    async def history(
        self, a: CustomerAction, page: int
    ) -> tuple[list[tuple[UUID, str, int, str]], bool]:
        assert a.profile.trial
        return [
            (key, s.product.kind, s.order.total, s.order.state.value)
            for key, s in self.sales.items()
            if s.order.state in fragment_customer._ACCEPTED
        ], False

    async def choose(self, k: Kind) -> None:
        c = self.c
        await c.say(BUTTONS["services"].label)
        assert "sv_buy_stars" not in c.actions()
        if k.startswith("giveaway_"):
            await c.clicks("fg_group", "fg_buy_" + k)
            await c.say("@other")
            assert c.dialog.hint == "fg_denied"
            await c.say("@demo_channel")
            assert c.dialog.service_step == "rights"
            await c.clicks("fg_choose" if k == "giveaway_stars" else "fg_months")
            if k == "giveaway_stars":
                assert {x for x in c.actions() if x.startswith("fg_pick_")} == {
                    "fg_pick_" + str(n) for n in STARS_GIVEAWAY_PACKAGES
                }
                await c.say("۱۵۰۰۰")
                assert c.dialog.hint == "fg_invalid"
                await c.say("۱٬۵۰۰")
            else:
                await c.clicks("fg_pick_12")
            assert c.dialog.service_step == "winners"
            await c.say("۱۶" if k == "giveaway_stars" else "۲۴۰۰۱")
            assert c.dialog.hint == "fg_invalid"
            await c.clicks("fg_count_3")
        else:
            await c.clicks("fg_buy_" + k)
            await c.say("۴۹" if k == "stars" else "۵")
            assert c.dialog.hint == "fg_invalid"
            await c.clicks("fg_pick_250" if k == "stars" else "fg_pick_6")
            await c.say("@other")
            assert c.dialog.hint == "sv_invalid_target"
            if k == "stars":
                await c.clicks("sv_self")
            else:
                await c.say("@demo_user")
        assert c.dialog.service_step == "verify"
        await c.clicks("sv_quote")


@pytest.mark.parametrize(
    "item",
    [
        Product("stars", "demo_self", 250),
        Product("premium", "demo_user", 6),
        Product("giveaway_stars", "demo_channel", 1500, 3),
        Product("giveaway_premium", "demo_channel", 12, 3),
    ],
)
def test_one_order_tracking_after_pause(
    monkeypatch: pytest.MonkeyPatch, item: Product
) -> None:
    async def scenario() -> None:
        t = Trial(monkeypatch)
        c = t.c
        await t.choose(item.kind)
        key = c.dialog.service_id
        assert key and t.sales[key].product == item
        tap = c.tap("sv_confirm")
        await c.feed(tap)
        if item.winners:
            assert MESSAGES["fg_pending"].plain in (c.bot.edits[-1].text or "")
        await c.feed(tap)
        assert t.confirmations == 1
        await c.clicks("sv_track")
        t.move(key, Stage.UNKNOWN)
        t.version = replace(t.version, paused=True)
        await c.clicks("fg_check")
        assert c.dialog.service_step == "unknown" and "sv_confirm" not in c.actions()
        t.transferred = True
        await c.clicks("fg_check")
        assert MESSAGES["fg_paid"].plain in (c.bot.edits[-1].text or "")
        assert c.dialog.service_step == "unknown"
        t.move(key, Stage.DELIVERED)
        await c.clicks("fg_check")
        assert c.dialog.service_step == "receipt"
        text = c.bot.edits[-1].text or ""
        assert_receipt(c, key, t.sales[key].order.total, b"x" * 32)
        assert text.count(str(key)) == 1
        assert "تحویل آزمایشی" in text or "خرید آزمایشی بسته" in text
        if item.winners:
            assert "مدیر کانال" in text and "شروع شد" not in text
        await c.say(BUTTONS["orders"].label)
        await c.clicks("fg_history")
        await c.say(str(uuid4()))
        assert c.dialog.hint == "sv_missing"
        await c.say(str(key))
        assert c.dialog.service_step == "receipt" and int(t.confirmations) == 1
        assert_receipt(c, key, t.sales[key].order.total, b"x" * 32)

    asyncio.run(scenario())


@pytest.mark.parametrize("k", KINDS)
def test_price_expiry_and_failure(monkeypatch: pytest.MonkeyPatch, k: Kind) -> None:
    async def scenario() -> None:
        t = Trial(monkeypatch)
        c = t.c
        await t.choose(k)
        old = c.dialog.service_id
        assert old
        monkeypatch.setattr(
            c.store, "scalar", AsyncMock(return_value=False), raising=False
        )
        t.version = replace(t.version, revision=2)
        await c.clicks("sv_confirm")
        assert "sv_renew" in c.actions() and "sv_confirm" not in c.actions()
        await c.clicks("sv_renew")
        assert t.sales[old].order.state == Stage.CANCELLED
        key = c.dialog.service_id
        t.clock += timedelta(seconds=120)
        await c.clicks("sv_confirm")
        assert key and t.sales[key].order.state == Stage.EXPIRED
        assert "sv_confirm" not in c.actions() and not t.confirmations
        await c.clicks("sv_renew", "sv_confirm")
        key = c.dialog.service_id
        assert key
        t.move(key, Stage.FAILED)
        await c.clicks("sv_track")
        assert c.dialog.service_step == "failed" and int(t.confirmations) == 1
        assert MESSAGES["sv_released"].plain in (c.bot.edits[-1].text or "")

    asyncio.run(scenario())


def test_edit_winners_low_balance_and_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def scenario() -> None:
        t = Trial(monkeypatch)
        t.funds = 1
        c = t.c
        await t.choose("giveaway_stars")
        key = c.dialog.service_id
        assert key and "sv_credit" in c.actions() and "sv_confirm" not in c.actions()
        t.funds = 1000000
        await c.clicks("sv_edit", "fg_winners", "fg_count_5", "sv_quote")
        assert t.sales[key].order.state == Stage.CANCELLED
        assert c.dialog.service_id and t.sales[c.dialog.service_id].product.winners == 5
        t.blocked = True
        await c.clicks("sv_confirm")
        assert not t.confirmations and "sv_confirm" not in c.actions()
        await c.clicks("sv_cancel")
        assert c.dialog.page == "services" and not t.confirmations

    asyncio.run(scenario())


def test_central_editor() -> None:
    assert all(MESSAGE_GROUP[key] == "service" for key in FRAGMENT_TEXT)
    assert all(MESSAGE_GROUP[key] == "service_admin" for key in NOTICE_TEXT)
    assert (
        BUTTONS["sv_confirm"].color == "success"
        and BUTTONS["sv_cancel"].color == "danger"
    )


def test_trial_credit_preserves_award_and_requires_fresh_consent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def scenario() -> None:
        t = Trial(monkeypatch)
        t.funds = 0
        c = t.c
        await t.choose("giveaway_premium")
        original = c.dialog.service_id
        assert original
        await c.clicks("sv_credit")

        def credited(a: object, d: Dialog, *args: object) -> View:
            d.ton_step = "credited"
            return View(
                "ok", keys=[[choice(BUTTONS["ton_buy_again"], "ton_buy_again")]]
            )

        monkeypatch.setattr(
            "app.bot.customer.ton_customer.process", AsyncMock(side_effect=credited)
        )
        await c.clicks("ton_deposit")
        assert c.dialog.service_id == original and set(c.actions()) == {"sv_resume"}
        t.funds = 1000000
        await c.clicks("sv_resume")
        key = c.dialog.service_id
        assert (
            key
            and key != original
            and t.sales[key].product == t.sales[original].product
        )
        assert "sv_confirm" in c.actions() and not t.confirmations

    asyncio.run(scenario())


def test_no_issue_on_unavailable_option_and_no_unmatched_receipt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def scenario() -> None:
        t = Trial(monkeypatch)
        c = t.c
        t.blocked = True
        await t.choose("giveaway_stars")
        assert not t.sales and "fg_winners" in c.actions()
        t.blocked = False
        await c.clicks("fg_winners", "fg_count_1", "sv_quote", "sv_confirm")
        key = c.dialog.service_id
        assert key
        t.move(key, Stage.DELIVERED)
        t.incomplete = True
        await c.clicks("sv_track")
        assert MESSAGES["sv_problem"].plain in (c.bot.edits[-1].text or "")
        assert (b"x" * 32).hex() not in (c.bot.edits[-1].text or "")

    asyncio.run(scenario())


def test_owner_gate_and_paused_menu(monkeypatch: pytest.MonkeyPatch) -> None:
    async def scenario() -> None:
        t = Trial(monkeypatch)
        c = t.c
        t.version = replace(t.version, paused=True)
        await c.say(BUTTONS["services"].label)
        assert not any(x.startswith("fg_") for x in c.actions())
        t.version = replace(t.version, paused=False)
        c.store.snap = replace(c.store.snap, trial_owner_id=0)
        await c.say(BUTTONS["services"].label)
        assert not any(x.startswith("fg_") for x in c.actions())

    asyncio.run(scenario())


def test_unrelated_price_edit_does_not_replace_quote(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def scenario() -> None:
        trial = Trial(monkeypatch)
        await trial.choose("stars")
        key = trial.c.dialog.service_id
        assert key
        unchanged = AsyncMock(return_value=True)
        monkeypatch.setattr(trial.c.store, "scalar", unchanged, raising=False)
        trial.version = replace(trial.version, revision=2)
        await trial.c.clicks("sv_confirm")
        assert trial.c.dialog.service_id == key and trial.confirmations == 1
        assert unchanged.await_args is not None
        assert unchanged.await_args.args[1]["kind"] == "stars"

    asyncio.run(scenario())
