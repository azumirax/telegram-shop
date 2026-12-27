import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal, localcontext
from unittest.mock import MagicMock
from uuid import uuid4

import pytest

from app.customers import CustomerAction
from app.shop import ConflictError, Shop
from app.ton_deposits import (
    Cursor,
    Incoming,
    Invoice,
    Outcome,
    Reconciliation,
    _account,
    _credit,
    _match,
    apply_incoming,
    get_invoice,
)
from app.ton_deposits import TestWallet as TrialWallet
from app.ton_pricing import NANO, Pricing, Rate, Rates
from app.ton_settings import TonSettings
from app.wallet import State

_START = datetime(2026, 1, 1, tzinfo=UTC)
_TEST = "0QAAAQIDBAUGBwgJCgsMDQ4PEBESExQVFhcYGRobHB0eH_vs"
_MAIN = "EQAAAQIDBAUGBwgJCgsMDQ4PEBESExQVFhcYGRobHB0eHx2j"
_WALLET = TrialWallet(id=uuid4(), address=_TEST)
_RECORD = Invoice(
    uuid4(),
    _WALLET.id,
    _account(_TEST),
    99003,
    "9A" * 16,
    NANO,
    708_000,
    _START,
    _START + timedelta(minutes=10),
    State.OPEN,
)
_EVENT = Incoming(
    tx=b"T" * 32,
    position=100,
    previous_position=0,
    previous_tx=bytes(32),
    destination=_TEST,
    body=bytes(4) + _RECORD.memo.encode("ascii"),
    received_at=_START,
    nano=NANO,
    testnet=True,
    final=True,
    internal=True,
    native=True,
    success=True,
    bounced=False,
)

_SETTINGS = TonSettings(
    pricing=Pricing(
        min_nano=1,
        max_nano=NANO,
        markup_bps=500,
        max_fee_toman=1,
        min_profit_toman=100,
        quote_seconds=90,
        max_age_seconds=300,
    ),
    deposit_enabled=True,
    deposit_min_nano=1,
    deposit_max_nano=3 * NANO,
)
_RATES = Rates(
    wallet=Rate(
        source="wallet",
        pair="TON/USDT",
        value=Decimal("2.4"),
        as_of=_START,
        received_at=_START,
        valid_until=_START + timedelta(seconds=90),
    ),
    swap=Rate(
        source="swap_wallet",
        pair="USDT/TOMAN",
        value=Decimal(295_000),
        as_of=_START,
        received_at=_START,
        valid_until=_START + timedelta(seconds=300),
    ),
    max_nano=2 * NANO,
)


def test_deposit_is_floor_of_base_without_sales_markup() -> None:
    with localcontext() as context:
        context.prec = 2
        assert _credit(NANO + 1_000, _RATES, _SETTINGS, _START) == 708_000
        assert _credit(NANO - 1, _RATES, _SETTINGS, _START) == 707_999
        assert _credit(2 * NANO, _RATES, _SETTINGS, _START) == 1_416_000
    for value in (True, 0, 1, 2 * NANO + 1):
        with pytest.raises(ValueError):
            _credit(value, _RATES, _SETTINGS, _START)
    with pytest.raises(ValueError):
        _credit(NANO, _RATES, _SETTINGS, _START + timedelta(seconds=90))
    with pytest.raises(PermissionError):
        _credit(NANO, _RATES, TonSettings(), _START)


def test_event_time_drives_settlement_even_after_local_expiry() -> None:
    for state in (State.OPEN, State.EXPIRED, State.REVIEW):
        assert (
            _match(_WALLET, _EVENT, replace(_RECORD, state=state)) == Outcome.CREDITED
        )
    assert (
        _match(_WALLET, _EVENT, replace(_RECORD, state=State.SETTLED))
        == Outcome.DUPLICATE
    )
    in_time = _EVENT.model_copy(
        update={"received_at": _RECORD.expires_at - timedelta(microseconds=1)}
    )
    assert _match(_WALLET, in_time, _RECORD) == Outcome.CREDITED
    assert _match(_WALLET, _EVENT, None) == Outcome.MEMO
    assert (
        _match(_WALLET, _EVENT, replace(_RECORD, wallet=uuid4())) == Outcome.DESTINATION
    )
    assert (
        _match(_WALLET, _EVENT, replace(_RECORD, account=bytes(32)))
        == Outcome.DESTINATION
    )
    with pytest.raises(ValueError):
        TrialWallet(id=uuid4(), address=_MAIN)


@pytest.mark.parametrize(
    "updates, reason",
    [
        ({"success": False}, Outcome.INVALID),
        ({"bounced": True}, Outcome.INVALID),
        ({"internal": False}, Outcome.INVALID),
        ({"native": False}, Outcome.INVALID),
        ({"received_at": _START - timedelta(microseconds=1)}, Outcome.EARLY),
        ({"received_at": _RECORD.expires_at}, Outcome.LATE),
        ({"destination": _MAIN}, Outcome.DESTINATION),
        ({"destination": "not-an-address"}, Outcome.DESTINATION),
        ({"nano": NANO + 1}, Outcome.AMOUNT),
        ({"nano": NANO - 1}, Outcome.AMOUNT),
        ({"body": b""}, Outcome.MEMO),
        ({"body": _EVENT.body[4:]}, Outcome.MEMO),
        ({"body": b"\x01" + _EVENT.body[1:]}, Outcome.MEMO),
        ({"body": _EVENT.body.lower()}, Outcome.MEMO),
        ({"body": _EVENT.body + b" "}, Outcome.MEMO),
        ({"body": bytes(4) + b"B" * 32}, Outcome.MEMO),
    ],
)
def test_mismatch_never_auto_credited(
    updates: dict[str, object], reason: Outcome
) -> None:
    event = Incoming.model_validate({**_EVENT.model_dump(), **updates})
    assert _match(_WALLET, event, _RECORD) == reason


@pytest.mark.parametrize(
    "updates",
    [
        {"testnet": False},
        {"position": 0},
        {"position": 1, "previous_position": 1, "previous_tx": b"x" * 32},
        {"previous_tx": b"x" * 32},
        {"previous_position": 5},
        {"tx": bytes(32)},
        {"tx": b"T" * 31},
        {"final": 1},
        {"nano": 0},
        {"nano": True},
        {"nano": 1.0},
        {"received_at": _START.replace(tzinfo=None)},
    ],
)
def test_invalid_input_blocks_replay(updates: dict[str, object]) -> None:
    with pytest.raises(ValueError):
        Incoming.model_validate({**_EVENT.model_dump(), **updates})


def test_checkpoint_needs_both_link_fields_and_finality() -> None:
    assert Cursor().follows(_EVENT)
    cursor = Cursor(_EVENT.position, _EVENT.tx)
    following = _EVENT.model_copy(
        update={
            "tx": b"V" * 32,
            "position": 200,
            "previous_position": 100,
            "previous_tx": _EVENT.tx,
        }
    )
    assert cursor.follows(following)
    assert not cursor.follows(following.model_copy(update={"previous_position": 110}))
    assert not cursor.follows(following.model_copy(update={"previous_tx": b"W" * 32}))
    shop = MagicMock(spec=Shop)
    shop.trial_owner_id = 99003
    with pytest.raises(ConflictError):
        asyncio.run(
            apply_incoming(shop, _WALLET, _EVENT.model_copy(update={"final": False}))
        )
    shop.trial_owner_id = 0
    with pytest.raises(PermissionError):
        asyncio.run(apply_incoming(shop, _WALLET, _EVENT))
    action = MagicMock(spec=CustomerAction)
    action.profile = MagicMock(trial=False)
    with pytest.raises(PermissionError):
        asyncio.run(get_invoice(action, _RECORD.id))


def test_reports_detect_even_offsetting_errors_and_omit_private_identifiers() -> None:
    good = Reconciliation(NANO, NANO, 0, 708_000, 708_000, 0)
    assert good.matches
    assert not replace(good, journal_toman=707_999).matches
    assert not replace(good, differences=2).matches
    assert _TEST not in repr((_EVENT, _WALLET))
    assert _RECORD.memo not in repr((_RECORD, _EVENT))
