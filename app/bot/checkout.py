"""Customer checkout views. External links never enter dialog state or message text."""

from aiogram.types import InputRichBlockSectionHeading

from app.appearance import Appearance
from app.bezanbecard import Environment
from app.bot.formatting import rich_text
from app.bot.payment_views import DIGITS, append, heading, line, money, phrase, table
from app.bot.views import View, choice
from app.customers import CustomerAction
from app.gateway import BezanCard, Payment
from app.rules import Method, Rules
from app.shop import Snapshot
from app.wallet import Deposit, State

_REVIEW = {
    "partially_paid": "gw_partial",
    "overpaid": "gw_overpaid",
    "requires_review": "gw_review",
    "mismatch": "gw_mismatch",
    "duplicate_transfer": "gw_mismatch",
    "late": "gw_late",
}


def limits(rules: Rules) -> tuple[int, int]:
    return max(1_000, rules.minimum or 0), min(200_000_000, rules.maximum or 0)


async def mode(
    service: BezanCard | None, a: CustomerAction, snap: Snapshot
) -> Environment | None:
    low, high = limits(a.policy.rules)
    if (
        not service
        or not a.profile.eligible
        or Method.GATEWAY not in a.policy.rules.methods
        or low > high
    ):
        return None
    selected = await service.mode(a)
    if selected == "sandbox" and not (
        a.profile.trial if a.scope else a.profile.user_id == snap.policy.owner_id
    ):
        return None
    if selected == "production" and a.profile.trial:
        return None
    if not all(
        snap.appearance.buttons[k].visible
        for k in (
            "gw_production" if selected == "production" else "gateway",
            "gw_create",
            "pay_gateway",
        )
    ):
        return None
    return selected


def _button(v: View, app: Appearance, key: str, url: str = "") -> None:
    b = app.buttons[key]
    if b.visible:
        v.keys.append([choice(b, key, url=url)])


def unavailable(app: Appearance, *, failed: bool = False) -> View:
    v = (
        heading(app, "gw_failed", "gw_failed_note")
        if failed
        else heading(app, "gw_offline", "pay_later")
    )
    _button(v, app, "gw_back")
    return v


def payment(app: Appearance, record: Deposit, p: Payment | None) -> View:
    """Only show a checkout link for an unpaid request, never for a short payment."""

    def rial(n: int) -> str:
        return phrase(app, "gw_rial", number=f"{n:,}".translate(DIGITS)).plain

    credit = ("gw_credit", money(record.amount, app))
    trace = ("pay_trace", str(record.id))
    status = p.status if p else "unknown"
    if p and p.credit_toman != record.amount:
        status = "mismatch"
    if p and status == "succeeded" and record.state == State.SETTLED:
        v = heading(app, "gw_done" if record.sandbox else "pay_paid")
        table(v, app, credit, ("gw_paid", rial(p.received_rial)), trace)
        if record.sandbox:
            line(v, app, "gw_unchanged")
        _button(v, app, "gw_history")
        return v
    if (
        p
        and status == "requires_payment"
        and p.url
        and not p.received_rial
        and record.state == State.UNKNOWN
        and app.buttons["pay_gateway"].visible
    ):
        v = heading(app, "gw_new" if record.sandbox else "gw_live")
        amount = phrase(app, "gw_rial", number=f"{p.amount_rial:,}".translate(DIGITS))
        assert v.blocks is not None
        v.blocks.append(
            InputRichBlockSectionHeading(text=rich_text(amount.html), size=2)
        )
        append(v, amount.html, amount.plain)
        table(v, app, credit, trace)
        line(
            v,
            app,
            "gw_unique" if record.sandbox else "gw_live_unique",
            details="gw_why",
        )
        if record.sandbox:
            line(v, app, "gw_no_money")
        _button(v, app, "pay_gateway", p.url)
    elif p and status in _REVIEW:
        key = _REVIEW[status]
        v = heading(app, key)
        details = [credit]
        if status in {"partially_paid", "overpaid", "requires_review"}:
            details.append(("gw_expected", rial(p.amount_rial)))
        if status in {"partially_paid", "overpaid"}:
            details.append(("gw_received", rial(p.received_rial)))
            if status == "partially_paid":
                details.append(("gw_remaining", rial(p.remaining_rial)))
            elif p.received_rial > p.amount_rial:
                details.append(("gw_extra", rial(p.received_rial - p.amount_rial)))
        table(v, app, *details, trace)
        line(v, app, key + "_note")
        line(v, app, "gw_wait")
    elif status in {"canceled", "expired"}:
        key = "gw_" + status
        v = heading(app, key)
        table(v, app, credit, trace)
        line(v, app, key + "_note")
    else:
        v = heading(app, "gw_processing" if status == "processing" else "pay_uncertain")
        table(v, app, credit, trace)
        line(v, app, "pay_no_repeat")
    _button(v, app, "gw_check")
    _button(v, app, "gw_history")
    return v
