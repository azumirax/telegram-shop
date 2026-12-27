"""نمونه مستقل یک بار اجرا، بدون ورودی یا خروجی مالی."""

import asyncio
import json
import sys
import time
from hashlib import sha256
from uuid import UUID, uuid4

from . import (
    Approval,
    Checkpoint,
    Limits,
    OfflineDevice,
    Order,
    Stop,
    _demo_message,
    sign_once,
)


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
    raw = json.dumps(
        {
            "ok": True,
            "confirm_params": {"id": order.reference},
            "transaction": {
                "network": "-3",
                "from": device.sender,
                "validUntil": order.expires,
                "messages": [
                    _demo_message(order, i, amount) for i, amount in enumerate(amounts)
                ],
            },
        }
    ).encode()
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
        self.claims: dict[UUID, Checkpoint] = {}
        self.results: dict[UUID, bytes] = {}
        self.alerts: list[str] = []
        self._lock = asyncio.Lock()

    async def load(self, payment: UUID) -> Checkpoint:
        return self.data[payment]

    async def claim(self, payment: UUID, checked: Checkpoint) -> bool:
        async with self._lock:
            if self.data[payment] != checked or payment in self.claims:
                return False
            for previous in self.claims.values():
                if (
                    previous.order.order == checked.order.order
                    or previous.order.reference == checked.order.reference
                    or (previous.approval.sender, previous.order.seqno)
                    == (checked.approval.sender, checked.order.seqno)
                ):
                    return False
            self.claims[payment] = checked
            return True

    async def record(self, payment: UUID, digest: bytes) -> None:
        async with self._lock:
            if self.claims[payment] != self.data[payment] or payment in self.results:
                raise Stop()
            self.results[payment] = digest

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
