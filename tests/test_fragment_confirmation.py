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
from test_fragment_source import REF, STARS, fixture, one

from app.fragment_source import Invoice
from app.fragment_source.confirmation import report, status, validate_confirmation
from app.fragment_source.connection import Unavailable
from app.fragment_source.transport import ROOT

# قاب ساختگی فاقد هرگونه امضا یا تراکنش قابل اجرا
PACKET = bytes.fromhex("b5ee9c72") + bytes(range(150))
DIGEST = sha256(PACKET).digest()
DONE = {"mode": "done", "need_update": False, "req_id": REF}
PAGE = ROOT + "stars/buy"


class Receiver(Provider):
    def __init__(self) -> None:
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
            if params.get("method") in (["confirmReq"], ["updateStarsBuyState"]):
                assert request.url.host == "fragment.com" and request.url.path == "/api"
                assert request.url.query == b"hash=deadbeef"
                assert (
                    request.headers["referer"]
                    == PAGE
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
            assert await self.records.claim(payment, STARS)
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
