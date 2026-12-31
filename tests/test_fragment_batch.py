"""آزمون خرید گروهی با کلاینت اصلی و پاسخ‌های ساختگی بدون ارتباط خارجی."""

import asyncio
import json
from collections.abc import Mapping
from dataclasses import replace
from uuid import UUID, uuid4

import pytest
from test_fragment_source import PACKAGE, STARS, TOKEN, Simulation, fixture

from app.fragment_source import MAX_MESSAGES, Product
from app.fragment_source.batch import (
    BatchItem,
    BatchStopped,
    PageStatus,
    PreparedBatch,
    lookup_batch,
    prepare_batch_once,
)
from app.fragment_source.client import Unavailable


class Group(Simulation):
    def __init__(self) -> None:
        super().__init__()
        self.started = 0

    async def call(
        self, page: str, method: str, fields: Mapping[str, str | int]
    ) -> tuple[int, bytes]:
        if method.startswith("search") or (
            "id" not in fields and method.startswith("update")
        ):
            return await super().call(page, method, fields)
        self.calls.append((method, fields))
        if method.startswith("init"):
            self.started += 1
            if self.mode == "lost" and self.started == 2:
                raise TimeoutError
            return 200, json.dumps(
                {"req_id": f"invoice-{self.started}", "amount": "1.0"}
            ).encode()
        ref = str(fields["id"])
        if method.startswith("get"):
            if self.mode == "expiry" and self.started == 2:
                self.now += 30
            raw = fixture(ref)
            tx = raw["transaction"]
            assert isinstance(tx, dict)
            tx["validUntil"] = self.now + 30
            return 200, json.dumps(raw).encode()
        assert method.startswith("update")
        if self.mode == "blocked" and ref == "invoice-2":
            return 403, b""
        return 200, json.dumps(
            {"id": ref, "need_update": ref != "invoice-1", "mode": "done"}
        ).encode()


def plan() -> tuple[BatchItem, ...]:
    return tuple(
        BatchItem(uuid4(), product, TOKEN)
        for product in (STARS, Product("premium", "demo_friend", 6), STARS)
    )


def test_validate_entire_batch_before_network() -> None:
    api = Group()
    a, b, _ = plan()
    for group in (
        (),
        (a, a),
        (a, replace(b, payment=UUID(int=0))),
        (a, replace(b, recipient="bad token")),
        (a, replace(b, product=PACKAGE)),
        (a,) * (MAX_MESSAGES + 1),
    ):
        with pytest.raises(Unavailable):
            asyncio.run(prepare_batch_once(api.client(), group))
    assert not api.calls and not api.claimed


def test_mixed_group_preserves_invoices_and_independent_tracking() -> None:
    async def run() -> None:
        api = Group()
        items = plan()
        result = await prepare_batch_once(api.client(), items, clock=lambda: api.now)
        assert result.payments == tuple(item.payment for item in items)
        assert result.transaction.fee_nanoton == 0
        assert len(result.transaction.messages) == 6
        for item, invoice in zip(items, result.transaction.invoices, strict=True):
            assert invoice.raw == fixture(api.ids[item.payment])
            assert invoice.product == item.product
        prior = {item.payment: item.product for item in items}
        assert list((await lookup_batch(api.client(), prior)).values()) == [
            PageStatus("page_done"),
            PageStatus("pending"),
            PageStatus("pending"),
        ]
        api.mode = "blocked"
        before = len(api.calls)
        assert list((await lookup_batch(api.client(), prior)).values()) == [
            PageStatus("page_done"),
            PageStatus("unknown", "blocked"),
            PageStatus("unknown", "blocked"),
        ]
        assert len(api.calls) == before + 2 and api.started == 3

    asyncio.run(run())


@pytest.mark.parametrize("failure", ["lost", "expiry"])
def test_partial_preparation_never_restarts_or_splits(failure: str) -> None:
    async def run() -> None:
        api = Group()
        api.mode = failure
        a, b, c = items = plan()
        with pytest.raises(BatchStopped) as stopped:
            await prepare_batch_once(api.client(), items, clock=lambda: api.now)
        assert stopped.value.attempted == (a.payment, b.payment)
        assert c.payment not in api.claimed and TOKEN not in repr(stopped.value)
        api.mode = ""
        with pytest.raises(BatchStopped, match="claimed"):
            await prepare_batch_once(api.client(), items, clock=lambda: api.now)
        assert api.started == 2
        statuses = await lookup_batch(
            api.client(), {i.payment: i.product for i in items}
        )
        assert statuses[a.payment].state == "page_done"
        assert statuses[b.payment].state == (
            "unidentified" if failure == "lost" else "pending"
        )
        assert statuses[c.payment].state == "unknown"
        assert api.started == 2

    asyncio.run(run())


def test_too_many_messages_stops_before_next_invoice() -> None:
    api = Group()
    items = tuple(BatchItem(uuid4(), STARS, TOKEN) for _ in range(MAX_MESSAGES))
    with pytest.raises(BatchStopped, match="changed"):
        asyncio.run(prepare_batch_once(api.client(), items, clock=lambda: api.now))
    assert api.started == 1


def test_concurrent_submission_prepares_each_payment_once() -> None:
    async def run() -> None:
        api = Group()
        items = plan()
        outcomes = await asyncio.gather(
            *(
                prepare_batch_once(api.client(), items, clock=lambda: api.now)
                for _ in range(2)
            ),
            return_exceptions=True,
        )
        assert sum(isinstance(outcome, PreparedBatch) for outcome in outcomes) == 1
        assert (
            sum(
                isinstance(outcome, BatchStopped) and outcome.reason == "claimed"
                for outcome in outcomes
            )
            == 1
        )
        assert api.started == len(items) == len(api.ids)

    asyncio.run(run())
