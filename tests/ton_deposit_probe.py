"""آزمون واریز ساختگی روی پایگاه موقت CI، بدون فراخوانی شبکه."""

import asyncio
import base64
import binascii
import secrets
from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal
from unittest.mock import AsyncMock
from uuid import uuid4

from aiogram import Bot
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from app.customers import Customers
from app.shop import ConflictError, Shop
from app.ton_deposits import (
    Cursor,
    Incoming,
    Invoice,
    Outcome,
    TestWallet,
    apply_incoming,
    checkpoint,
    get_invoice,
    invoice,
    reconcile,
    replay,
    review_queue,
)
from app.ton_history import history, latest_review
from app.ton_pricing import NANO, Pricing, Rate, RateBook, Rates
from app.ton_settings import TonSettings, change_settings, settings_for
from app.wallet import State, statement

_UID = 99003
_NANO = NANO + 1_000
_PRICE = Pricing(
    min_nano=1,
    max_nano=2 * NANO,
    max_fee_toman=10,
    min_profit_toman=1,
    markup_bps=500,
    quote_seconds=90,
    max_age_seconds=300,
)


def _wallet() -> TestWallet:
    body = b"\xd1\x00" + secrets.token_bytes(32)
    raw = body + binascii.crc_hqx(body, 0).to_bytes(2, "big")
    return TestWallet(id=uuid4(), address=base64.urlsafe_b64encode(raw).decode("ascii"))


def _rates(now: datetime) -> Rates:
    end = now + timedelta(minutes=5)
    return Rates(
        wallet=Rate(
            source="wallet",
            pair="TON/USDT",
            value=Decimal("2.4"),
            as_of=now,
            received_at=now,
            valid_until=end,
        ),
        swap=Rate(
            source="swap_wallet",
            pair="USDT/TOMAN",
            value=Decimal(295_000),
            as_of=now,
            received_at=now,
            valid_until=end,
        ),
        max_nano=2 * NANO,
    )


async def exercise(engine: AsyncEngine) -> None:
    shop = Shop(engine, _UID, None, "مالک", "مدیر", trial_owner_id=_UID)
    api = Customers(shop, AsyncMock(spec=Bot))
    wallet = _wallet()
    old = await settings_for(shop, _UID)
    config = TonSettings(
        pricing=_PRICE,
        deposit_enabled=True,
        deposit_min_nano=1,
        deposit_max_nano=2 * NANO,
    )
    async with engine.connect() as db:
        rates = _rates(
            (await db.execute(text("SELECT clock_timestamp()"))).scalar_one()
        )
    tick = rates.wallet.received_at

    async def offer() -> tuple[Rate, int]:
        return rates.wallet, rates.max_nano

    async def reference() -> Rate:
        return rates.swap

    market = RateBook(offer, reference, lambda: tick, timeout_seconds=3)
    await market.refresh_if_due(_PRICE)
    current = await change_settings(
        shop, _UID, old.revision, config, "آزمون واریز", confirmed=True
    )
    try:
        key = uuid4()

        async def create() -> Invoice:
            async with api.action(_UID) as action:
                return await invoice(action, key, wallet, nano=_NANO, market=market)

        first, again = await asyncio.gather(create(), create())
        assert first == again and first.amount == 708_000
        assert first.expires_at - first.created_at == timedelta(minutes=10)
        # The short deadline lets us replay an on-time payment after local expiry.
        current = await change_settings(
            shop,
            _UID,
            current.revision,
            config.model_copy(update={"deposit_seconds": 1}),
            "مهلت کوتاه آزمون",
            confirmed=True,
        )
        async with api.action(_UID) as action:
            assert action.profile.verified_at is None
            before = await statement(action)
            late = await invoice(action, uuid4(), wallet, nano=_NANO, market=market)
            delayed = await invoice(action, uuid4(), wallet, nano=_NANO, market=market)
        assert len({first.memo, late.memo, delayed.memo}) == 3
        # An invalid refresh disables new invoices, never old obligations.
        tick += timedelta(minutes=5)
        try:
            await market.refresh_if_due(_PRICE)
        except ValueError:
            pass
        else:
            raise AssertionError("Old rate accepted")
        async with api.action(_UID) as action:
            try:
                await invoice(action, uuid4(), wallet, nano=_NANO, market=market)
            except ValueError:
                pass
            else:
                raise AssertionError("Stale invoice")
            assert (
                await invoice(action, key, wallet, nano=_NANO, market=market) == first
            )
        assert before.matches and before.remaining < first.amount
        current = await change_settings(
            shop,
            _UID,
            current.revision,
            config.model_copy(update={"deposit_enabled": False}),
            "توقف درخواست تازه",
            confirmed=True,
        )
        async with api.action(_UID) as action:
            try:
                await invoice(action, uuid4(), wallet, nano=_NANO, market=market)
            except PermissionError:
                pass
            else:
                raise AssertionError("A disabled service created an invoice")
        events: list[Incoming] = []

        def add(record: Invoice, **updates: object) -> Incoming:
            previous = events[-1] if events else None
            item = Incoming(
                tx=secrets.token_bytes(32),
                position=(len(events) + 1) * 10,
                previous_position=previous.position if previous else 0,
                previous_tx=previous.tx if previous else bytes(32),
                destination=wallet.address,
                body=bytes(4) + record.memo.encode("ascii"),
                received_at=record.created_at,
                nano=record.nano,
                testnet=True,
                final=True,
                internal=True,
                success=True,
                native=True,
                bounced=False,
            )
            item = Incoming.model_validate({**item.model_dump(), **updates})
            events.append(item)
            return item

        sent = add(first)
        add(first)
        add(late, nano=_NANO - 1)
        add(late, body=b"")
        add(late, bounced=True)
        add(delayed)
        add(late, received_at=late.expires_at)

        result = await asyncio.gather(
            apply_incoming(shop, wallet, sent), apply_incoming(shop, wallet, sent)
        )
        assert tuple(result) == (Outcome.CREDITED, Outcome.CREDITED)
        assert await checkpoint(shop, wallet) == Cursor()
        for target, conflicting in (
            (_wallet(), sent),
            (wallet, sent.model_copy(update={"tx": secrets.token_bytes(32)})),
            (
                wallet,
                events[1].model_copy(
                    update={"previous_tx": bytes(32), "previous_position": 0}
                ),
            ),
        ):
            try:
                await replay(shop, target, [conflicting])
            except ConflictError:
                pass
            else:
                raise AssertionError(
                    "Conflicting transaction or skipped deposit accepted"
                )
            assert await checkpoint(shop, target) == Cursor()
        assert await replay(shop, wallet, events[:2]) == [
            Outcome.CREDITED,
            Outcome.DUPLICATE,
        ]
        for invalid in (
            events[3],
            events[2].model_copy(update={"previous_tx": sent.tx}),
            events[2].model_copy(update={"final": False}),
        ):
            try:
                await replay(shop, wallet, [invalid])
            except ConflictError:
                pass
            else:
                raise AssertionError("History gap or unconfirmed event accepted")
            assert await checkpoint(shop, wallet) == Cursor(
                events[1].position, events[1].tx
            )

        await asyncio.sleep(1.05)
        async with api.action(_UID) as action:
            expired = await get_invoice(action, delayed.id)
            assert expired and expired.state == State.EXPIRED
        remaining = [
            Outcome.AMOUNT,
            Outcome.MEMO,
            Outcome.INVALID,
            Outcome.CREDITED,
            Outcome.LATE,
        ]
        assert await replay(shop, wallet, events[2:]) == remaining
        assert await replay(shop, wallet, events) == [
            Outcome.CREDITED,
            Outcome.DUPLICATE,
            *remaining,
        ]
        assert await checkpoint(shop, wallet) == Cursor(
            events[-1].position, events[-1].tx
        )
        async with api.action(_UID) as action:
            after = await statement(action)
            live = await statement(action, sandbox=False)
            assert (
                after.matches
                and after.balance == before.balance + first.amount + delayed.amount
            )
            assert (
                after.remaining == before.remaining
                and after.credited_today == before.credited_today
            )
            assert live.matches and not live.balance
            settled = await get_invoice(action, delayed.id)
            unresolved = await get_invoice(action, late.id)
            assert settled and settled.state == State.SETTLED
            assert unresolved and unresolved.state == State.REVIEW
            entries, more = await history(action, wallet.id, invoices=True, page=1)
            assert not more and {row.id: row.state for row in entries} == {
                first.id: State.SETTLED,
                late.id: State.REVIEW,
                delayed.id: State.SETTLED,
            }
            assert await latest_review(action, late.id) == (Outcome.LATE, _NANO)
            other = replace(action, profile=replace(action.profile, user_id=_UID + 1))
            assert await history(other, wallet.id, invoices=True, page=1) == ([], False)
            assert await latest_review(other, late.id) is None
        totals = await reconcile(shop, _UID, wallet)
        assert totals.matches and totals.credited_toman == 1_416_000
        assert totals.credited_nano == 2 * _NANO
        assert totals.review_nano == 4 * _NANO - 1 and totals.excluded_nano == _NANO
        queue = await review_queue(shop, _UID, wallet)
        assert len(queue) == 5 and any(
            (r.invoice_id, r.outcome, r.nano) == (late.id, Outcome.AMOUNT, _NANO - 1)
            for r in queue
        )
        async with engine.connect() as db:
            assert not await db.scalar(
                text("SELECT count(*) FROM shop.ton_stock WHERE wallet=:id"),
                {"id": wallet.id},
            )
    finally:
        if current.value != old.value:
            await change_settings(
                shop,
                _UID,
                current.revision,
                old.value,
                "بازگردانی پس از آزمون",
                confirmed=True,
            )
