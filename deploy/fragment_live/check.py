"""آزمون لینوکس در شبکه بسته. حساب، دستگاه، پل و پاسخ‌دهندگان ساختگی‌اند."""

import asyncio
import base64
import json
import secrets
import time
import unittest
from collections.abc import Mapping
from contextlib import nullcontext
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, Mock, patch
from urllib.parse import parse_qs, urlsplit

import httpx
from nacl.public import Box, PrivateKey, PublicKey
from nacl.signing import SigningKey
from ton_core import (
    NetworkGlobalID,
    StateInit,
    WalletV5Data,
    WalletV5SubwalletID,
)
from ton_core import PublicKey as TonKey

from app.fragment_source.client import Payer, ReviewError
from app.fragment_source.connection import Connection, Readiness, Unavailable
from app.fragment_source.live import LiveIdentity
from app.fragment_source.oauth import OAuthError
from app.fragment_source.ownership import WalletError, proof_digest
from app.fragment_source.session import (
    Challenge,
    Identity,
    ServerSession,
    _wallet_proof,
)
from app.fragment_source.transport import Wire
from app.fragment_source.vault import Vault, VaultError
from deploy.fragment_live.bridge import _answer, connect
from deploy.fragment_live.profile import Profile, Profiles
from deploy.fragment_review import _CODE, _encode


class LiveTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.key = SigningKey.generate()
        pub = bytes(self.key.verify_key)
        data = WalletV5Data(
            TonKey(pub), WalletV5SubwalletID(network=NetworkGlobalID.MAINNET)
        )
        root = StateInit(code=_CODE, data=data.serialize()).serialize()
        self.payer = Payer("0:" + root.hash.hex(), pub.hex(), _encode(root))
        self.device = {
            "platform": "iphone",
            "appName": "tonkeeper",
            "appVersion": "2.3.367",
            "maxProtocolVersion": 2,
            "features": [
                "SendTransaction",
                {"name": "SendTransaction", "maxMessages": 255},
            ],
        }
        # ساخت پاسخ خام مستقل از serializer حساب Fragment.
        self.address: dict[str, object] = {
            "name": "ton_addr",
            "network": "-239",
            "address": "0:" + root.hash.hex(),
            "publicKey": pub.hex(),
            "walletStateInit": base64.b64encode(root.to_boc()).decode(),
        }
        self.now = int(time.time())
        self.challenge = Challenge(
            "local-only", self.now, self.now + 90, self.payer.address
        )
        signature = self.key.sign(
            proof_digest(self.payer.address, self.challenge.payload, self.now)
        ).signature
        self.proof: dict[str, object] = {
            "timestamp": str(self.now),
            "payload": self.challenge.payload,
            "domain": {"value": "fragment.com", "lengthBytes": 12},
            "signature": base64.b64encode(signature).decode(),
        }

    def _event(self, *items: Mapping[str, object]) -> dict[str, object]:
        return {
            "event": "connect",
            "id": 1,
            "payload": {"items": items, "device": self.device},
        }

    @staticmethod
    def _packet(session: PublicKey, event: dict[str, object]) -> bytes:
        peer = PrivateKey.generate()
        enc = Box(peer, session).encrypt(json.dumps(event).encode())
        return json.dumps(
            {
                "from": bytes(peer.public_key).hex(),
                "message": base64.b64encode(enc).decode(),
            }
        ).encode()

    def _verify(self, event: dict[str, object]) -> dict[str, object]:
        key = PrivateKey.generate()
        result = _answer(self._packet(key.public_key, event), key, self.payer)
        return _wallet_proof(result, self.payer, self.challenge)

    async def test_profile_restart(self) -> None:
        with TemporaryDirectory() as tmp:
            folder = Path(tmp)
            key = secrets.token_bytes(32)
            profiles = Profiles(folder, key, "account")
            async with profiles.writer():
                self.assertIsNone(await profiles.read())
                p = Profile(Identity(31, self.payer), "tonkeeper", self.device, "demo")
                await profiles.store(p)
            self.assertNotIn(
                self.payer.address.encode(), (folder / "profile.v1").read_bytes()
            )
            self.assertEqual(await Profiles(folder, key, "account").read(), p)
            with self.assertRaises(VaultError):
                await Profiles(folder, key, "different").read()

    async def test_bound_session_restores_and_rechecks_account(self) -> None:
        """پس از تایید محلی هویت، فقط کوکی‌های ساختگی و کلیدهای موقت روی لینوکس."""
        identity = Identity(2**32 + 7, self.payer)
        cookies = {
            "stel_dt": "0",
            "stel_ssid": "sample-session",
            "stel_token": "sample-telegram",
            "stel_ton_token": "sample-wallet",
        }
        page: dict[str, object] = {
            "logged_in": True,
            "version": 2,
            "address": self.payer.address,
            "user_id": str(identity.telegram_id),
        }

        def get(request: httpx.Request) -> httpx.Response:
            self.assertEqual(
                (request.method, str(request.url)), ("GET", "https://fragment.com/")
            )
            if "stel_token=sample-telegram" not in request.headers["cookie"]:
                raise AssertionError("missing cookie")
            return httpx.Response(200, text="Wallet.init(" + json.dumps(page) + ");")

        with TemporaryDirectory() as tmp:
            folder = Path(tmp)
            key = secrets.token_bytes(32)
            profiles = Profiles(folder, key, "owner")
            vault = Vault(folder, key, "session")
            control = Connection(
                timeout=5, spacing=0.001, rate_floor=1, on_stop=lambda _: None
            )
            async with profiles.writer():
                wire = Wire(control, vault, backend=httpx.MockTransport(get))
                wire.cookies.update(cookies)
                live = LiveIdentity(identity, wire)
                live.oauth_verified = True
                self.assertEqual(
                    live(b"Wallet.init(" + json.dumps(page).encode() + b");"),
                    (identity.telegram_id, identity.payer.address),
                )
                await profiles.store(
                    Profile(identity, "tonkeeper", self.device, live.binding)
                )
                await vault.save(cookies, int(time.time()) + 120)
                await wire.aclose()
            self.assertNotIn(b"sample-telegram", (folder / "session.v1").read_bytes())
            restarted = Profiles(folder, key, "owner")
            async with restarted.writer():
                profile = await restarted.read()
                assert profile is not None
                restored = Vault(folder, key, "session")
                wire = Wire(control, restored, backend=httpx.MockTransport(get))
                subject = LiveIdentity(profile.identity, wire, profile.binding)
                session = ServerSession(
                    wire,
                    profile.identity,
                    identify=subject,
                    device=profile.device,
                    lifetime=120,
                    approval_timeout=30,
                )
                try:
                    del page["user_id"]
                    await session.connect("restore")
                    self.assertEqual(control.state, Readiness.READY)
                    page["telegram_id"] = str(identity.telegram_id)
                    await session.heartbeat()
                    page["user_id"] = str(identity.telegram_id + 1)
                    with self.assertRaises(OAuthError) as error:
                        await session.heartbeat()
                    self.assertEqual(error.exception.code, "fragment_page_account")
                    self.assertIsNone(await restored.load())
                    self.assertFalse(wire.cookies)
                finally:
                    await session.close()

    async def test_bridge_to_proof(self) -> None:
        challenge = self.challenge
        display = AsyncMock()
        wire = Mock(spec=Wire)
        wire.connection = Connection(
            timeout=5, spacing=1, rate_floor=10, on_stop=lambda _: None
        )
        items: list[dict[str, object]] = [
            self.address,
            {"name": "ton_proof", "proof": self.proof},
        ]

        def handle(req: httpx.Request) -> httpx.Response:
            self.assertEqual(req.method, "GET")
            self.assertEqual(req.url.host, "bridge.tonapi.io")
            session = PublicKey(bytes.fromhex(req.url.params["client_id"]))
            data = self._packet(session, self._event(*items))
            return httpx.Response(
                200,
                headers={"Content-Type": "text/event-stream"},
                stream=httpx.ByteStream(b": ping\n\ndata: " + data + b"\r\n\r\n"),
            )

        result = await connect(
            wire,
            challenge,
            self.payer,
            "tonkeeper",
            display,
            backend=httpx.MockTransport(handle),
        )
        self.assertEqual(result.device, self.device)
        account = json.loads(result.account)
        self.assertEqual(account["chain"], "-239")
        self.assertNotIn("network", account)
        self.assertEqual(
            _wallet_proof(result, self.payer, challenge)["timestamp"], self.now
        )
        self.assertEqual(
            _wallet_proof(result, self.payer, challenge)["payload"], challenge.payload
        )
        assert display.await_args is not None
        request = json.loads(
            parse_qs(urlsplit(display.await_args.args[0]).query)["r"][0]
        )
        self.assertEqual(
            request["manifestUrl"], "https://fragment.com/tonconnect-manifest.json"
        )
        self.assertEqual(
            [r["name"] for r in request["items"]], ["ton_addr", "ton_proof"]
        )
        self.assertEqual(request["items"][0], {"name": "ton_addr", "network": "-239"})
        items.append({"name": "unexpected"})
        with self.assertRaises(Unavailable):
            await connect(
                wire,
                challenge,
                self.payer,
                "tonkeeper",
                display,
                backend=httpx.MockTransport(handle),
            )

    def test_numeric_sdk_time_and_reversed_items(self) -> None:
        proof = {"name": "ton_proof", "proof": {**self.proof, "timestamp": self.now}}
        self.assertEqual(
            self._verify(self._event(proof, self.address))["timestamp"], self.now
        )

    def test_bad_account(self) -> None:
        proof = {"name": "ton_proof", "proof": self.proof}
        for field, value, code in [
            ("network", "-3", "account_network"),
            ("network", -239, "account_network"),
            ("chain", "-239", "account_network"),
            ("chain", "-3", "account_network"),
            ("address", "0:" + "42" * 32, "account_address"),
            ("publicKey", "ab" * 32, "account_public_key"),
            ("walletStateInit", "YQ==", "account_state_init"),
            ("unexpected", True, "account_format"),
        ]:
            with (
                self.subTest(field=field, value=value),
                self.assertRaises(WalletError) as err,
            ):
                self._verify(self._event({**self.address, field: value}, proof))
            self.assertEqual(err.exception.code, code)
        legacy = self.address.copy()
        legacy["chain"] = legacy.pop("network")
        with self.assertRaises(WalletError) as err:
            self._verify(self._event(legacy, proof))
        self.assertEqual(err.exception.code, "account_network")

    def test_errors_are_fixed_codes(self) -> None:
        private = "sensitive-test-message"
        item = {"name": "ton_proof", "error": {"code": 400, "message": private}}
        for event, code in [
            (
                {
                    "event": "connect_error",
                    "id": 1,
                    "payload": {"code": 300, "message": private},
                },
                "wallet_declined",
            ),
            (self._event(self.address, item), "wallet_unsupported"),
            (self._event(self.address, self.address), "wallet_items"),
            (
                {**self._event(self.address, item), "response": {"result": private}},
                "wallet_event",
            ),
        ]:
            with self.subTest(code=code), self.assertRaises(WalletError) as err:
                self._verify(event)
            self.assertEqual(err.exception.code, code)
            self.assertEqual(err.exception.reason, "session")
            self.assertNotIn(private, str(err.exception))

    def test_malformed_or_unreadable_packet(self) -> None:
        key = PrivateKey.generate()
        other = self._packet(PrivateKey.generate().public_key, self._event())
        for data, code in [(b"{}", "bridge_packet"), (other, "bridge_decrypt")]:
            with self.subTest(code=code), self.assertRaises(WalletError) as err:
                _answer(data, key, self.payer)
            self.assertEqual(err.exception.code, code)

    async def test_amount_reprompts_without_rounding_or_echo(self) -> None:
        from deploy.fragment_live.runtime import _MAX_NANO, _amount, _ton

        console = AsyncMock()
        invalid = [
            "",
            "0",
            "۰٫۰",
            "-1",
            "+1",
            "1,2",
            "1e2",
            "NaN",
            "1.0000000001",
            "9223372036.854775808",
            "private-test-value",
        ]
        console.ask.side_effect = [*invalid, "٠٫٠٠٠٠٠٠٠٠١"]
        self.assertEqual(await _amount(console, "fee"), 1)
        self.assertEqual(console.send.await_count, len(invalid))
        self.assertNotIn("private-test-value", str(console.send.await_args_list))
        self.assertEqual(_ton(10**9), "1")
        self.assertEqual(_ton(1), "0.000000001")
        self.assertEqual(_ton(_MAX_NANO), "9223372036.854775807")
        console.ask.side_effect = [_ton(_MAX_NANO), _ton(_MAX_NANO - 1)]
        self.assertEqual(
            await _amount(console, "fee", maximum=_MAX_NANO - 1), _MAX_NANO - 1
        )
        console.ask.side_effect = [_ton(_MAX_NANO)]
        self.assertEqual(await _amount(console, "total", minimum=_MAX_NANO), _MAX_NANO)

    async def test_amount_stops_on_console_failure(self) -> None:
        from deploy.fragment_live.runtime import _amount

        for error in [Unavailable("response"), Unavailable("session"), TimeoutError()]:
            console = AsyncMock()
            console.ask.side_effect = error
            with self.assertRaises(type(error)):
                await _amount(console, "fee")
            console.ask.assert_awaited_once()
            console.send.assert_not_awaited()

    async def test_long_review_input_stays_local(self) -> None:
        from deploy.fragment_live.console import client

        reader = AsyncMock()
        reader.readline.side_effect = [b'["ask","fee"]\n', b'["ok","ready"]\n']
        writer = Mock(drain=AsyncMock(), wait_closed=AsyncMock())
        with (
            patch("os.isatty", return_value=True),
            patch("os.tcgetpgrp", return_value=1),
            patch("os.getpgrp", return_value=1),
            patch("asyncio.open_unix_connection", return_value=(reader, writer)),
            patch("getpass.getpass", side_effect=["۹" * 90, "0.1"]),
            patch("builtins.print") as display,
        ):
            self.assertEqual(await client("review"), 0)
        self.assertNotIn("۹" * 90, str(display.call_args_list))
        self.assertEqual(
            [call.args[0] for call in writer.write.call_args_list],
            [b"review\n", b"0.1\n"],
        )

    @patch.dict("os.environ", REVIEW_FEE_LIMIT_TON="")
    async def test_review_retries_only_invalid_field(self) -> None:
        from deploy.fragment_live.runtime import Runtime

        instance = Mock(spec=Runtime)
        instance.monitor = Mock()
        instance.intents = Mock()
        instance.notices = Mock()
        instance.notices.monitor.return_value = nullcontext()
        session = instance.monitor.session
        session.price = AsyncMock(return_value=1_250_000_001)
        console = AsyncMock()
        console.ask.side_effect = [
            "demo_account",
            "bad-fee",
            "۰٫۱",
            "bad-total",
            "1.35",
            "1.350000001",
        ]
        with (
            patch("deploy.fragment_live.runtime.Service"),
            patch("deploy.fragment_live.runtime.ReviewOrders") as factory,
        ):
            orders = factory.return_value
            orders.lookup = AsyncMock(
                side_effect=["new", "pending", "pending", "pending"]
            )
            result = Mock(review=None)
            result.summary.return_value = {"status": "reviewed"}
            orders.review = AsyncMock(return_value=result)
            await Runtime.reviews(instance, console, lookup=False)
        labels = [call.args[0] for call in console.ask.await_args_list]
        self.assertTrue(all(label.isascii() for label in labels))
        self.assertEqual(labels[1:3], [labels[1]] * 2)
        self.assertEqual(labels[3:], [labels[3]] * 3)
        self.assertIn("1.350000001", labels[3])
        self.assertIn("1.350000001", str(console.send.await_args_list))
        session.price.assert_awaited_once()
        self.assertEqual(orders.lookup.await_count, 4)
        orders.review.assert_awaited_once()
        fields = orders.review.await_args.kwargs
        self.assertEqual(fields["price"], 1_250_000_001)
        self.assertEqual(fields["fee_limit"], 100_000_000)
        self.assertEqual(fields["total_limit"], 1_350_000_001)

    @patch.dict("os.environ", REVIEW_FEE_LIMIT_TON="0.1")
    async def test_review_username_only_skips_prior_and_caps_each_product(self) -> None:
        from deploy.fragment_live.runtime import Runtime

        instance = Mock(spec=Runtime)
        instance.monitor = Mock()
        instance.intents = Mock()
        instance.notices = Mock()
        instance.notices.monitor.return_value = nullcontext()
        prices = [12_100_000_001, 22_430_000_000, 40_000_000_001]
        instance.monitor.session.price = AsyncMock(side_effect=prices)
        console = AsyncMock()
        console.ask.side_effect = ["demo_account"]
        with (
            patch("deploy.fragment_live.runtime.Service"),
            patch("deploy.fragment_live.runtime.ReviewOrders") as factory,
        ):
            orders = factory.return_value
            orders.lookup = AsyncMock(side_effect=["pending", "new", "new", "new"])
            result = Mock(review=None)
            result.summary.return_value = {"status": "reviewed"}
            orders.review = AsyncMock(return_value=result)
            await Runtime.reviews(instance, console, lookup=False)
        console.ask.assert_awaited_once()
        self.assertIn("username", console.ask.await_args.args[0])
        self.assertTrue(console.ask.await_args.args[0].isascii())
        self.assertIn("TON Center", str(console.mock_calls[:2]))
        self.assertNotIn("demo_account", str(console.send.await_args_list))
        self.assertIn("stars_50 pending", str(console.send.await_args_list))
        self.assertEqual(orders.review.await_count, 3)
        for call, price, months in zip(
            orders.review.await_args_list, prices, (3, 6, 12), strict=True
        ):
            product = call.args[0]
            self.assertEqual((product.kind, product.amount), ("premium", months))
            self.assertEqual(call.kwargs["price"], price)
            self.assertEqual(call.kwargs["fee_limit"], 100_000_000)
            self.assertEqual(call.kwargs["total_limit"], price + 100_000_000)

    async def test_round_two_gate_and_routing(self) -> None:
        from deploy.fragment_live.runtime import Runtime

        instance = Mock(spec=Runtime)
        instance.intents = Mock(customer_orders=False)
        instance.lock = asyncio.Lock()
        instance.monitor = Mock()
        instance.status.return_value = "ready payments=off"
        instance.reviews = AsyncMock()
        for flag in ("", "off", "1", "true", "Approved", "approved "):
            console = AsyncMock()
            with patch.dict("os.environ", REVIEW_SECOND_ROUND=flag):
                await Runtime.execute(instance, console, "review2")
            console.send.assert_awaited_once_with(
                "stopped review2 approval_required", "failed"
            )
            instance.reviews.assert_not_awaited()
            console.ask.assert_not_awaited()
        for action, flag, lookup, second in (
            ("lookup2", "off", True, True),
            ("lookup", "approved", True, False),
            ("review", "approved", False, False),
            ("review2", "approved", False, True),
        ):
            console = AsyncMock()
            instance.reviews.reset_mock()
            with patch.dict("os.environ", REVIEW_SECOND_ROUND=flag):
                await Runtime.execute(instance, console, action)
            instance.reviews.assert_awaited_once_with(
                console, lookup=lookup, second_round=second
            )
            console.send.assert_awaited_once_with("ready payments=off", "ok")
        instance.reviews.reset_mock()
        with self.assertRaises(Unavailable):
            await Runtime.execute(instance, AsyncMock(), "review3")
        async with instance.lock:
            console = AsyncMock()
            await Runtime.execute(instance, console, "review2")
            console.send.assert_awaited_once_with("busy", "failed")
        instance.reviews.assert_not_awaited()

    @patch.dict("os.environ", REVIEW_TARGET_SOURCE="history", REVIEW_FEE_LIMIT_TON="")
    async def test_saved_target_never_asks_or_estimates(self) -> None:
        from app.fragment_review import review_products
        from deploy.fragment_live.runtime import Runtime

        for second_round in (False, True):
            for lookup in (False, True):
                instance = Mock(spec=Runtime)
                instance.monitor = Mock()
                instance.intents = Mock()
                instance.notices = Mock()
                instance.notices.monitor.return_value = nullcontext()
                console = AsyncMock()
                products = review_products("demo_account")
                with (
                    patch("deploy.fragment_live.runtime.Service"),
                    patch("deploy.fragment_live.runtime.ReviewOrders") as factory,
                    patch("deploy.fragment_live.runtime.ToncenterEstimate") as fee,
                ):
                    orders = factory.return_value
                    orders.saved_products = AsyncMock(return_value=products)
                    orders.lookup = AsyncMock(
                        side_effect=["pending", "unidentified", "new", "page_done"]
                    )
                    orders.review = AsyncMock()
                    await Runtime.reviews(
                        instance, console, lookup=lookup, second_round=second_round
                    )
                    self.assertIs(
                        factory.call_args.kwargs["second_round"], second_round
                    )
                    orders.saved_products.assert_awaited_once_with()
                    self.assertEqual(
                        tuple(c.args[0] for c in orders.lookup.await_args_list),
                        products,
                    )
                    console.ask.assert_not_awaited()
                    orders.review.assert_not_awaited()
                    instance.monitor.session.price.assert_not_called()
                    fee.assert_not_called()
                    visible = str(console.mock_calls)
                    self.assertIn("Status only", visible)
                    self.assertNotIn("demo_account", visible)
                    self.assertNotIn("TON Center", visible)

    async def test_saved_target_never_falls_back_to_prompt(self) -> None:
        from deploy.fragment_live.runtime import Runtime

        for source in ("history", "", "invalid"):
            instance = Mock(spec=Runtime)
            instance.monitor = Mock()
            instance.intents = Mock()
            console = AsyncMock()
            with (
                patch.dict("os.environ", REVIEW_TARGET_SOURCE=source),
                patch("deploy.fragment_live.runtime.Service"),
                patch("deploy.fragment_live.runtime.ReviewOrders") as factory,
                self.assertRaises(Unavailable),
            ):
                orders = factory.return_value
                orders.saved_products = AsyncMock(side_effect=Unavailable("changed"))
                await Runtime.reviews(instance, console, lookup=False)
            self.assertEqual(
                instance.stage,
                "review_history" if source == "history" else "review_config",
            )
            console.ask.assert_not_awaited()
            orders.lookup.assert_not_called()
            orders.review.assert_not_called()

    async def test_premium_once_needs_explicit_consent_and_approval(self) -> None:
        from deploy.fragment_live import PREMIUM_REVIEW
        from deploy.fragment_live.__main__ import command
        from deploy.fragment_live.runtime import Runtime

        self.assertEqual(command(PREMIUM_REVIEW.split()), PREMIUM_REVIEW)
        for args in (
            [],
            ["review-premium3"],
            [PREMIUM_REVIEW],
            ["review-premium3", "yes"],
            [*PREMIUM_REVIEW.split(), "extra"],
            ["review2", "--consent-toncenter"],
        ):
            self.assertEqual(command(args), "")
        instance = Mock(spec=Runtime)
        instance.intents = Mock(customer_orders=False)
        instance.lock = asyncio.Lock()
        instance.monitor = Mock()
        instance.reviews = AsyncMock()
        for flag in ("", "off", "1", "approved "):
            console = AsyncMock()
            with patch.dict(
                "os.environ", REVIEW_PREMIUM_ONCE=flag, REVIEW_SECOND_ROUND="approved"
            ):
                await Runtime.execute(instance, console, PREMIUM_REVIEW)
            console.send.assert_awaited_once_with(
                "stopped review_config approval_required", "failed"
            )
            instance.reviews.assert_not_awaited()
        with patch.dict("os.environ", REVIEW_PREMIUM_ONCE="approved"):
            console = AsyncMock()
            await Runtime.execute(instance, console, PREMIUM_REVIEW)
            instance.reviews.assert_awaited_once_with(
                console, lookup=False, premium_once=True
            )

    @patch.dict("os.environ", REVIEW_PREMIUM_ONCE="approved")
    async def test_premium_once_uses_saved_account_without_input(self) -> None:
        from app.fragment_review import review_products
        from deploy.fragment_live.runtime import Runtime

        items = review_products("demo_account")
        for source, limit, products, status in (
            ("prompt", "0.1", (items[1],), "blocked"),
            ("history", "", (items[1],), "blocked"),
            ("history", "0.1", items, "blocked"),
            ("history", "0.1", (items[2],), "blocked"),
            ("history", "0.1", (items[1],), "new"),
            ("history", "0.1", (items[1],), "unidentified"),
            ("history", "0.1", (items[1],), "pending"),
        ):
            instance = Mock(spec=Runtime)
            instance.monitor = Mock()
            instance.intents = Mock()
            instance.notices = Mock()
            instance.notices.monitor.return_value = nullcontext()
            price = instance.monitor.session.price = AsyncMock(
                return_value=17_100_000_000
            )
            console = AsyncMock()
            with (
                patch.dict(
                    "os.environ",
                    REVIEW_TARGET_SOURCE=source,
                    REVIEW_FEE_LIMIT_TON=limit,
                ),
                patch("deploy.fragment_live.runtime.Service"),
                patch("deploy.fragment_live.runtime.ReviewOrders") as factory,
            ):
                orders = factory.return_value
                orders.saved_products = AsyncMock(return_value=products)
                orders.lookup = AsyncMock(return_value=status)
                result = Mock(review=None)
                result.summary.return_value = {"status": "reviewed"}
                orders.review = AsyncMock(return_value=result)
                run = Runtime.reviews(
                    instance, console, lookup=False, premium_once=True
                )
                if status == "blocked":
                    with self.assertRaises(Unavailable):
                        await run
                    orders.lookup.assert_not_awaited()
                else:
                    await run
                    self.assertTrue(factory.call_args.kwargs["premium_once"])
                    orders.lookup.assert_awaited_once_with(items[1])
                    self.assertIn("No payment", str(console.mock_calls))
            console.ask.assert_not_awaited()
            self.assertNotIn("demo_account", str(console.mock_calls))
            if status == "new":
                price.assert_awaited_once_with(items[1])
                orders.review.assert_awaited_once()
                call = orders.review.await_args
                self.assertEqual(call.args, (items[1],))
                self.assertEqual(call.kwargs["fee_limit"], 100_000_000)
                self.assertEqual(call.kwargs["total_limit"], 17_200_000_000)
            else:
                price.assert_not_awaited()
                orders.review.assert_not_awaited()

    async def test_round_two_private_review_and_status(self) -> None:
        from deploy.fragment_live.runtime import Runtime

        for lookup in (True, False):
            instance = Mock(spec=Runtime)
            instance.monitor = Mock()
            instance.intents = Mock()
            instance.notices = Mock()
            instance.notices.monitor.return_value = nullcontext()
            session = instance.monitor.session
            session.price = AsyncMock(return_value=1_070_900_000)
            console = AsyncMock()
            console.ask.side_effect = ["demo_account"]
            with (
                patch.dict("os.environ", REVIEW_FEE_LIMIT_TON="0.1"),
                patch("deploy.fragment_live.runtime.Service") as service,
                patch("deploy.fragment_live.runtime.ReviewOrders") as factory,
            ):
                orders = factory.return_value
                orders.lookup = AsyncMock(
                    side_effect=["pending", "unidentified", "new", "new"]
                )
                result = Mock(review=None)
                result.summary.return_value = {"status": "reviewed"}
                orders.review = AsyncMock(return_value=result)
                await Runtime.reviews(
                    instance, console, lookup=lookup, second_round=True
                )
                factory.assert_called_once_with(
                    service.return_value,
                    instance.intents,
                    session.identity,
                    second_round=True,
                    premium_once=False,
                )
            console.ask.assert_awaited_once()
            self.assertIn("username", console.ask.await_args.args[0])
            self.assertIn("Round 2", console.mock_calls[0].args[0])
            self.assertNotIn("demo_account", str(console.mock_calls))
            self.assertEqual("TON Center" in str(console.mock_calls), not lookup)
            self.assertEqual(orders.lookup.await_count, 4)
            self.assertEqual(session.price.await_count, 0 if lookup else 2)
            self.assertEqual(orders.review.await_count, 0 if lookup else 2)
            for call in orders.review.await_args_list:
                self.assertIn(call.args[0].amount, (6, 12))
                self.assertEqual(call.kwargs["fee_limit"], 100_000_000)
                self.assertEqual(call.kwargs["total_limit"], 1_170_900_000)

    @patch.dict("os.environ", REVIEW_FEE_LIMIT_TON="")
    async def test_round_two_requires_automatic_limits(self) -> None:
        from deploy.fragment_live.runtime import Runtime

        instance = Mock(spec=Runtime)
        instance.monitor = Mock()
        instance.intents = Mock()
        console = AsyncMock()
        with (
            patch("deploy.fragment_live.runtime.Service"),
            patch("deploy.fragment_live.runtime.ReviewOrders"),
            self.assertRaises(Unavailable),
        ):
            await Runtime.reviews(instance, console, lookup=False, second_round=True)
        console.ask.assert_not_awaited()
        instance.monitor.session.price.assert_not_called()

    async def test_review_consent_and_username_stay_private(self) -> None:
        from deploy.fragment_live.runtime import _target

        console = AsyncMock()
        console.ask.return_value = ""
        with self.assertRaises(Unavailable):
            await _target(console, lookup=False)
        self.assertIn("TON Center", console.mock_calls[0].args[0])
        console = AsyncMock()
        console.ask.side_effect = ["1234", "@demo_account"]
        self.assertEqual(await _target(console, lookup=True), "demo_account")
        self.assertEqual(console.ask.await_count, 2)
        self.assertNotIn("TON Center", str(console.mock_calls))
        self.assertNotIn("demo_account", str(console.mock_calls))

    async def test_review_invalid_auto_fee_or_overflow_stops_before_request(
        self,
    ) -> None:
        from deploy.fragment_live.runtime import _MAX_NANO, Runtime

        for limit in ("0", "1e-1", "0.1"):
            instance = Mock(spec=Runtime)
            instance.monitor = Mock()
            instance.intents = Mock()
            instance.notices = Mock()
            instance.notices.monitor.return_value = nullcontext()
            instance.monitor.session.price = AsyncMock(return_value=_MAX_NANO)
            console = AsyncMock()
            console.ask.return_value = "demo_account"
            with (
                patch.dict("os.environ", REVIEW_FEE_LIMIT_TON=limit),
                patch("deploy.fragment_live.runtime.Service"),
                patch("deploy.fragment_live.runtime.ReviewOrders") as factory,
                self.assertRaises(Unavailable),
            ):
                orders = factory.return_value
                orders.lookup = AsyncMock(return_value="new")
                orders.review = AsyncMock()
                await Runtime.reviews(instance, console, lookup=False)
            orders.review.assert_not_awaited()
            if limit != "0.1":
                console.ask.assert_not_awaited()
                orders.lookup.assert_not_awaited()

    async def test_console_does_not_forward_private_errors(self) -> None:
        from deploy.fragment_live.runtime import Runtime

        instance = Mock(spec=Runtime)
        for stage, error, code in [
            ("stars_50_review", ReviewError("search", "format"), "search_format"),
            ("wallet_approval", WalletError("account_network"), "account_network"),
            ("telegram_approval", OAuthError("oauth_signature"), "oauth_signature"),
            (
                "fragment_login",
                OAuthError("fragment_login_cookie"),
                "fragment_login_cookie",
            ),
            ("telegram_approval", ValueError("sensitive-test-message"), "unavailable"),
        ]:
            instance.stage = stage
            instance.execute = AsyncMock(side_effect=error)
            reader = AsyncMock()
            reader.readline.return_value = b"login\n"
            writer = Mock(drain=AsyncMock(), wait_closed=AsyncMock())
            await Runtime.handle(instance, reader, writer)
            writer.write.assert_called_once()
            self.assertEqual(
                json.loads(writer.write.call_args.args[0]),
                ["failed", f"stopped {stage} {code}"],
            )


if __name__ == "__main__":
    unittest.main()
