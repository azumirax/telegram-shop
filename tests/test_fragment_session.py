"""ارتباط واقعی httpx با پاسخ‌دهنده محلی ساختگی و بدون شبکه."""

import asyncio
import base64
import json
import time
from urllib.parse import parse_qs
from uuid import uuid4

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from test_fragment_source import NOW, REF, SOURCE, STARS, TOKEN, Simulation, fixture

from app.fragment_source import Product
from app.fragment_source.client import Payer, UnsignedClient
from app.fragment_source.connection import Connection, Readiness, Unavailable
from app.fragment_source.ownership import WalletError, proof_digest, proof_timestamp
from app.fragment_source.session import (
    Answer,
    Challenge,
    Identity,
    ServerSession,
)
from app.fragment_source.transport import ROOT, Wire
from app.fragment_source.vault import COOKIE_KEYS, Session

DEVICE: dict[str, object] = {
    "platform": "test",
    "appName": "demo",
    "appVersion": "1",
    "maxProtocolVersion": 2,
    "features": [],
}


class Memory:
    def __init__(self) -> None:
        self.saved: Session | None = None
        self.until = -1
        self.challenges: set[str] = set()

    async def load(self) -> Session | None:
        return self.saved

    async def save(self, cookies: dict[str, str], expires_at: int) -> None:
        self.saved = cookies.copy(), expires_at

    async def revoke(self) -> None:
        self.saved = None

    async def pause(self, until: int) -> None:
        self.until = until

    async def paused(self) -> bool:
        return self.until == 0 or self.until > time.time()

    async def consume(self, challenge: str) -> None:
        if challenge in self.challenges:
            raise Unavailable("session")
        self.challenges.add(challenge)


class Provider:
    def __init__(self) -> None:
        self.store = Memory()
        self.key = Ed25519PrivateKey.generate()
        self.payer = Payer(
            SOURCE, self.key.public_key().public_bytes_raw().hex(), "YQ=="
        )
        self.posts: list[str] = []
        self.alerts: list[Readiness] = []
        self.queries = 0
        self.owner = 100
        self.nonce = "demo-1"
        self.status = 200
        self.error = ""
        self.records = Simulation()
        self.restart()

    def restart(self) -> None:
        self.connection = Connection(
            timeout=3,
            spacing=0.00001,
            rate_floor=1,
            on_stop=self.alerts.append,
        )
        self.wire = Wire(
            self.connection, self.store, backend=httpx.MockTransport(self.handle)
        )
        self.session = ServerSession(
            self.wire,
            Identity(100, self.payer),
            identify=self.identify,
            device=DEVICE,
            lifetime=120,
            approval_timeout=20,
        )
        self.client = UnsignedClient(
            self.session,
            self.records,
            self.payer,
            connection=self.connection,
            clock=lambda: NOW,
        )

    def identify(self, html: bytes) -> tuple[int, str] | None:
        return (self.owner, SOURCE) if b"demo-authenticated" in html else None

    async def prove(self, challenge: Challenge) -> Answer:
        assert challenge.domain == "fragment.com" and challenge.address == SOURCE
        assert challenge.payload == self.nonce
        now = int(time.time())
        key = Ed25519PrivateKey.generate() if self.error == "bad-proof" else self.key
        signature = key.sign(proof_digest(SOURCE, challenge.payload, now))
        item = {
            "name": "ton_proof",
            "proof": {
                "timestamp": now,
                "payload": challenge.payload,
                "domain": {"lengthBytes": 12, "value": "fragment.com"},
                "signature": base64.b64encode(signature).decode(),
            },
        }
        return Answer(self.payer.account().encode(), json.dumps(item).encode())

    async def telegram(self) -> str:
        return "demo-token"

    async def login(self) -> None:
        await self.session.connect("login", wallet=self.prove, telegram=self.telegram)

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.queries += 1
        assert request.url.host == "fragment.com" and request.url.scheme == "https"
        if self.status != 200:
            return httpx.Response(
                self.status,
                headers={"retry-after": "240", "location": "https://example.com"},
            )
        cookie = request.headers.get("cookie", "")
        if request.method == "GET":
            if self.error == "blocked":
                return httpx.Response(200, content=b"cf-chl-test")
            if self.error == "offline":
                raise httpx.ReadTimeout("private details")
            if self.error == "large":
                return httpx.Response(200, content=b"x" * 1048577)
            content = f'/api?hash=deadbeef Wallet.init({{"ton_proof":"{self.nonce}"}})'
            if "stel_token=test" in cookie and "stel_ton_token=demo" in cookie:
                content += " demo-authenticated"
            return httpx.Response(
                200,
                text=content,
                headers={"set-cookie": "stel_ssid=id; Path=/; Secure"},
            )
        assert request.url.path == "/api" and request.url.query == b"hash=deadbeef"
        assert request.headers["referer"] == request.headers["x-aj-referer"]
        data = parse_qs(request.content.decode())
        method = data["method"][0]
        self.posts.append(method)
        assert "stel_ssid=id" in cookie
        if method == "checkTonProofAuth":
            assert type(json.loads(data["proof"][0])["timestamp"]) is int
            assert json.loads(data["proof"][0])["domain"] == {
                "value": "fragment.com",
                "lengthBytes": 12,
            }
            assert json.loads(data["device"][0]) == DEVICE
            return httpx.Response(
                200,
                json={"ok": True},
                headers={"set-cookie": "stel_ton_token=demo; Path=/; Secure"},
            )
        if method == "logIn":
            assert data["auth"] == ["demo-token"]
            return httpx.Response(
                200,
                json={"ok": True},
                headers={"set-cookie": "stel_token=test; Path=/; Secure"},
            )
        assert "stel_token=test" in cookie and "stel_ton_token=demo" in cookie
        if self.error == "expired":
            return httpx.Response(200, json={"need_ton": True})
        if method.startswith("search"):
            if self.error == "wrong-recipient":
                return httpx.Response(
                    200, json={"found": {"recipient": TOKEN, "telegram_id": 999}}
                )
            return httpx.Response(200, json={"found": {"recipient": TOKEN}})
        if method.startswith("init"):
            if self.error == "lost":
                raise httpx.ReadTimeout("sensitive request")
            assert data["payment_method"] == ["ton"]
            return httpx.Response(200, json={"amount": "1.000000001", "req_id": REF})
        if method.startswith("get"):
            assert json.loads(data["device"][0]) == DEVICE
            assert data["account"] == [self.payer.account()]
            return httpx.Response(200, json=fixture())
        return httpx.Response(200, json={"ok": True})


@pytest.mark.parametrize(
    "change",
    [
        "chain",
        "publicKey",
        "walletStateInit",
        "address",
        "payload",
        "length",
        "extra",
        "error",
    ],
)
def test_wallet_item_must_match_before_login(change: str) -> None:
    async def run() -> None:
        p = Provider()

        async def wallet(request: Challenge) -> Answer:
            answer = await p.prove(request)
            account = json.loads(answer.account)
            item = json.loads(answer.item)
            if change in account:
                account[change] = "-3"
            elif change == "payload":
                item["proof"]["payload"] = "different"
            elif change == "length":
                item["proof"]["domain"]["lengthBytes"] = 11
            elif change == "extra":
                item["proof"]["messages"] = []
            else:
                item = {"name": "ton_proof", "error": {"code": 400}}
            return Answer(json.dumps(account).encode(), json.dumps(item).encode())

        with pytest.raises(WalletError, match="^session$") as err:
            await p.session.connect("login", wallet=wallet, telegram=p.telegram)
        assert err.value.code == {
            "payload": "proof_challenge",
            "length": "proof_domain",
            "extra": "proof_format",
            "error": "proof_format",
        }.get(change, "account_format")
        assert not p.posts and not p.store.saved and not p.wire.cookies
        assert p.store.challenges == {p.nonce}

    asyncio.run(run())


@pytest.mark.parametrize(
    "bad",
    [
        True,
        False,
        None,
        0,
        -1,
        1.25,
        "",
        "01",
        " 1",
        "+1",
        "1.0",
        "1e9",
        "۱۲۳",
        "1\n",
        str(2**63),
        2**63,
        "9" * 1024,
    ],
)
def test_only_exact_unix_seconds(bad: object) -> None:
    with pytest.raises(WalletError) as err:
        proof_timestamp(bad)
    assert err.value.code == "proof_timestamp"


@pytest.mark.parametrize(
    "case", ["decimal", "milliseconds", "past", "future", "malformed", "signature"]
)
def test_signed_proof_timestamp_and_failure_state(case: str) -> None:
    async def run() -> None:
        p = Provider()

        async def approve(challenge: Challenge) -> Answer:
            answer = await p.prove(challenge)
            item = json.loads(answer.item)
            proof = item["proof"]
            proof["timestamp"] = {
                "milliseconds": str(challenge.issued * 1000),
                "past": str(challenge.issued - 1),
                "future": str(challenge.expires),
                "malformed": "123.4",
            }.get(case, str(proof["timestamp"]))
            if case == "signature":
                proof["signature"] = base64.b64encode(bytes(64)).decode()
            return Answer(answer.account, json.dumps(item).encode())

        if case == "decimal":
            await p.session.connect("login", wallet=approve, telegram=p.telegram)
            assert p.posts == ["checkTonProofAuth", "logIn"]
            return
        with pytest.raises(WalletError) as err:
            await p.session.connect("login", wallet=approve, telegram=p.telegram)
        assert err.value.code == {
            "malformed": "proof_timestamp",
            "signature": "proof_signature",
        }.get(case, "proof_time_window")
        assert p.connection.state == Readiness.AUTH_REQUIRED
        assert p.store.challenges == {p.nonce}
        assert not p.posts and not p.store.saved and not p.wire.cookies

    asyncio.run(run())


@pytest.mark.parametrize(
    "product",
    [
        STARS,
        Product("premium", "demo_friend", 3),
        Product("premium", "demo_friend", 6),
        Product("premium", "demo_friend", 12),
        Product("giveaway_stars", "demo_channel", 500, 1),
        Product("giveaway_premium", "demo_channel", 3, 1),
    ],
)
def test_full_session_until_unsigned_invoice(product: Product) -> None:
    async def run() -> None:
        p = Provider()
        with pytest.raises(Unavailable):
            await p.client.resolve(product)
        assert p.queries == 0
        await p.login()
        assert p.store.saved and p.store.saved[0].keys() == COOKIE_KEYS
        assert p.posts == ["checkTonProofAuth", "logIn"]
        expiry = p.store.saved[1]
        p.restart()
        await p.session.connect("restore")
        p.nonce = "demo-2"
        await p.session.connect("refresh", wallet=p.prove)
        assert p.store.saved[1] == expiry
        recipient = await p.client.resolve(product)
        invoice = await p.client.prepare_once(
            uuid4(), product, recipient=recipient, channel_admin=True, available=product
        )
        assert invoice.raw == fixture() and invoice.fee_nanoton == 0
        assert p.posts.count("checkTonProofAuth") == 2 and p.posts.count("logIn") == 1
        await p.session.revoke()
        assert not p.wire.cookies and p.store.saved is None
        p.restart()
        with pytest.raises(Unavailable, match="session"):
            await p.session.connect("restore")

    asyncio.run(run())


@pytest.mark.parametrize(
    "status,reason",
    [
        (302, "response"),
        (401, "session"),
        (403, "blocked"),
        (429, "limited"),
        (503, "server"),
    ],
)
def test_no_retry_or_downgrade(status: int, reason: str) -> None:
    async def run() -> None:
        p = Provider()
        await p.login()
        p.status = status
        before = p.queries
        with pytest.raises(Unavailable, match=reason):
            await p.client.resolve(STARS)
        assert before + 1 == p.queries and len(p.alerts) == 1
        if status in {429, 403}:
            assert (
                p.store.until == 0
                if status == 403
                else p.store.until >= time.time() + 230
            )
            p.restart()
            with pytest.raises(Unavailable, match="limited"):
                await p.session.connect("restore")
            assert before + 1 == p.queries

    asyncio.run(run())


@pytest.mark.parametrize(
    "error,reason",
    [
        ("blocked", "blocked"),
        ("bad-proof", "session"),
        ("large", "response"),
        ("offline", "offline"),
    ],
)
def test_unsafe_bootstrap(error: str, reason: str) -> None:
    async def run() -> None:
        p = Provider()
        p.error = error
        with pytest.raises(Unavailable, match=reason):
            await p.login()
        assert (
            not p.posts and not p.store.saved and p.connection.state != Readiness.READY
        )
        assert p.alerts == [p.connection.state]

    asyncio.run(run())


def test_no_replay_after_lost_initialization() -> None:
    async def run() -> None:
        p = Provider()
        await p.login()
        p.error = "lost"
        payment = uuid4()
        with pytest.raises(Unavailable, match="offline"):
            await p.client.prepare_once(payment, STARS, recipient=TOKEN)
        p.restart()
        p.error = ""
        await p.session.connect("restore")
        assert await p.client.lookup(payment, STARS) == "unidentified"
        with pytest.raises(Unavailable, match="claimed"):
            await p.client.prepare_once(payment, STARS, recipient=TOKEN)
        assert p.posts.count("initBuyStarsRequest") == 1

    asyncio.run(run())


def test_recheck_identity_and_proof() -> None:
    async def run() -> None:
        p = Provider()
        await p.login()
        p.restart()
        with pytest.raises(Unavailable, match="session"):
            await p.session.connect("refresh", wallet=p.prove)
        assert p.posts.count("checkTonProofAuth") == 1
        p.nonce = "demo-2"
        await p.login()
        p.owner += 1
        with pytest.raises(Unavailable, match="session"):
            await p.session.connect("restore")
        assert p.store.saved is None

    asyncio.run(run())


def test_revoked_during_approval() -> None:
    async def run() -> None:
        p = Provider()

        async def revoke(challenge: Challenge) -> Answer:
            await p.session.revoke()
            return await p.prove(challenge)

        with pytest.raises(Unavailable):
            await p.session.connect("login", wallet=revoke, telegram=p.telegram)
        assert not p.posts and not p.store.saved and not p.wire.cookies

    asyncio.run(run())


def test_expired_session_and_invalid_destinations() -> None:
    async def run() -> None:
        p = Provider()
        await p.login()
        before = p.queries
        for page, method in (
            (ROOT + "stars/buy", "confirmReq"),
            (ROOT, "logIn"),
            ("https://example.org", "updateStarsBuyState"),
        ):
            with pytest.raises(Unavailable):
                await p.wire.request(page, login=False, method=method)
        assert before == p.queries
        p.error = "expired"
        with pytest.raises(Unavailable, match="session"):
            await p.client.resolve(STARS)
        assert not p.store.saved and p.connection.state == Readiness.AUTH_REQUIRED

    asyncio.run(run())
