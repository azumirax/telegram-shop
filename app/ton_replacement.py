"""برآورد هزینه جایگزینی برای یک حجم مستند. این محاسبه مجوز خرید یا ارسال نیست."""

from dataclasses import dataclass
from decimal import Decimal, localcontext
from fractions import Fraction
from math import ceil

from app.omniston import USDT_JETTON, Offer
from app.swapwallet import Observation as DisplayPrice
from app.ton_pricing import Pricing, check_cost
from app.ton_sales import Stock

_MICRO = 1_000_000


def _amount(value: object, minimum: int = 0) -> int:
    if type(value) is not int or not minimum <= value < 2**63:
        raise ValueError("unknown_or_invalid_cost")
    return value


def gross_micro(
    net_micro: int, *, withdrawal_micro: int, trade_pips: int, step_micro: int
) -> int:
    """تخمین تتر ناخالص وقتی کارمزد از تتر دریافتی کم می‌شود."""
    required = _amount(net_micro, 1) + _amount(withdrawal_micro)
    if _amount(trade_pips) >= _MICRO:
        raise ValueError("invalid_trade_fee")
    step = _amount(step_micro, 1)
    denominator = (_MICRO - trade_pips) * step
    return _amount(((required * _MICRO + denominator - 1) // denominator) * step, 1)


@dataclass(frozen=True, kw_only=True)
class ManualPurchase:
    """بهای خود تتر و هزینه‌های مجزا برای همین حجم، بدون فرض نرخ یا کارمزد."""

    direct_ton_verified: bool
    jetton: str
    gross_micro: int
    principal_toman: int
    step_micro: int
    trade_fee_micro: int
    trade_fee_toman: int
    withdrawal_micro: int
    withdrawal_toman: int
    min_withdrawal_micro: int
    extra_toman: int

    def __post_init__(self) -> None:
        if self.direct_ton_verified is not True or self.jetton != USDT_JETTON:
            raise ValueError("unverified_usdt_route")
        if _amount(self.gross_micro, 1) % _amount(self.step_micro, 1):
            raise ValueError("invalid_lot")
        _amount(self.principal_toman, 1)
        for value in (
            self.trade_fee_micro,
            self.trade_fee_toman,
            self.withdrawal_micro,
            self.withdrawal_toman,
            self.extra_toman,
        ):
            _amount(value)
        if self.trade_fee_micro and self.trade_fee_toman:
            raise ValueError("ambiguous_trading_fee")
        if self.withdrawal_micro and self.withdrawal_toman:
            raise ValueError("ambiguous_withdrawal_fee")
        if self.net_micro < max(_amount(self.min_withdrawal_micro), 1):
            raise ValueError("withdrawal_limit")
        _amount(self.principal_toman + self.cash_fees)

    @property
    def cash_fees(self) -> int:
        return self.trade_fee_toman + self.withdrawal_toman + self.extra_toman

    @property
    def net_micro(self) -> int:
        return self.gross_micro - self.trade_fee_micro - self.withdrawal_micro

    def require_volume(self, net_micro: int) -> None:
        # A remainder smaller than the lot step is not sold or credited as revenue.
        if not 0 <= self.net_micro - _amount(net_micro, 1) < self.step_micro:
            raise ValueError("different_purchase_volume")


@dataclass(frozen=True)
class Estimate:
    target_nano: int
    reference_toman: Decimal
    delta_per_usdt: Fraction
    actual_toman: int
    replacement_toman: int
    goods_toman: int
    fee_toman: int
    total_toman: int
    profit_floor_toman: int


def estimate(
    offer: Offer,
    display: DisplayPrice,
    manual: ManualPurchase,
    policy: Pricing,
    *,
    target_nano: int,
    fee_nano: int,
    gas_available_nano: int,
    stock: Stock,
    reserve_nano: int,
    budget: int | None = None,
    locked_toman: int | None = None,
) -> Estimate:
    """محاسبه آزمایشی. آخرین معامله، عمق و هزینه قابل اجرای بازار را ثابت نمی‌کند."""
    if not policy.min_nano <= _amount(target_nano, 1) <= policy.max_nano:
        raise ValueError("quantity")
    offer.require_coverage(target_nano, _amount(fee_nano))
    if _amount(gas_available_nano) < offer.gas_nano:
        raise ValueError("conversion_gas")
    needed = _amount(target_nano + fee_nano, 1)
    _amount(stock.cost, 1)
    _amount(stock.nano, 1)
    _amount(stock.held)
    if stock.available(_amount(reserve_nano)) < needed:
        raise ValueError("stock")
    manual.require_volume(offer.input_micro)
    if not display.price.is_finite() or display.price <= 0:
        raise ValueError("invalid_reference")
    with localcontext() as context:
        context.prec = 64
        reference = display.price * manual.gross_micro / _MICRO
    baseline = Fraction(reference)
    delta = (manual.principal_toman - baseline) * _MICRO / manual.gross_micro
    # The actual purchase already includes its premium over the reference.
    actual = manual.principal_toman + manual.cash_fees
    replacement = max(baseline, Fraction(manual.principal_toman)) + manual.cash_fees
    unit = max(Fraction(stock.cost, stock.nano), Fraction(replacement, needed))
    goods = ceil(unit * target_nano)
    fee = ceil(unit * fee_nano)
    total = (
        ceil(unit * target_nano * (10000 + policy.markup_bps) / 10000)
        + policy.markup_toman
        if locked_toman is None
        else _amount(locked_toman, 1)
    )
    if budget is not None and total > _amount(budget, 1):
        raise ValueError("budget")
    floor = check_cost(total, goods, fee, policy)
    return Estimate(
        target_nano,
        reference,
        delta,
        actual,
        _amount(ceil(replacement), 1),
        goods,
        fee,
        total,
        floor,
    )
