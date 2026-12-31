"""فاکتورهای ساختگی نسخه اختصاصی. هیچ کلید، نشست یا درخواست شبکه‌ای لازم نیست."""

import asyncio
import base64
import binascii
import json
from collections.abc import Mapping
from copy import deepcopy
from dataclasses import replace
from unittest.mock import AsyncMock, patch
from uuid import UUID, uuid4

import pytest

from app.fragment_source import (
    STARS_GIVEAWAY_PACKAGES,
    Invoice,
    Product,
    account_id,
    combine_prepared,
    prepare_transaction,
)
from app.fragment_source.client import (
    Payer,
    ReviewError,
    Unavailable,
    UnsignedClient,
    _principal,
)
from app.fragment_source.connection import Connection, Readiness

NOW = 2_000_000_000
SOURCE = "0:" + "ac" * 32
DEST = "0:" + "fa" * 32
DEST2 = "0:" + "cd" * 32
STARS = Product("stars", "demo_friend", 50)
PACKAGE = Product("giveaway_stars", "demo_channel", 1500, 3)
REF = "demo-invoice"
TOKEN = "demo-recipient"
PAYER = Payer(SOURCE, "af" * 32, "")


def fixture(req: str = REF) -> dict[str, object]:
    return {
        "transaction": {
            "from": SOURCE,
            "validUntil": NOW + 30,
            "network": "-239",
            "messages": [
                {
                    "address": DEST,
                    "amount": "1000000001",
                    "payload": "AP8A",
                    "stateInit": "YQ==",
                },
                {"address": DEST2, "amount": "15000001", "payload": "_wM"},
            ],
        },
        "ok": True,
        "confirm_params": {"id": req, "meta": [1, "b"]},
        "confirm_method": "confirmReq",
    }


def one(data: dict[str, object], req: str = REF, reserve: int = 0) -> Invoice:
    return prepare_transaction(
        data,
        product=STARS,
        req_id=req,
        sender_address=SOURCE,
        payment_nanoton=1_000_000_001,
        now=NOW,
        gas_reserve_nanoton=reserve,
    )


def test_single_preserves_every_message_even_if_last_looks_like_a_fee() -> None:
    raw = fixture()
    original = deepcopy(raw)
    invoice = one(raw, reserve=50_000_000)
    assert raw == original == invoice.raw
    raw.clear()
    invoice.raw.clear()
    assert invoice.raw == original
    assert [m.address for m in invoice.messages] == [DEST, DEST2]
    assert [m.amount for m in invoice.messages] == [1_000_000_001, 15_000_001]
    assert [m.payload for m in invoice.messages] == [b"\0\xff\0", b"\xff\x03"]
    assert [m.state_init for m in invoice.messages] == [b"a", None]
    assert invoice.fee_nanoton == 0
    assert invoice.required_nanoton == 1_065_000_002
    assert invoice.sender_address == SOURCE and invoice.valid_until == NOW + 30
    assert all(v not in repr(invoice) for v in (SOURCE, DEST, REF))
    assert STARS.target not in repr(STARS)
    assert DEST not in repr(invoice.messages)


def test_group_exact_originals_earliest_expiry_and_one_reserve() -> None:
    a = one(fixture(), reserve=30)
    raw = fixture("other")
    tx = raw["transaction"]
    assert isinstance(tx, dict)
    tx["validUntil"] = NOW + 10
    tx["messages"].reverse()
    b = one(raw, "other", reserve=55)
    batch = combine_prepared([a, b], now=NOW)
    assert batch.messages == a.messages + b.messages and batch.fee_nanoton == 0
    assert (
        batch.payment_nanoton == 2_000_000_002
        and batch.required_nanoton == 2_030_000_059
    )
    assert batch.gas_reserve_nanoton == 55 and batch.valid_until == NOW + 10
    assert [i.raw for i in batch.invoices] == [fixture(), raw]
    for group, t in (([a, a], NOW), ([], NOW), ([a, b], NOW + 10)):
        with pytest.raises(ValueError):
            combine_prepared(group, now=t)
    tx["from"] = DEST2
    c = prepare_transaction(
        raw,
        product=STARS,
        req_id="other",
        sender_address=DEST2,
        payment_nanoton=1_000_000_001,
        now=NOW,
    )
    with pytest.raises(ValueError):
        combine_prepared([a, c], now=NOW)


def test_v5r1_capacity_counts_original_messages_only() -> None:
    raw = fixture()
    tx = raw["transaction"]
    assert isinstance(tx, dict)
    tx["messages"] = [tx["messages"][0]] * 255
    full = one(raw)
    assert len(full.messages) == 255
    with pytest.raises(ValueError):
        combine_prepared([full, one(fixture("more"), "more")], now=NOW)
    tx["messages"].append(tx["messages"][0])
    with pytest.raises(ValueError):
        one(raw)


@pytest.mark.parametrize(
    "bad",
    [
        {"from": DEST2},
        {"network": "-3"},
        {"validUntil": NOW},
        {"validUntil": True},
        {"valid_until": NOW + 5},
        {"messages": []},
        {"messages": [{"address": DEST, "amount": True}]},
        {"messages": [{"address": DEST, "amount": 1}]},
        {"messages": [{"address": DEST, "amount": "1.000000001"}]},
        {"messages": [{"address": DEST, "amount": "1000000001", "payload": "@@@"}]},
        {"messages": [{"address": DEST, "amount": "1000000001", "mode": 128}]},
        {
            "messages": [
                {
                    "address": DEST,
                    "amount": "1000000001",
                    "state_init": "YQ==",
                    "stateInit": "YQ==",
                }
            ]
        },
    ],
)
def test_refuse_invalid_invoice(bad: dict[str, object]) -> None:
    raw = fixture()
    tx = raw["transaction"]
    assert isinstance(tx, dict)
    tx.update(bad)
    with pytest.raises(ValueError):
        one(raw)


def test_missing_expiry_or_foreign_reference_or_currency() -> None:
    raw = fixture()
    tx = raw["transaction"]
    assert isinstance(tx, dict)
    del tx["validUntil"]
    for case in (raw, {**fixture(), "payment_method": "usdt_ton"}, fixture("foreign")):
        with pytest.raises(ValueError):
            one(case)


def test_friendly_and_raw_same_account_but_reject_testnet() -> None:
    for tag in (0x11, 0x51, 0x91):
        body = bytes((tag, 0)) + bytes.fromhex(SOURCE[2:])
        text = base64.urlsafe_b64encode(
            body + binascii.crc_hqx(body, 0).to_bytes(2, "big")
        ).decode()
        if tag & 128:
            with pytest.raises(ValueError):
                account_id(text)
        else:
            assert account_id(text) == account_id(SOURCE)


def test_library_totals_do_not_imply_live_options() -> None:
    assert STARS_GIVEAWAY_PACKAGES == {
        500,
        1000,
        1500,
        2500,
        5000,
        10000,
        25000,
        35000,
        50000,
        100000,
        150000,
        500000,
        1000000,
    }
    for total in STARS_GIVEAWAY_PACKAGES:
        limit = min(total // 100, 10_000)
        replace(PACKAGE, amount=total, winners=limit)
        with pytest.raises(ValueError):
            replace(PACKAGE, amount=total, winners=limit + 1)
    for wrong in (15000, True, 0):
        with pytest.raises(ValueError):
            replace(PACKAGE, amount=wrong)
    for months in (3, 6, 12):
        Product("giveaway_premium", "channel", months, 24000)
    for winners in (0, 24001, True, None):
        with pytest.raises(ValueError):
            Product("giveaway_premium", "channel", 3, winners)
    for amount in (49, 10_000_001, False):
        with pytest.raises(ValueError):
            replace(STARS, amount=amount)
    with pytest.raises(ValueError):
        Product("premium", "user", 4)
    with pytest.raises(ValueError):
        replace(STARS, winners=1)


class Simulation:
    def __init__(self) -> None:
        self.claimed: dict[UUID, Product] = {}
        self.ids: dict[UUID, str] = {}
        self.calls: list[tuple[str, Mapping[str, str | int]]] = []
        self.mode = ""
        self.status = 200
        self.alerts: list[Readiness] = []
        self.now = NOW
        self.revocation: Connection | None = None

    async def claim(self, payment: UUID, product: Product) -> bool:
        if payment in self.claimed:
            return False
        self.claimed[payment] = product
        return True

    async def prior(self, payment: UUID, product: Product) -> str | None:
        if self.claimed.get(payment) != product:
            raise ValueError
        return self.ids.get(payment)

    async def remember(self, payment: UUID, req_id: str) -> None:
        assert payment in self.claimed and payment not in self.ids
        if self.mode == "storage":
            raise RuntimeError("private storage fault")
        self.ids[payment] = req_id

    async def call(
        self, page: str, method: str, fields: Mapping[str, str | int]
    ) -> tuple[int, bytes]:
        assert page in (
            "https://fragment.com/stars/buy",
            "https://fragment.com/premium/gift",
            "https://fragment.com/stars/giveaway",
            "https://fragment.com/premium/giveaway",
        )
        self.calls.append((method, fields))
        raw: dict[str, object] = {"ok": True}
        if self.mode == "private":
            raise RuntimeError("private demo")
        if self.mode == "session":
            return 200, b'{"need_ton":true}'
        if self.mode == "challenge":
            return 200, b'{"ok":true,"challenge":true}'
        if self.mode == "missing":
            return 200, b'{"ok":true}'
        if self.mode == "duplicate":
            return 200, b'{"ok":true,"ok":false}'
        if method.startswith("search"):
            raw["found"] = {"recipient": TOKEN}
        elif method.startswith("init"):
            assert self.claimed
            if self.mode == "lost_init":
                raise TimeoutError("private demo")
            if self.revocation:
                self.revocation.revoke()
            raw.update(req_id=REF, amount="1.000000001")
            if self.mode == "changed":
                raw["quantity"] = 99
            if self.mode == "precision":
                raw["amount"] = "1.0000000011"
        elif method.startswith("get"):
            assert REF in self.ids.values()
            if self.mode == "timeout":
                raise TimeoutError("private demo")
            raw = fixture()
        elif "id" in fields:
            if self.mode == "hang":
                await asyncio.Future[None]()
            if self.mode == "once":
                self.mode = ""
                raise ConnectionError
            raw.update(
                id="other" if self.mode == "wrong" else REF,
                mode="done",
                need_update=False,
            )
            if self.mode == "wrong_target":
                raw["username"] = "other"
            if self.mode == "wrong_package":
                raw["stars"] = 500
        return self.status, json.dumps(raw).encode()

    def connection(self, *, timeout: float = 1) -> Connection:
        return Connection(
            timeout=timeout,
            spacing=0.0001,
            rate_floor=60,
            clock=lambda: self.now,
            on_stop=self.alerts.append,
        )

    def client(self, connection: Connection | None = None) -> UnsignedClient:
        if connection is None:
            connection = self.connection()
            connection.authorize(expires_at=NOW + 60)
        return UnsignedClient(
            self, self, PAYER, connection=connection, clock=lambda: self.now
        )


@pytest.mark.parametrize(
    ("product", "expected"),
    [
        (STARS, {"quantity": 50}),
        (Product("premium", "demo_friend", 12), {"months": 12}),
        (PACKAGE, {"stars": 1500, "quantity": 3}),
        (
            Product("giveaway_premium", "demo_channel", 6, 7),
            {"months": 6, "quantity": 7},
        ),
    ],
)
def test_no_payment_or_launch(product: Product, expected: dict[str, int]) -> None:
    async def run() -> None:
        api = Simulation()
        client = api.client()
        key = uuid4()
        recipient = await client.resolve(product)
        assert recipient == TOKEN
        invoice = await client.prepare_once(
            key, product, recipient=recipient, available=product, channel_admin=True
        )
        assert invoice.product == product and invoice.raw == fixture()
        assert invoice.payment_nanoton == 1_000_000_001 and invoice.fee_nanoton == 0
        assert api.ids == {key: REF}
        assert api.calls[-2][1] == {
            "recipient": TOKEN,
            "payment_method": "ton",
            **expected,
        }
        assert await client.lookup(key, product) == "page_done"
        assert all(
            m.startswith(("search", "update", "init", "get")) for m, _ in api.calls
        )
        api.mode = "wrong"
        with pytest.raises(Unavailable, match="changed"):
            await client.lookup(key, product)

    asyncio.run(run())


@pytest.mark.parametrize(
    ("body", "code", "reason"),
    [
        (b'{"ok":true,"ok":false}', "search_format", "response"),
        (b'{"error":"private demo"}', "search_rejected", "response"),
        (
            b'{"error":"Already subscribed private demo"}',
            "search_subscribed",
            "response",
        ),
        (b'{"error":"Select one of the Star packages"}', "search_package", "response"),
        (b'{"error":"You can buy up to 100"}', "search_limit", "response"),
        (b'{"ok":false}', "search_ack", "response"),
        (b'{"payment_method":"usdt_ton"}', "search_currency", "response"),
        (b'{"ok":true}', "search_missing", "response"),
        (b'{"found":false}', "search_missing", "recipient"),
        (b'{"found":"private demo"}', "search_found", "response"),
        (b'{"found":{"myself":1}}', "search_self", "recipient"),
        (b'{"found":{"myself":true,"username":"other"}}', "search_username", "changed"),
        (b'{"found":{"myself":true,"recipient":"a b"}}', "search_token", "response"),
    ],
)
def test_search_diagnostics_preserve_stop_policy(
    body: bytes, code: str, reason: str
) -> None:
    api = Simulation()
    connection = api.connection()
    connection.authorize(expires_at=NOW + 60)
    call = AsyncMock(
        side_effect=[(200, b'{"ok":true,"mode":"new","need_update":true}'), (200, body)]
    )
    with patch.object(api, "call", call), pytest.raises(ReviewError) as error:
        asyncio.run(api.client(connection).resolve_self(STARS, 123))
    assert error.value.code == code and error.value.reason == reason
    assert str(error.value) == reason
    assert call.await_count == 2 and not api.claimed
    assert connection.state == (
        Readiness.READY if reason == "recipient" else Readiness.UNKNOWN
    )


@pytest.mark.parametrize(
    ("mode", "code", "claimed"),
    [
        ("private", "state_transport", False),
        ("duplicate", "state_format", False),
        ("precision", "init_amount", True),
        ("storage", "intent_remember", True),
    ],
)
def test_review_error_stage_and_no_duplicate(
    mode: str, code: str, claimed: bool
) -> None:
    api = Simulation()
    api.mode = mode
    payment = uuid4()
    with pytest.raises(ReviewError) as error:
        asyncio.run(api.client().prepare_once(payment, STARS, recipient=TOKEN))
    assert error.value.code == code
    assert error.value.reason == "response"
    assert (payment in api.claimed) is claimed
    assert sum(method.startswith("init") for method, _ in api.calls) == int(claimed)


def test_external_ton_amounts_stay_strict() -> None:
    assert _principal("0.1") == 100_000_000
    assert _principal("2.46") == 2_460_000_000
    for value in ("۰٫۱", "2,46", " 0.1", 0.1, "1e-1", "2.4600000001", True):
        with pytest.raises(Unavailable, match="^response$"):
            _principal(value)


def test_no_init_without_verified_option_admin_or_recipient() -> None:
    async def run() -> None:
        api = Simulation()
        for option, admin, recipient in (
            (None, True, TOKEN),
            (PACKAGE, False, TOKEN),
            (replace(PACKAGE, target="other"), True, TOKEN),
            (replace(PACKAGE, amount=1000), True, TOKEN),
            (replace(PACKAGE, winners=1), True, TOKEN),
            (PACKAGE, True, "wrong"),
        ):
            with pytest.raises(Unavailable):
                await api.client().prepare_once(
                    uuid4(),
                    PACKAGE,
                    recipient=recipient,
                    available=option,
                    channel_admin=admin,
                )
        assert not api.claimed and not any(m.startswith("init") for m, _ in api.calls)

    asyncio.run(run())


@pytest.mark.parametrize(
    ("status", "mode", "error"),
    [
        (403, "", "blocked"),
        (401, "", "session"),
        (200, "duplicate", "response"),
        (200, "private", "response"),
        (200, "session", "session"),
        (200, "changed", "changed"),
        (200, "precision", "response"),
        (200, "timeout", "offline"),
    ],
)
def test_blocked_or_unknown_does_not_retry(status: int, mode: str, error: str) -> None:
    async def run() -> None:
        api = Simulation()
        api.mode, api.status = mode, status
        key = uuid4()
        with pytest.raises(Unavailable, match=error) as info:
            await api.client().prepare_once(key, STARS, recipient=TOKEN)
        assert "private demo" not in str(info.value)
        if key in api.claimed:
            assert api.ids[key] == REF
            api.mode = ""
            with pytest.raises(Unavailable, match="claimed"):
                await api.client().prepare_once(key, STARS, recipient=TOKEN)
            assert await api.client().lookup(key, STARS) == "page_done"
            assert sum(m.startswith("init") for m, _ in api.calls) == 1
            assert sum(m.startswith("get") for m, _ in api.calls) <= 1
        else:
            assert len(api.calls) == 1

    asyncio.run(run())


def test_lookup_after_restart_bound_to_previous_intent() -> None:
    async def run() -> None:
        api = Simulation()
        payment = uuid4()
        assert await api.claim(payment, PACKAGE)
        assert await api.client().lookup(payment, PACKAGE) == "unidentified"
        with pytest.raises(ValueError):
            await api.client().lookup(payment, replace(PACKAGE, winners=2))
        assert not api.calls
        await api.remember(payment, REF)
        for mode in ("wrong_target", "wrong_package"):
            api.mode = mode
            with pytest.raises(Unavailable, match="changed"):
                await api.client().lookup(payment, PACKAGE)
        api.mode = ""
        api.status = 403
        with pytest.raises(Unavailable, match="blocked"):
            await api.client().lookup(payment, PACKAGE)
        assert len(api.calls) == 3
        assert all(
            method == "updateStarsGiveawayState" and fields["id"] == REF
            for method, fields in api.calls
        )

    asyncio.run(run())


@pytest.mark.parametrize(
    ("status", "mode", "state"),
    [
        (401, "", Readiness.AUTH_REQUIRED),
        (200, "session", Readiness.AUTH_REQUIRED),
        (403, "", Readiness.LIMITED),
        (429, "", Readiness.LIMITED),
        (503, "", Readiness.DISRUPTED),
        (200, "challenge", Readiness.LIMITED),
        (200, "missing", Readiness.UNKNOWN),
        (200, "duplicate", Readiness.UNKNOWN),
    ],
)
def test_shared_connection_stops_queued_work(
    status: int, mode: str, state: Readiness
) -> None:
    async def run() -> None:
        api = Simulation()
        connection = api.connection()
        connection.authorize(expires_at=NOW + 60)
        key = uuid4()
        assert await api.claim(key, STARS)
        await api.remember(key, REF)
        api.status, api.mode = status, mode
        failures = await asyncio.gather(
            api.client(connection).lookup(key, STARS, retry_read=True),
            api.client(connection).prepare_once(uuid4(), STARS, recipient=TOKEN),
            return_exceptions=True,
        )
        assert all(isinstance(exc, Unavailable) for exc in failures)
        assert len(api.calls) == 1 and api.claimed == {key: STARS}
        assert connection.state == state and api.alerts == [state]
        if status == 429:
            with pytest.raises(Unavailable, match="limited"):
                connection.authorize(expires_at=NOW + 60)
            assert connection.state == Readiness.LIMITED

    asyncio.run(run())


def test_revoke_during_init_does_not_lose_id_or_expose_link() -> None:
    async def run() -> None:
        api = Simulation()
        key = uuid4()
        connection = api.connection()
        client = api.client(connection)
        with pytest.raises(Unavailable, match="unknown"):
            await client.resolve(STARS)
        assert not api.calls
        connection.authorize(expires_at=NOW + 1)
        api.now += 1
        with pytest.raises(Unavailable, match="expired"):
            await client.resolve(STARS)
        assert api.alerts == [Readiness.EXPIRED] and not api.calls
        connection.authorize(expires_at=NOW + 60)
        api.revocation = connection
        with pytest.raises(Unavailable, match="session"):
            await client.prepare_once(key, STARS, recipient=TOKEN)
        assert api.alerts[-1] == Readiness.AUTH_REQUIRED and api.ids == {key: REF}
        assert not any(m.startswith("get") for m, _ in api.calls)
        restarted = api.connection()
        with pytest.raises(Unavailable, match="unknown"):
            await api.client(restarted).lookup(key, STARS)
        restarted.authorize(expires_at=NOW + 60)
        assert await api.client(restarted).lookup(key, STARS) == "page_done"
        assert api.calls[-1][1]["id"] == REF
        assert sum(m.startswith("init") for m, _ in api.calls) == 1

    asyncio.run(run())


def test_timeout_never_recreates_invoice_and_lookup_retry_is_bounded() -> None:
    async def run() -> None:
        api = Simulation()
        key = uuid4()
        connection = api.connection(timeout=0.01)
        connection.authorize(expires_at=NOW + 60)
        client = api.client(connection)
        api.mode = "lost_init"
        with pytest.raises(Unavailable, match="offline"):
            await client.prepare_once(key, STARS, recipient=TOKEN)
        assert api.alerts == [Readiness.DISRUPTED]
        assert await client.lookup(key, STARS) == "unidentified"
        connection.authorize(expires_at=NOW + 60)
        with pytest.raises(Unavailable, match="claimed"):
            await client.prepare_once(key, STARS, recipient=TOKEN)
        assert sum(m.startswith("init") for m, _ in api.calls) == 1
        await api.remember(key, REF)
        api.mode = "once"
        assert await client.lookup(key, STARS, retry_read=True) == "page_done"
        assert api.calls[-2] == api.calls[-1]
        api.mode = "hang"
        count = len(api.calls)
        with pytest.raises(Unavailable, match="offline"):
            await client.lookup(key, STARS, retry_read=True)
        assert len(api.calls) == count + 2 and api.calls[-2] == api.calls[-1]
        assert connection.state == Readiness.DISRUPTED

    asyncio.run(run())


def test_storage_failure_after_init_stops_without_retry_or_raw_error() -> None:
    async def run() -> None:
        api = Simulation()
        connection = api.connection()
        connection.authorize(expires_at=NOW + 60)
        client = api.client(connection)
        key = uuid4()
        api.mode = "storage"
        with pytest.raises(Unavailable, match="^response$"):
            await client.prepare_once(key, STARS, recipient=TOKEN)
        assert api.alerts == [Readiness.UNKNOWN] and api.claimed == {key: STARS}
        assert await client.lookup(key, STARS) == "unidentified"
        assert api.calls[-1][0].startswith("init")
        connection.authorize(expires_at=NOW + 60)
        with pytest.raises(Unavailable, match="claimed"):
            await client.prepare_once(key, STARS, recipient=TOKEN)
        assert sum(m.startswith("init") for m, _ in api.calls) == 1

    asyncio.run(run())


@pytest.mark.parametrize(
    "product",
    [STARS, *(Product("premium", "demo_friend", term) for term in (3, 6, 12))],
)
def test_customer_search_binds_token_and_observed_identity(product: Product) -> None:
    class Customer(Simulation):
        customer_orders = True
        found: dict[str, object]

        async def call(
            self, page: str, method: str, fields: Mapping[str, str | int]
        ) -> tuple[int, bytes]:
            code, data = await super().call(page, method, fields)
            if method.startswith("search"):
                assert fields == {
                    "query": product.target,
                    **(
                        {"quantity": ""}
                        if product.kind == "stars"
                        else {"months": product.amount}
                    ),
                }
                data = json.dumps({"found": self.found}).encode()
            return code, data

    async def run() -> None:
        # پاسخ نسخهٔ تثبیت‌شده فیلد نام نمایشی و توکن دارد.
        found: dict[str, object] = {"name": "Example", "recipient": TOKEN}
        for change in (
            {"telegram_id": 123},
            {"recipient_id": None},
            {"recipient": "other"},
            {"username": "another_user"},
            {"telegram_id": 123, "recipient_id": 456},
            {},
        ):
            api = Customer()
            api.found = found
            client = api.client()
            assert await client.resolve_customer(product) == (TOKEN, None)
            api.found = found | change
            payment = uuid4()
            if change:
                with pytest.raises(Unavailable):
                    await client.prepare_once(payment, product, recipient=TOKEN)
                assert not api.claimed
            else:
                invoice = await client.prepare_once(payment, product, recipient=TOKEN)
                assert invoice.req_id == REF
                assert api.calls[-2][1]["recipient"] == TOKEN
        with pytest.raises(Unavailable, match="recipient"):
            await Simulation().client().resolve_customer(product)

    asyncio.run(run())


def test_premium_already_subscribed_does_not_stop_other_customer_searches() -> None:
    class Customer(Simulation):
        customer_orders = True

        async def call(
            self, page: str, method: str, fields: Mapping[str, str | int]
        ) -> tuple[int, bytes]:
            if method == "searchPremiumGiftRecipient":
                return 200, b'{"error":"Already subscribed"}'
            return await super().call(page, method, fields)

    async def run() -> None:
        api = Customer()
        client = api.client()
        with pytest.raises(ReviewError, match="recipient"):
            await client.resolve_customer(Product("premium", STARS.target, 6))
        assert await client.resolve_customer(STARS) == (TOKEN, None)
        assert not api.alerts and not api.claimed

    asyncio.run(run())
