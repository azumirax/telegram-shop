"""اعلام و بازیابی فاکتور ساختگی روی مرز واقعی HTTP، بدون امضا و شبکه."""

import asyncio
import base64
import json
from dataclasses import replace
from hashlib import sha256
from urllib.parse import parse_qs
from uuid import UUID, uuid4

import httpx
import pytest
from test_fragment_session import DEVICE, Provider
from test_fragment_source import DEST, DEST2, REF, SOURCE, STARS, TOKEN, fixture, one

from app.fragment_source import Invoice, Product
from app.fragment_source.confirmation import report, status, validate_confirmation
from app.fragment_source.connection import Unavailable
from app.fragment_source.inspection import InvoiceExpectation
from app.fragment_source.transport import ROOT

# قاب ساختگی فاقد هرگونه امضا یا تراکنش قابل اجرا
PACKET = bytes.fromhex("b5ee9c72") + bytes(range(150))
DIGEST = sha256(PACKET).digest()
DONE = {"mode": "done", "need_update": False, "req_id": REF}
PAGE = ROOT + "stars/buy"


class Receiver(Provider):
    def __init__(self, product: Product = STARS) -> None:
        self.product = product
        super().__init__()
        self.seen: list[dict[str, str]] = []
        self.confirm_reply: object = {"ok": True, "id": REF}
        self.state_replies: list[object] = [DONE]
        self.drop = False
        self.payment = uuid4()
        self.independent_id = uuid4()

    def handle(self, request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            params = parse_qs(request.content.decode())
            premium = self.product.kind == "premium"
            page = ROOT + "premium/gift" if premium else PAGE
            state = "updatePremiumState" if premium else "updateStarsBuyState"
            if params.get("method") in (["confirmReq"], [state]):
                assert request.url.host == "fragment.com" and request.url.path == "/api"
                assert request.url.query == b"hash=deadbeef"
                assert (
                    request.headers["referer"]
                    == page
                    == request.headers["x-aj-referer"]
                )
                assert all(len(val) == 1 for val in params.values())
                assert "stel_token=test" in request.headers["cookie"]
                self.seen.append({k: v[0] for k, v in params.items()})
                if params["method"] == ["confirmReq"]:
                    if self.drop:
                        raise httpx.ReadTimeout("never-log:" + params["boc"][0])
                    return httpx.Response(200, json=self.confirm_reply)
                return httpx.Response(200, json=self.state_replies.pop(0))
        return super().handle(request)

    async def start(self) -> None:
        await self.login()
        for payment, ref in (
            (self.payment, REF),
            (self.independent_id, "other-invoice"),
        ):
            assert await self.records.claim(payment, self.product)
            await self.records.remember(payment, ref)

    async def notify(
        self, invoice: Invoice, packet: bytes = PACKET, *, payment: UUID | None = None
    ) -> str:
        return await report(
            self.session,
            self.records,
            payment or self.payment,
            self.session.identity,
            invoice,
            packet,
            DIGEST,
        )

    async def poll(self, invoice: Invoice, *, polls: int = 1) -> str:
        return await status(
            self.session,
            self.records,
            self.payment,
            self.session.identity,
            invoice,
            polls=polls,
        )


def example(**changes: object) -> Invoice:
    raw = fixture()
    raw["confirm_params"] = {"id": REF}
    raw.update(changes)
    return one(raw)


@pytest.mark.parametrize("fallback", [True, False])
def test_report_and_follow_scoped_mode(fallback: bool) -> None:
    async def run() -> None:
        p = Receiver()
        await p.start()
        raw = fixture()
        if fallback:
            del raw["confirm_method"], raw["confirm_params"]
            raw["req_id"] = REF
        else:
            raw["confirm_params"] = {"id": REF, "opaque": "a+b/c=", "n": 20}
        invoice = one(raw)
        validate_confirmation(invoice)
        assert await p.notify(invoice) == "accepted"
        assert invoice.raw == raw
        assert len(p.seen) == 1
        form = p.seen[0]
        assert (
            form["account"] == p.payer.account()
            and json.loads(form["device"]) == DEVICE
        )
        assert form["boc"] == base64.b64encode(PACKET).decode("ascii")
        assert form["method"] == "confirmReq" and form["id"] == REF
        if not fallback:
            assert form["opaque"] == "a+b/c=" and form["n"] == "20"
        p.state_replies = [{"mode": "processing", "need_update": True, "id": REF}, DONE]
        assert await p.poll(invoice, polls=3) == "page_done"
        assert [x["mode"] for x in p.seen[1:]] == ["new", "processing"]
        assert all(
            x["method"] == "updateStarsBuyState"
            and x["id"] == REF
            and x["lv"] == "false"
            and x["dh"].isdigit()
            and "boc" not in x
            for x in p.seen[1:]
        )
        assert len(p.records.claimed) == 2

    asyncio.run(run())


def test_lost_confirmation_restart_poll_without_boc_or_duplicate(
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def run() -> None:
        p = Receiver()
        await p.start()
        invoice = example()
        p.drop = True
        with pytest.raises(Unavailable, match="offline") as failure:
            await p.notify(invoice)
        assert len(p.seen) == 1
        await p.session.close()
        p.restart()
        await p.session.connect("restore")
        assert await p.poll(invoice) == "page_done"
        assert [row["method"] for row in p.seen] == [
            "confirmReq",
            "updateStarsBuyState",
        ]
        assert "boc" not in p.seen[-1]
        assert not any(
            v in str(failure.value) + caplog.text
            for v in ("never-log", REF, p.seen[0]["boc"])
        )

    asyncio.run(run())


@pytest.mark.parametrize(
    "change",
    [
        {"confirm_method": "initBuyStarsRequest"},
        {"confirm_method": ""},
        {"confirm_method": False},
        {"confirm_url": "https://example.org/stars/buy"},
        {"confirm_params": {}},
        {"confirm_params": {"id": REF, "account": "other"}},
        {"confirm_params": {"id": REF, "method": "searchStarsRecipient"}},
        {"confirm_params": {"id": REF, "device": "other"}},
        {"confirm_params": {"id": REF, "BOC": "other"}},
        {"confirm_params": {"id": REF, "network": None}},
        {"confirm_params": {"id": REF, "chain": "-3"}},
        {"confirm_params": {"id": REF, "payment_method": "usdt_ton"}},
        {"confirm_params": {"id": REF, "nested": [0]}},
        {"confirm_params": {"id": REF, "redirect": "https://example.org"}},
        {"confirm_params": {"id": REF, "unsafe": "a\nb"}},
    ],
)
def test_preflight_refuses_untrusted_routing(change: dict[str, object]) -> None:
    with pytest.raises(Unavailable, match="changed"):
        validate_confirmation(example(**change))


def test_changed_packet_session_account_and_reference_refused_before_network() -> None:
    async def run() -> None:
        p = Receiver()
        await p.start()
        invoice = example()
        before = p.queries
        with pytest.raises(Unavailable, match="changed"):
            await p.notify(invoice, PACKET + b"x")
        with pytest.raises(Unavailable, match="changed"):
            await p.notify(invoice, payment=p.independent_id)
        with pytest.raises(Unavailable, match="unknown"):
            await p.notify(invoice, payment=uuid4())
        with pytest.raises(Unavailable, match="changed"):
            await p.notify(example(confirm_params={"id": REF, "telegram_id": 987}))
        with pytest.raises(Unavailable, match="changed"):
            await report(
                p.session,
                p.records,
                p.payment,
                replace(p.session.identity, telegram_id=101),
                invoice,
                PACKET,
                DIGEST,
            )
        with pytest.raises(Unavailable, match="changed"):
            await p.session.call(PAGE, "confirmReq", {"boc": "no"})
        with pytest.raises(Unavailable, match="changed"):
            await p.wire.request(
                PAGE, login=False, method="confirmReq", fields={"id": REF}
            )
        assert p.queries == before and not p.seen
        p.owner = 777
        with pytest.raises(Unavailable):
            await p.notify(invoice)
        assert not p.seen

    asyncio.run(run())


@pytest.mark.parametrize(
    "response",
    [
        {"ok": False},
        {"ok": True, "error": "private"},
        {"ok": True, "recipient_id": 200},
        {"ok": True, "id": "another"},
        {"need_login": True},
        {"challenge": True},
        {"payment_method": "other"},
    ],
)
def test_negative_ack_cannot_mark_confirmation(response: dict[str, object]) -> None:
    async def run() -> None:
        p = Receiver()
        await p.start()
        p.confirm_reply = response
        with pytest.raises(Unavailable) as error:
            await p.notify(example())
        assert len(p.seen) == 1 and "private" not in str(error.value)

    asyncio.run(run())


@pytest.mark.parametrize(
    "response",
    [
        {"mode": "done", "need_update": False},
        {"mode": "done", "need_update": True, "id": REF},
        {"mode": "done", "id": REF},
        {"ok": True, "id": REF},
        {"need_update": False, "id": REF},
        {**DONE, "pending": True},
        {**DONE, "pending": 0},
    ],
)
def test_uncorrelated_or_partial_state_never_means_delivery(
    response: dict[str, object],
) -> None:
    async def run() -> None:
        p = Receiver()
        await p.start()
        p.confirm_reply = {"pending": True}
        invoice = example()
        assert await p.notify(invoice) == "reported"
        p.state_replies = [response]
        assert await p.poll(invoice) == "pending"

    asyncio.run(run())


@pytest.mark.parametrize(
    "changed",
    [
        {"id": "another"},
        {"need_update": 0},
        {"mode": True},
        {"username": "other"},
        {"quantity": 51},
        {"telegram_id": 999},
        {"recipient_id": "wrong"},
    ],
)
def test_status_is_invoice_specific(changed: dict[str, object]) -> None:
    async def run() -> None:
        p = Receiver()
        await p.start()
        p.state_replies = [{**DONE, **changed}]
        with pytest.raises(Unavailable):
            await p.poll(example(), polls=2)
        assert len(p.seen) == 1 and "boc" not in p.seen[0]

    asyncio.run(run())


def test_done_mode_carries_only_for_the_identified_request() -> None:
    async def run() -> None:
        p = Receiver()
        await p.start()
        invoice = example()
        end = {"need_update": False, "req_id": REF}
        p.state_replies = [{"mode": "done", "need_update": True}, end]
        assert await p.poll(invoice, polls=2) == "pending"
        p.state_replies = [{"mode": "done", "need_update": True, "id": REF}, end]
        assert await p.poll(invoice, polls=2) == "page_done"
        assert [r["mode"] for r in p.seen] == ["new", "new", "new", "done"]

    asyncio.run(run())


@pytest.mark.parametrize(
    "product",
    [
        replace(STARS, amount=250),
        *(Product("premium", STARS.target, m) for m in (3, 6, 12)),
    ],
)
def test_customer_confirmation_recovers_only_the_bound_mode(
    product: Product,
) -> None:
    async def run() -> None:
        p = Receiver(product)
        await p.start()
        premium = product.kind == "premium"
        key = "months" if premium else "quantity"
        state = "updatePremiumState" if premium else "updateStarsBuyState"
        echo = {"recipient": TOKEN, "recipient_id": 222, key: product.amount, "id": REF}
        invoice = replace(example(**echo), product=product)
        expected = InvoiceExpectation(
            p.payment,
            product,
            222,
            TOKEN,
            REF,
            SOURCE,
            (DEST, DEST2),
            invoice.payment_nanoton,
            20_000_000,
            invoice.payment_nanoton + 20_000_000,
        )
        with pytest.raises(Unavailable):
            validate_confirmation(invoice)
        validate_confirmation(invoice, expected=expected)
        with pytest.raises(Unavailable):
            await report(
                p.session,
                p.records,
                p.payment,
                p.session.identity,
                invoice,
                PACKET,
                DIGEST,
                expected=replace(expected, payment=p.independent_id),
            )
        assert not p.seen
        p.confirm_reply = {**echo, "ok": True}
        assert (
            await report(
                p.session,
                p.records,
                p.payment,
                p.session.identity,
                invoice,
                PACKET,
                DIGEST,
                expected=expected,
            )
            == "accepted"
        )
        saved: list[str] = []

        async def checkpoint(value: str) -> None:
            # پیگیری یک درخواست، قفل نشست را هنگام ذخیره نگه ندارد.
            async with asyncio.timeout(1):
                await p.session.heartbeat()
            saved.append(value)

        async def poll() -> str:
            return await status(
                p.session,
                p.records,
                p.payment,
                p.session.identity,
                invoice,
                expected=expected,
                mode=saved[-1] if saved else "new",
                save_mode=checkpoint,
            )

        p.state_replies = [
            {**echo, "mode": "processing", "need_update": True},
            {**echo, **DONE},
            {**echo, "mode": "other", "recipient_id": p.owner},
        ]
        assert await poll() == "pending"
        await p.session.close()
        p.restart()
        await p.session.connect("restore")
        assert await poll() == "page_done"
        assert [r["method"] for r in p.seen] == ["confirmReq", state, state]
        assert [r["mode"] for r in p.seen[1:]] == ["new", "processing"]
        assert all(r["id"] == REF and "boc" not in r for r in p.seen[1:])
        with pytest.raises(Unavailable, match="changed"):
            await poll()
        assert saved == ["processing", "done"]

    asyncio.run(run())


@pytest.mark.parametrize(
    "conflict",
    [
        {"accepted": False},
        {"success": False},
        {"pending": True},
        {"status": "pending"},
        {"status": "failed"},
        {"status": "declined"},
        {"status": "FAILED"},
        {"status": None},
        {"status": False},
        {"status": "unknown"},
    ],
)
def test_customer_conflicting_ack_never_accepts(conflict: dict[str, object]) -> None:
    async def run() -> None:
        product = replace(STARS, amount=250)
        p = Receiver(product)
        await p.start()
        invoice = replace(example(recipient=TOKEN), product=product)
        expected = InvoiceExpectation(
            p.payment,
            product,
            222,
            TOKEN,
            REF,
            SOURCE,
            (DEST, DEST2),
            invoice.payment_nanoton,
            20_000_000,
            invoice.payment_nanoton + 20_000_000,
        )
        p.confirm_reply = {"id": REF, "ok": True, **conflict}
        assert (
            await report(
                p.session,
                p.records,
                p.payment,
                p.session.identity,
                invoice,
                PACKET,
                DIGEST,
                expected=expected,
            )
            == "reported"
        )
        assert len(p.seen) == 1

    asyncio.run(run())
