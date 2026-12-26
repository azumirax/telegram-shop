"""Customer actions through the real dispatcher with isolated trial services."""

import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID, uuid4

import pytest
from pydantic import SecretStr
from test_bot import OWNER, ChatApp, customer_store

from app import orders, ton_deposits, ton_history, ton_reports, wallet
from app.appearance import BUTTONS
from app.bot import ton_customer
from app.bot.dialog import Dialog
from app.bot.telegram import inline, rich
from app.bot.ton_customer import parse_nano
from app.bot.views import View
from app.customers import CustomerAction
from app.orders import Order, Stage
from app.private_data import PrivateData
from app.ton_deposits import Invoice, Outcome
from app.ton_deposits import TestWallet as Receiver
from app.ton_pricing import NANO, Pricing, Rate, Rates, quote
from app.ton_runtime import TonRuntime
from app.ton_sales import Sale, TrialSales
from app.ton_settings import TonSettings, Versioned
from app.wallet import State

pytestmark = pytest.mark.usefixtures(customer_store.__name__)
_TEST = "0QAAAQIDBAUGBwgJCgsMDQ4PEBESExQVFhcYGRobHB0eH_vs"
_MAIN = "EQAAAQIDBAUGBwgJCgsMDQ4PEBESExQVFhcYGRobHB0eHx2j"
_WHEN = datetime(2026, 1, 1, tzinfo=UTC)
_END = _WHEN + timedelta(minutes=5)
_POLICY = Pricing(
    min_nano=100_000_000,
    max_nano=20 * NANO,
    markup_bps=500,
    max_fee_toman=800,
    min_profit_toman=10,
    quote_seconds=60,
    max_age_seconds=300,
)
_RATES = Rates(
    wallet=Rate(
        source="wallet",
        pair="TON/USDT",
        value=Decimal("2.4"),
        as_of=_WHEN,
        received_at=_WHEN,
        valid_until=_END,
    ),
    swap=Rate(
        source="swap_wallet",
        pair="USDT/TOMAN",
        value=Decimal(295_000),
        as_of=_WHEN,
        received_at=_WHEN,
        valid_until=_END,
    ),
    max_nano=25 * NANO,
)
_CONFIG = TonSettings(
    pricing=_POLICY,
    sale_enabled=True,
    deposit_enabled=True,
    deposit_min_nano=1_000_000,
    deposit_max_nano=50 * NANO,
)


class Trial:
    def __init__(self, monkeypatch: pytest.MonkeyPatch):
        self.chat = ChatApp(OWNER)
        self.chat.store.trial = True
        self.balance = 2_000_000
        self.sales = MagicMock(spec=TrialSales)
        self.sales.data = PrivateData(SecretStr("cd" * 32))
        self.sales.wallet = uuid4()
        self.sales.rates = MagicMock()
        self.sales.rates.current.return_value = _RATES
        self.receiver = Receiver(id=uuid4(), address=_TEST)
        self.chat.worker.customer.ton = TonRuntime(self.sales, self.receiver, 1_000_000)
        self.orders: dict[UUID, Sale] = {}
        self.invoices: dict[UUID, Invoice] = {}
        self.now = AsyncMock(return_value=_WHEN)
        self.config = AsyncMock(return_value=Versioned(1, _CONFIG))
        self.review = AsyncMock(return_value=None)
        self.sales.issue.side_effect = self.issue
        self.sales.confirm.side_effect = self.confirm
        self.sales.read.side_effect = self.read
        monkeypatch.setattr(ton_customer, "load_settings", self.config)
        monkeypatch.setattr(wallet, "_now", self.now)
        monkeypatch.setattr(wallet, "statement", self.funds)
        monkeypatch.setattr(orders, "cancel", self.cancel)
        monkeypatch.setattr(orders, "expire", self.expire)
        monkeypatch.setattr(ton_reports, "tracking", self.track)
        monkeypatch.setattr(ton_deposits, "invoice", self.deposit)
        monkeypatch.setattr(ton_deposits, "get_invoice", self.get_invoice)
        monkeypatch.setattr(ton_history, "history", self.history)
        monkeypatch.setattr(ton_history, "latest_review", self.review)

    async def funds(self, a: CustomerAction, *, sandbox: bool) -> wallet.Statement:
        assert sandbox and a.profile.trial
        return wallet.Statement(self.balance, self.balance, self.balance, 0, 0)

    async def issue(
        self,
        a: CustomerAction,
        key: UUID,
        *,
        address: str,
        memo: str,
        fee_nano: int,
        nano: int | None,
        budget: int | None,
    ) -> Sale:
        price = quote(
            _RATES,
            _POLICY,
            self.now.return_value,
            fee_nano=fee_nano,
            nano=nano,
            budget=budget,
        )
        order = Order(
            key,
            a.profile.user_id,
            True,
            "ton",
            price.total,
            uuid4(),
            price.issued_at,
            price.expires_at,
            Stage.QUOTED,
        )
        sale = Sale(order, self.sales.wallet, 1, price, address, memo)
        return self.orders.setdefault(key, sale)

    async def read(self, a: CustomerAction, key: UUID) -> Sale:
        sale = self.orders[key]
        assert a.profile.user_id == sale.order.user_id == OWNER
        return sale

    def set_stage(self, key: UUID, stage: Stage) -> Stage:
        sale = self.orders[key]
        self.orders[key] = replace(sale, order=replace(sale.order, state=stage))
        return stage

    async def confirm(self, a: CustomerAction, key: UUID) -> Stage:
        assert self.orders[key].order.state == Stage.QUOTED
        return self.set_stage(key, Stage.RESERVED)

    async def cancel(self, a: CustomerAction, key: UUID) -> Stage:
        return self.set_stage(key, Stage.CANCELLED)

    async def expire(self, a: CustomerAction, order: Order) -> Stage:
        return self.set_stage(order.id, Stage.EXPIRED)

    async def track(self, a: CustomerAction, key: UUID) -> ton_reports.Tracking:
        s = self.orders[key]
        done = s.order.state == Stage.DELIVERED
        return ton_reports.Tracking(
            key,
            _WHEN,
            s.order.state,
            s.price.nano,
            s.price.total,
            b"T" * 32 if done else None,
            s.price.total if done else None,
            self.balance - s.price.total if done else None,
        )

    async def deposit(
        self,
        a: CustomerAction,
        key: UUID,
        receiver: Receiver,
        *,
        nano: int,
        market: object,
    ) -> Invoice:
        assert (
            receiver == self.receiver and market == self.sales.rates and a.profile.trial
        )
        record = Invoice(
            key,
            receiver.id,
            ton_deposits._account(receiver.address),
            OWNER,
            "CE" * 16,
            nano,
            _RATES.base * nano // NANO,
            _WHEN,
            _END,
            State.OPEN,
        )
        return self.invoices.setdefault(key, record)

    async def get_invoice(self, a: CustomerAction, key: UUID) -> Invoice:
        return self.invoices[key]

    async def history(
        self, a: CustomerAction, source: UUID, *, invoices: bool, page: int
    ) -> tuple[list[ton_history.Entry], bool]:
        if invoices:
            return [
                ton_history.Entry(i.id, i.created_at, i.nano, i.amount, i.state.value)
                for i in self.invoices.values()
            ], False
        return [
            ton_history.Entry(
                s.order.id, _WHEN, s.price.nano, s.price.total, s.order.state.value
            )
            for s in self.orders.values()
            if s.order.state
            in {Stage.RESERVED, Stage.DELIVERED, Stage.FAILED, Stage.UNKNOWN}
        ], False

    @property
    def copied(self) -> set[str]:
        markup = self.chat.bot.inline
        assert markup
        return {
            button.copy_text.text
            for row in markup.inline_keyboard
            for button in row
            if button.copy_text
        }

    async def begin(self, *, budget: bool = False) -> None:
        c = self.chat
        await c.say(BUTTONS["services"].label)
        await c.clicks("ton_buy")
        assert set(c.actions()) == {"ton_amount", "ton_budget", "ton_back"}
        await c.clicks("ton_budget" if budget else "ton_amount")

    async def offered(self, *, budget: bool = False) -> UUID:
        c = self.chat
        await self.begin(budget=budget)
        await c.say("۷۴۳٬۴۰۰" if budget else "۱٫۵")
        await c.clicks("ton_address")
        await c.say(_TEST)
        await c.clicks("ton_skip")
        assert c.dialog.ton_id and c.dialog.ton_step == "quote"
        return c.dialog.ton_id


@pytest.fixture
def trial(monkeypatch: pytest.MonkeyPatch) -> Trial:
    return Trial(monkeypatch)


@pytest.mark.parametrize(
    "value,nano",
    [
        ("1", NANO),
        ("۰٫۰۰۰۰۰۰۰۰۱", 1),
        ("١.٥", 1_500_000_000),
        ("1.0000000000", 0),
        ("1e-1", 0),
        ("0", 0),
        ("1,5", 0),
        ("-1", 0),
        ("9223372036.854775808", 0),
        ("1.", 0),
    ],
)
def test_exact_input(value: str, nano: int) -> None:
    assert parse_nano(value) == nano


def test_purchase_and_receipt_after_reconnect(trial: Trial) -> None:
    async def scenario() -> None:
        c = trial.chat
        await trial.begin()
        await c.say("1.00000000001")
        assert c.dialog.ton_step == "amount"
        assert c.store.snap.appearance.messages["ton_bad_number"].plain in (
            c.bot.edits[-1].text or ""
        )
        await c.say("0.001")
        assert c.dialog.ton_step == "amount"
        await c.say("۱٫۵")
        await c.clicks("ton_address")
        await c.say(_MAIN)
        assert c.dialog.hint == "ton_bad_address"
        await c.say(_TEST)
        assert c.dialog.ton_step == "memo" and _TEST in trial.copied
        assert _TEST not in str(c.cache.data)
        assert c.index in c.bot.deleted
        await c.say("A" * 124)
        assert c.dialog.hint == "ton_bad_memo"
        memo = "<b>order</b> & test"
        await c.say(memo)
        assert c.dialog.ton_step == "quote"
        key = c.dialog.ton_id
        assert key and trial.orders[key].price.total == 1_115_100
        assert trial.copied == {_TEST, memo}
        assert memo not in str(c.cache.data) and _TEST not in str(c.cache.data)
        assert not set(c.dialog.issued) & {"ton_copy_address", "ton_copy_memo"}
        first, second = c.tap("ton_confirm"), c.tap("ton_confirm")
        await asyncio.gather(c.feed(first), c.feed(second))
        assert c.dialog.ton_step == "saved"
        await c.clicks("ton_track")
        assert c.dialog.ton_step == "sending"
        trial.set_stage(key, Stage.UNKNOWN)
        await c.clicks("ton_check")
        assert c.dialog.ton_step == "unknown" and "ton_confirm" not in c.actions()
        trial.set_stage(key, Stage.DELIVERED)
        await c.clicks("ton_check")
        assert c.dialog.ton_step == "receipt"
        assert {_TEST, memo, str(key), (b"T" * 32).hex(), "1115100"} == trial.copied
        receipt = c.dialog.active
        runtime = c.worker.customer.ton
        c.restart()
        c.worker.customer.ton = runtime
        await c.clicks("orders", "to." + key.hex)
        assert c.dialog.ton_step == "receipt" and receipt not in c.bot.deleted
        assert receipt != c.dialog.active and trial.sales.confirm.await_count == 1

    asyncio.run(scenario())


def test_budget_change_cancel_and_expired_reconfirmation(trial: Trial) -> None:
    async def scenario() -> None:
        c = trial.chat
        key = await trial.offered(budget=True)
        assert trial.orders[key].price.nano == NANO
        await c.clicks("ton_edit", "ton_edit_memo")
        await c.say("order-43")
        assert trial.orders[key].order.state == Stage.CANCELLED
        await c.clicks("ton_edit", "ton_edit_amount")
        await c.say("1,486,800")
        edited = c.dialog.ton_id
        assert (
            edited
            and trial.orders[edited].price.nano == 2 * NANO
            and trial.orders[edited].memo == "order-43"
        )
        await c.clicks("ton_edit", "ton_edit_address")
        await c.say(_TEST)
        await c.clicks("ton_skip")
        updated = c.dialog.ton_id
        assert updated
        key = updated
        assert key and not trial.orders[key].memo
        trial.now.return_value = _WHEN + timedelta(seconds=60)
        await c.clicks("ton_confirm")
        assert (
            c.dialog.ton_step == "expired"
            and trial.orders[key].order.state == Stage.EXPIRED
        )
        await c.clicks("ton_renew")
        new = c.dialog.ton_id
        assert new and new != key and c.dialog.ton_step == "quote"
        assert not trial.sales.confirm.await_count
        await c.clicks("ton_cancel")
        assert trial.orders[new].order.state == Stage.CANCELLED

    asyncio.run(scenario())


def test_shortfall_topup_deposit_history_and_reconciliation(trial: Trial) -> None:
    async def scenario() -> None:
        c = trial.chat
        trial.balance = 10_000
        await trial.begin()
        await c.say("1")
        assert (
            set(c.actions()) == {"ton_credit", "ton_back"}
            and not trial.sales.issue.await_count
        )
        await c.clicks("ton_credit", "ton_deposit")
        await c.say("1.012345678")
        key = c.dialog.ton_id
        assert key and c.dialog.ton_step == "invoice"
        invoice = trial.invoices[key]
        assert trial.copied == {invoice.memo, _TEST, "1.012345678"}
        assert invoice.memo not in str(c.cache.data) and _TEST not in str(c.cache.data)
        await c.clicks("ton_check_deposit")
        assert c.dialog.ton_step == "checking"
        await c.say(BUTTONS["topup"].label)
        await c.clicks("ton_invoices", "ti." + key.hex)
        assert c.dialog.ton_step == "invoice"
        trial.invoices[key] = replace(invoice, state=State.EXPIRED)
        await c.clicks("ton_check_deposit")
        assert c.dialog.ton_step == "late"
        trial.invoices[key] = replace(invoice, state=State.REVIEW)
        trial.review.return_value = (Outcome.AMOUNT, 2 * NANO)
        await c.clicks("ton_follow")
        assert c.dialog.ton_step == "review" and "2 TON" in (c.bot.edits[-1].text or "")
        trial.review.return_value = (Outcome.LATE, NANO)
        await c.clicks("ton_follow")
        assert c.dialog.ton_step == "review"
        trial.invoices[key] = replace(invoice, state=State.SETTLED)
        await c.clicks("ton_follow")
        assert c.dialog.ton_step == "credited"
        await c.clicks("ton_buy_again")
        assert c.dialog.ton_step == "buy" and len(trial.invoices) == 1

    asyncio.run(scenario())


def test_final_failure_and_membership_change(trial: Trial) -> None:
    async def scenario() -> None:
        c = trial.chat
        key = await trial.offered()
        await c.clicks("ton_confirm")
        trial.set_stage(key, Stage.FAILED)
        await c.clicks("ton_track")
        assert c.dialog.ton_step == "failed"
        await trial.offered()
        c.store.joined = False
        await c.clicks("ton_confirm")
        assert c.dialog.page == "join" and trial.sales.confirm.await_count == 1
        c.store.joined = True
        await c.clicks("check_join")
        assert c.dialog.page == "services" and trial.sales.confirm.await_count == 1

    asyncio.run(scenario())


@pytest.mark.parametrize("cause", ["fee", "stale", "settings", "disabled", "role"])
def test_revalidate_before_confirmation(trial: Trial, cause: str) -> None:
    async def scenario() -> None:
        c = trial.chat
        await trial.offered()
        runtime = c.worker.customer.ton
        assert runtime
        if cause == "fee":
            c.worker.customer.ton = replace(runtime, fee_nano=2_000_000)
        elif cause == "stale":
            trial.sales.rates.current.side_effect = ValueError("Rate refresh required")
        elif cause == "role":
            c.store.trial = False
        elif cause == "disabled":
            trial.config.return_value = Versioned(2, TonSettings())
        else:
            trial.config.return_value = Versioned(2, _CONFIG)
        await c.clicks("ton_confirm")
        assert not trial.sales.confirm.await_count and "ton_confirm" not in c.actions()
        if cause == "settings":
            assert "ton_renew" in c.actions()
        elif cause in {"fee", "stale"}:
            note = "ton_fee_blocked" if cause == "fee" else "ton_rates_help"
            assert c.store.snap.appearance.messages[note].plain in (
                c.bot.edits[-1].text or ""
            )

    asyncio.run(scenario())


def test_copy_buttons_are_not_server_actions(trial: Trial) -> None:
    app = trial.chat.store.snap.appearance
    app.buttons["ton_copy_memo"].custom_emoji_id = "12345"
    app.buttons["ton_copy_memo"].emoji = "📋"
    v = ton_customer._buttons(
        View("OK"), app, "ton_copy_memo", copies={"ton_copy_memo": "foo"}
    )
    assert not v.accepts("ton_copy_memo")
    for simple in (True, False):
        key = inline(v, "nonce", simple).inline_keyboard[0][0]
        assert key.copy_text and key.copy_text.text == "foo" and not key.callback_data
    assert rich(v, "nonce").is_rtl
    data = rich(v, "nonce").model_dump_json(exclude_none=True)
    assert "copy_text" in data and "callback_data" not in data and "12345" in data
    d = Dialog(
        page="ton", ton_address="ciphertext", ton_id=uuid4(), ton_admin_query="private"
    )
    d.start()
    assert d == Dialog()


@pytest.mark.parametrize("verified", [True, False])
def test_staging_owner_can_open_disabled_ton_without_runtime(
    verified: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario() -> None:
        c = ChatApp()
        c.store.verified = verified
        c.store.trial = not verified
        monkeypatch.setattr(c.store, "trial_owner_id", OWNER, raising=False)
        assert c.worker.customer.ton is None
        for page, action in (
            ("services", "ton_buy"),
            ("topup", "ton_deposit"),
            ("topup", "ton_invoices"),
        ):
            await c.say(BUTTONS[page].label)
            assert action in c.actions()
            await c.clicks(action)
            assert c.store.snap.appearance.messages["ton_off"].plain in (
                c.bot.edits[-1].text or ""
            )
            assert set(c.actions()) == {"ton_back", "home"}
            await c.clicks("ton_back")
            assert c.dialog.page == page
        await c.say(BUTTONS["orders"].label)
        assert set(c.actions()) == {"services", "home"}
        monkeypatch.setattr(c.store, "trial_owner_id", 0)
        c.store.trial = False
        for page in ("services", "topup"):
            await c.say(BUTTONS[page].label)
            assert "ton_buy" not in c.actions() and "ton_deposit" not in c.actions()

    asyncio.run(scenario())


def test_confirmation_result_lost_replays_only_tracking(trial: Trial) -> None:
    async def scenario() -> None:
        c = trial.chat
        key = await trial.offered()
        c.bot.fail = "network"
        await c.clicks("ton_confirm")
        assert (
            c.dialog.ton_step == "quote"
            and trial.orders[key].order.state == Stage.RESERVED
        )
        c.restart()
        c.worker.customer.ton = TonRuntime(trial.sales, trial.receiver, 1_000_000)
        await c.clicks("ton_confirm")
        assert c.dialog.ton_step == "sending" and "ton_confirm" not in c.actions()
        assert trial.sales.confirm.await_count == trial.sales.issue.await_count == 1

    asyncio.run(scenario())


def test_unissued_callback_and_tampered_draft_fail_closed(trial: Trial) -> None:
    async def scenario() -> None:
        c = trial.chat
        await trial.begin()
        await c.say("1")
        await c.clicks("ton_address")
        await c.say(_TEST)
        spoof = c.tap("ton_skip")
        assert spoof.callback_query
        spoof = spoof.model_copy(
            update={
                "callback_query": spoof.callback_query.model_copy(
                    update={"data": c.dialog.nonce + ":ton_confirm"}
                )
            }
        )
        await c.feed(spoof)
        assert c.dialog.ton_step == "memo" and trial.sales.confirm.await_count == 0
        draft = c.dialog
        draft.ton_id = uuid4()
        c.cache.data[f"tg:999:chat:{OWNER}"] = draft.model_dump_json()
        await c.clicks("ton_skip")
        assert c.dialog.ton_step == "blocked"
        assert not trial.sales.issue.await_count and not c.dialog.ton_address

    asyncio.run(scenario())


def test_existing_invoices_remain_trackable_but_never_cross_accounts(
    trial: Trial,
) -> None:
    async def scenario() -> None:
        c = trial.chat
        await c.say(BUTTONS["topup"].label)
        assert not {"card", "gateway", "verify_phone"} & set(c.actions())
        await c.clicks("ton_deposit")
        await c.say("1")
        key = c.dialog.ton_id
        assert key and c.dialog.ton_step == "invoice"
        invoice = trial.invoices[key]
        trial.config.return_value = Versioned(2, TonSettings())
        trial.sales.rates.current.side_effect = ValueError("Rate refresh required")
        await c.clicks("ton_check_deposit", "ton_back")
        assert c.dialog.ton_step == "invoice" and _TEST in trial.copied
        issued = c.dialog.active
        foreign_memo = "CA" * 16
        trial.invoices[key] = replace(invoice, user_id=OWNER + 1, memo=foreign_memo)
        await c.clicks("ton_check_deposit")
        assert c.dialog.ton_step == "blocked" and not trial.copied
        assert issued != c.dialog.active and issued not in c.bot.deleted
        assert foreign_memo not in (c.bot.sent[-1].text or "")

    asyncio.run(scenario())
