"""شبیه‌سازی ورودی و خروجی ربات مشتری با خدمات ساختگی."""

import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from pydantic import SecretStr
from receipt_checks import assert_receipt
from test_bot import OWNER, ChatApp, customer_store

from app import orders, service_reports, wallet
from app.appearance import BUTTONS, MESSAGE_GROUP, Appearance
from app.bot import service_customer
from app.bot.dialog import Dialog
from app.bot.views import View, choice, render
from app.customers import CustomerAction
from app.orders import Order, Stage
from app.service_sales import Sale, Selection, price
from app.service_settings import Service, ServiceSettings, Versioned
from app.shop import ConflictError

pytestmark = pytest.mark.usefixtures(customer_store.__name__)


class Demo:
    def __init__(self, m: pytest.MonkeyPatch, k: Service) -> None:
        self.c = ChatApp()
        self.c.store.snap = replace(self.c.store.snap, trial_owner_id=OWNER)
        m.setattr(self.c.store, "trial_owner_id", OWNER, raising=False)
        self.c.store.verified = self.c.store.trial = True
        self.c.worker.customer.data_key = SecretStr("ac" * 32)
        self.k = k
        self.p = ServiceSettings(
            enabled=True,
            max_units=1 if k == "gift" else 1000,
            unit_cost=2500,
            stock=1000,
            markup_toman=250,
        )
        self.revision = 1
        self.funds = 1000000
        self.reserved = 0
        self.clock = datetime.now(UTC)
        self.sales: dict[UUID, Sale] = {}
        self.sold_out = False
        m.setattr("app.bot.fragment_customer.menu_rows", AsyncMock(return_value=[]))
        m.setattr(service_customer, "load_settings", self.settings)
        m.setattr(wallet, "statement", self.statement)
        m.setattr(wallet, "_now", AsyncMock(side_effect=lambda db: self.clock))
        m.setattr("app.bot.customer.TrialSales", lambda _: self)
        m.setattr(service_reports, "tracking", self.track)
        m.setattr(service_reports, "history", self.history)
        m.setattr(orders, "cancel", self.cancel)
        m.setattr(orders, "expire", self.expire)

    async def settings(self, db: object, key: str) -> Versioned:
        return Versioned(
            self.revision, self.p if key == self.k else ServiceSettings(), False
        )

    async def statement(self, a: CustomerAction, *, sandbox: bool) -> wallet.Statement:
        assert a.profile.trial and sandbox
        return wallet.Statement(self.funds, self.funds, self.funds, 0, 0)

    async def issue(self, a: CustomerAction, key: UUID, item: Selection) -> Sale:
        assert a.profile.trial and item.service == self.k and key not in self.sales
        if self.sold_out:
            raise ConflictError
        sale = Sale(
            Order(
                key,
                OWNER,
                True,
                self.k,
                price(item, self.p),
                uuid4(),
                self.clock,
                self.clock + timedelta(seconds=120),
                Stage.QUOTED,
            ),
            item,
            self.revision,
            self.p,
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
        self.sales[key] = replace(sale, order=replace(sale.order, state=state))
        return state

    async def confirm(self, a: CustomerAction, key: UUID) -> Stage:
        assert (await self.read(a, key)).order.state == Stage.QUOTED
        self.reserved += 1
        return self.move(key, Stage.RESERVED)

    async def expire(self, a: CustomerAction, order: Order) -> Stage:
        return self.move(order.id, Stage.EXPIRED)

    async def cancel(self, a: CustomerAction, key: UUID) -> Stage:
        return self.move(key, Stage.CANCELLED)

    async def track(self, a: CustomerAction, key: UUID) -> dict[str, object]:
        order = self.sales[key].order
        return {
            "at": self.clock,
            "receipt": b"x" * 32,
            "paid": order.total,
            "balance_after": self.funds - order.total,
        }

    async def history(
        self, a: CustomerAction, page: int
    ) -> tuple[list[tuple[UUID, str, int, str]], bool]:
        return [
            (k, s.item.service, s.order.total, s.order.state.value)
            for k, s in self.sales.items()
            if s.order.state
            in {Stage.DELIVERED, Stage.RESERVED, Stage.UNKNOWN, Stage.FAILED}
        ], False

    async def buy(self, option: int, destination: str) -> None:
        c = self.c
        await c.say(BUTTONS["services"].label)
        assert [k for k in c.actions() if k.startswith("sv_buy_")] == [
            "sv_buy_" + self.k
        ]
        await c.clicks("sv_buy_" + self.k, "sv_pick_" + str(option))
        await c.say("@other")
        assert (
            c.dialog.service_step == "target" and c.dialog.hint == "sv_invalid_target"
        )
        if destination:
            await c.say(destination)
        else:
            await c.clicks("sv_self")
        await c.clicks("sv_quote")


@pytest.mark.parametrize(
    ("k", "option", "target"),
    [
        ("stars", 100, ""),
        ("gift", 2, "@demo_friend"),
        ("premium", 6, "@demo_friend"),
        ("boost", 1, "@demo_channel"),
        ("reaction", 10, "t.me/demo_channel/42"),
    ],
)
def test_service_dispatcher(
    k: Service, option: int, target: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def run() -> None:
        demo = Demo(monkeypatch, k)
        c = demo.c
        await demo.buy(option, target)
        key = c.dialog.service_id
        assert key and c.dialog.service_step == "quote"
        item = demo.sales[key].item
        assert item.units == (1 if k == "gift" else option)
        assert item.gift == (2 if k == "gift" else None)
        assert item.post == (42 if k == "reaction" else None)
        assert (item.peer == OWNER) == (not target)
        tap = c.tap("sv_confirm")
        await c.feed(tap)
        await c.feed(tap)
        assert demo.reserved == 1 and c.dialog.service_step == "saved"
        await c.clicks("sv_track")
        assert c.dialog.service_step == "waiting"
        demo.move(key, Stage.UNKNOWN)
        await c.clicks("sv_check")
        assert c.dialog.service_step == "unknown" and "sv_confirm" not in c.actions()
        demo.move(key, Stage.DELIVERED)
        await c.clicks("sv_check")
        assert c.dialog.service_step == "receipt"
        assert_receipt(c, key, demo.sales[key].order.total, b"x" * 32)
        demo.p = replace_policy(demo.p, False)
        await c.say(BUTTONS["orders"].label)
        assert (
            c.store.snap.appearance.messages["ton_off"].plain not in c.bot.sent[-1].text
        )
        assert (
            c.store.snap.appearance.messages["ton_empty"].plain
            not in c.bot.sent[-1].text
        )
        await c.clicks("sv_history")
        await c.say(str(uuid4()))
        assert c.dialog.hint == "sv_missing"
        await c.say(str(key))
        assert c.dialog.service_step == "receipt" and demo.reserved == 1
        assert_receipt(c, key, demo.sales[key].order.total, b"x" * 32)

    asyncio.run(run())


def replace_policy(p: ServiceSettings, enabled: bool) -> ServiceSettings:
    return p.model_copy(update={"enabled": enabled})


def test_shortage_renewal_edit_and_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    async def run() -> None:
        demo = Demo(monkeypatch, "stars")
        demo.funds = 1
        c = demo.c
        await demo.buy(100, "")
        assert c.dialog.service_step == "short" and "sv_confirm" not in c.actions()
        await c.clicks("sv_credit")
        assert "ton_deposit" in c.actions() and "gateway" not in c.actions()
        demo.funds = 1000000
        await c.clicks("sv_back", "sv_edit", "sv_edit_product")
        await c.say("۰")
        assert c.dialog.hint == "sv_invalid_units"
        await c.say("۱۲")
        await c.clicks("sv_self", "sv_quote")
        demo.clock += timedelta(minutes=5)
        await c.clicks("sv_confirm")
        assert "sv_renew" in c.actions() and not demo.reserved
        await c.clicks("sv_renew")
        demo.revision += 1
        await c.clicks("sv_confirm")
        assert not demo.reserved and "sv_renew" in c.actions()
        await c.clicks("sv_renew", "sv_confirm")
        key = c.dialog.service_id
        assert key
        demo.move(key, Stage.FAILED)
        await c.clicks("sv_track")
        assert c.dialog.service_step == "failed" and int(demo.reserved) == 1

    asyncio.run(run())


def test_cancel_stock_and_disabled(monkeypatch: pytest.MonkeyPatch) -> None:
    async def run() -> None:
        demo = Demo(monkeypatch, "premium")
        c = demo.c
        await demo.buy(6, "")
        key = c.dialog.service_id
        await c.clicks("sv_cancel")
        assert key and demo.sales[key].order.state == Stage.CANCELLED
        demo.sold_out = True
        await demo.buy(3, "")
        assert "sv_confirm" not in c.actions()
        demo.p = replace_policy(demo.p, False)
        await c.say(BUTTONS["services"].label)
        assert "sv_buy_premium" not in c.actions()
        assert demo.reserved == 0

    asyncio.run(run())


def test_upgrade_and_trial_only_management() -> None:
    snap = ChatApp().store.snap
    assert not render(Dialog(page="manage"), snap, OWNER, "", "").accepts(
        "service_admin"
    )
    sample = replace(snap, trial_owner_id=OWNER)
    assert render(Dialog(page="manage"), sample, OWNER, "", "").accepts("service_admin")
    old = Appearance().model_dump()
    for group in ("service", "service_admin"):
        for k in list(old["messages"]):
            if MESSAGE_GROUP[k] == group:
                del old["messages"][k]
                del old["buttons"]["label_" + k]
        for k, b in list(old["buttons"].items()):
            if b["group"] == group or k in {
                group,
                "buttons_" + group,
                "messages_" + group,
            }:
                del old["buttons"][k]
    old["buttons"]["ton_buy"]["title"] = "خرید قبلی"
    upgraded = Appearance.model_validate(old)
    assert upgraded.buttons["ton_buy"].title == "خرید قبلی"
    assert upgraded.buttons["sv_confirm"].color == "success"
    assert upgraded.buttons["service_admin_confirm"].color == "danger"


def test_trial_topup_returns_to_fresh_quote(monkeypatch: pytest.MonkeyPatch) -> None:
    async def run() -> None:
        demo = Demo(monkeypatch, "reaction")
        c = demo.c
        demo.funds = 1
        await demo.buy(10, "t.me/demo_channel/42")
        original = c.dialog.service_id
        assert original
        await c.clicks("sv_credit")

        def credited(a: object, d: Dialog, *args: object) -> View:
            d.ton_step = "credited"
            v = View("ok")
            v.keys = [[choice(BUTTONS["ton_buy_again"], "ton_buy_again")]]
            return v

        monkeypatch.setattr(
            "app.bot.customer.ton_customer.process", AsyncMock(side_effect=credited)
        )
        await c.clicks("ton_deposit")
        assert c.dialog.service_id == original and set(c.actions()) == {"sv_resume"}
        demo.funds = 1000000
        await c.clicks("sv_resume")
        key = c.dialog.service_id
        assert key and key != original and c.dialog.service_step == "quote"
        assert demo.sales[key].item == demo.sales[original].item and demo.reserved == 0

    asyncio.run(run())


def test_receipt_summary_keeps_evidence_private_and_rejects_mismatch() -> None:
    app = Appearance()
    for receipt in (None, b"x", bytes(32), "x" * 32):
        assert not service_customer.receipt_summary(
            View(""),
            app,
            601,
            {"receipt": receipt, "paid": 601, "balance_after": 120199},
        )
    v = View("")
    assert service_customer.receipt_summary(
        v, app, 601, {"receipt": b"x" * 32, "paid": 601, "balance_after": 120199}
    )
    assert "۶۰۱ تومان" in v.plain and "۱۲۰٬۱۹۹ تومان" in v.plain


def test_receipt_defaults_upgrade_without_overwriting_personal_labels() -> None:
    legacy = Appearance().model_dump()
    legacy["buttons"].pop("ton_copy_amount")
    legacy["buttons"]["ton_copy_order"]["title"] = "کپی شماره سفارش"
    legacy["messages"]["sv_after"] = {
        "html": "مانده بعد از پرداخت",
        "plain": "مانده بعد از پرداخت",
    }
    legacy["messages"]["sv_paid"] = {
        "html": "پرداخت آزمایشی شما",
        "plain": "پرداخت آزمایشی شما",
    }
    edited = Appearance.model_validate(legacy)
    assert edited.buttons["ton_copy_order"].title == "کپی کد پیگیری"
    assert edited.buttons["ton_copy_amount"].title == "کپی مبلغ"
    assert edited.messages["sv_after"].plain == "مانده کیف پول"
    assert edited.messages["sv_paid"].plain == "پرداخت آزمایشی شما"
