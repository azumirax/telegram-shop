"""نمونه مستقل یک بار اجرا، بدون ورودی یا خروجی مالی."""

import asyncio
import json
import sys
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import replace
from hashlib import sha256
from uuid import UUID, uuid4

from . import (
    Approval,
    Checkpoint,
    Claim,
    Limits,
    OfflineDevice,
    Order,
    Stop,
    _demo_message,
    sign_once,
)


def demo_invoice(order: Order, sender: str, amounts: tuple[int, ...]) -> bytes:
    return json.dumps(
        {
            "ok": True,
            "confirm_params": {"id": order.reference},
            "transaction": {
                "network": "-3",
                "from": sender,
                "validUntil": order.expires,
                "messages": [
                    _demo_message(order, i, amount) for i, amount in enumerate(amounts)
                ],
            },
        }
    ).encode()


def example(device: OfflineDevice, kind: str = "stars") -> Checkpoint:
    """فقط مقادیر آزمایشی، مستقل از موجودی، سفارش و نرخ واقعی."""
    units, winners = {
        "stars": (50, None),
        "premium": (3, None),
        "giveaway_stars": (1500, 3),
        "giveaway_premium": (6, 2),
    }[kind]
    order = Order(
        payment=uuid4(),
        order=uuid4(),
        reference=uuid4().hex,
        kind=kind,
        target_id=123 if winners is None else -1000000000123,
        recipient="demo_user" if winners is None else "demo_channel",
        units=units,
        winners=winners,
        principal=1000,
        seqno=1,
        expires=int(time.time()) + 300,
        revision=1,
    )
    amounts = (1000, 20)
    raw = demo_invoice(order, device.sender, amounts)
    approval = Approval(
        expected=order,
        sender=device.sender,
        network=-3,
        invoice_hash=sha256(raw).digest(),
        amounts=amounts,
        fee_estimate=6,
        fee_reserve=10,
        reserved=1030,
        simulation_ok=True,
        channel_admin=winners is not None,
    )
    limits = Limits(
        revision=1,
        seqno=1,
        order_cap=1030,
        auto_cap=1030,
        minute_left=1030,
        hour_left=1030,
        day_left=1030,
        available=1030,
        quoted_cost=100,
        current_cost=100,
        max_change_bps=100,
        paused=False,
    )
    return Checkpoint(order, approval, raw, limits)


class DemoStore:
    """بدل آزمایشی در حافظه همین اجرای نمونه. برای ذخیره پایدار یا اجرا در چند فرایند مناسب نیست."""

    def __init__(self, *data: Checkpoint) -> None:
        self.data = {item.order.payment: item for item in data}
        self.claims: dict[UUID, Claim] = {}
        self.alerts: list[str] = []
        self._lock = asyncio.Lock()

    async def load(self, payment: UUID) -> Checkpoint:
        return self.data[payment]

    async def event(self, payment: UUID) -> Claim | None:
        return self.claims.get(payment)

    async def claim(self, claim: Claim, checked: Checkpoint) -> bool:
        async with self._lock:
            if (
                self.data[claim.payment] != checked
                or claim != Claim.for_order(checked, claim.attempt)
                or claim.payment in self.claims
            ):
                return False
            for previous in self.claims.values():
                if (
                    previous.order == claim.order
                    or previous.reference == claim.reference
                    or (previous.wallet, previous.seqno) == (claim.wallet, claim.seqno)
                ):
                    return False
            self.claims[claim.payment] = claim
            return True

    @asynccontextmanager
    async def guard(self, claim: Claim) -> AsyncIterator[Checkpoint]:
        async with self._lock:
            if self.claims[claim.payment] != claim:
                raise Stop()
            yield await self.load(claim.payment)

    async def record(self, claim: Claim, digest: bytes) -> None:
        async with self._lock:
            if (
                self.claims[claim.payment] != claim
                or claim != Claim.for_order(self.data[claim.payment], claim.attempt)
                or claim.digest is not None
                or len(digest) != 32
            ):
                raise Stop()
            self.claims[claim.payment] = replace(claim, digest=digest)

    async def alert(self, payment: UUID, reason: str) -> None:
        self.alerts.append(reason)


async def demo() -> None:
    device = OfflineDevice()
    data = example(device)
    store = DemoStore(data)
    await sign_once(data.order.payment, store, device)


if __name__ == "__main__":
    if len(sys.argv) != 1:
        raise SystemExit(2)
    try:
        asyncio.run(demo())
    except Exception:  # noqa: BLE001 - no private data in stderr
        raise SystemExit(1) from None
    print("امضای آفلاین آزمایشی تایید شد. هیچ پیامی ارسال نشد.")
