from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import uuid4

import pytest

from app.orders import Order, Stage
from app.shop import ConflictError
from app.ton_dispatch import Prepared
from app.ton_pricing import NANO, Pricing, Rate, Rates, quote
from app.ton_sales import Sale, Stock, check_risk
from app.ton_settings import TonSettings

NOW = datetime(2026, 1, 1, tzinfo=UTC)
UNTIL = NOW + timedelta(minutes=4)
POLICY = Pricing(
    min_nano=1,
    max_nano=10 * NANO,
    max_fee_toman=1000,
    markup_bps=500,
    min_profit_toman=500,
    quote_seconds=90,
    max_age_seconds=300,
)
SETTINGS = TonSettings(pricing=POLICY, sale_enabled=True, reserve_nano=10_000_000)
STOCK = Stock(2 * NANO, 1_400_000, 0)
RATES = Rates(
    wallet=Rate(
        source="wallet",
        pair="TON/USDT",
        value=Decimal("2.4"),
        as_of=NOW,
        received_at=NOW,
        valid_until=UNTIL,
    ),
    swap=Rate(
        source="swap_wallet",
        pair="USDT/TOMAN",
        value=Decimal(295000),
        as_of=NOW,
        received_at=NOW,
        valid_until=UNTIL,
    ),
    max_nano=2 * NANO,
)
PRICE = quote(RATES, POLICY, NOW, nano=NANO, fee_nano=1_000_000)


def test_fee_and_hold_boundaries() -> None:
    exact = replace(STOCK, held=NANO - SETTINGS.reserve_nano - PRICE.fee_nano)
    assert exact.available(SETTINGS.reserve_nano) == PRICE.nano + PRICE.fee_nano
    check_risk(exact, PRICE, RATES, SETTINGS, NOW, PRICE.fee_nano)
    with pytest.raises(ConflictError):
        check_risk(
            replace(exact, held=exact.held + 1),
            PRICE,
            RATES,
            SETTINGS,
            NOW,
            PRICE.fee_nano,
        )
    with pytest.raises(ValueError):
        check_risk(exact, PRICE, RATES, SETTINGS, NOW, PRICE.fee_nano + 1)
    with pytest.raises(PermissionError):
        check_risk(exact, PRICE, RATES, TonSettings(), NOW, 0)
    with pytest.raises(ValueError):
        check_risk(exact, PRICE, RATES, SETTINGS, UNTIL, 0)


def test_original_price_must_cover_both_book_and_replacement_cost() -> None:
    with pytest.raises(ValueError):
        check_risk(replace(STOCK, cost=1_490_000), PRICE, RATES, SETTINGS, NOW, 0)
    expensive = RATES.model_copy(
        update={"wallet": RATES.wallet.model_copy(update={"value": "3.2"})}
    )
    with pytest.raises(ValueError):
        check_risk(STOCK, PRICE, Rates.model_validate(expensive), SETTINGS, NOW, 0)
    with pytest.raises(ValueError):
        check_risk(
            STOCK,
            PRICE,
            RATES.model_copy(update={"max_nano": NANO - 1}),
            SETTINGS,
            NOW,
            0,
        )


@pytest.mark.parametrize("cost", [1, 17, 101, 1349999, 2**62])
def test_expense_is_conserved_when_splitting_stock(cost: int) -> None:
    stock = Stock(2 * NANO, cost, 0)
    total = 0
    for sold, fee in ((0, 1), (9999, 1), (NANO, 9999), (NANO - 20000, 0)):
        purchase, delivery = stock.expense(sold, fee)
        assert purchase >= 0 and delivery >= 0
        total += purchase + delivery
        stock = Stock(stock.nano - sold - fee, stock.cost - purchase - delivery, 0)
    assert stock == Stock(0, 0, 0) and total == cost


def test_prepared_message_must_match_accepted_terms() -> None:
    order = Order(
        uuid4(),
        1,
        True,
        "ton",
        PRICE.total,
        uuid4(),
        NOW,
        PRICE.expires_at,
        Stage.RESERVED,
    )
    sale = Sale(order, uuid4(), 1, PRICE, "synthetic", "memo")
    valid = Prepared(
        sale.wallet,
        order.payment_id,
        sale.address,
        sale.memo,
        NANO,
        0,
        9,
        UNTIL,
        b"x" * 32,
        True,
    )
    valid.check(sale, NOW)
    for invalid in [
        replace(valid, testnet=False),
        replace(valid, valid_until=NOW),
        replace(valid, payment=uuid4()),
        replace(valid, message=bytes(32)),
        replace(valid, seqno=-1),
        replace(valid, nano=NANO - 1),
        replace(valid, destination="wrong"),
        replace(valid, memo=""),
    ]:
        with pytest.raises(ValueError):
            invalid.check(sale, NOW)
