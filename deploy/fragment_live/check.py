"""آزمون لینوکس در شبکه بسته. حساب، دستگاه، پل و پاسخ‌دهندگان ساختگی‌اند."""

import base64
import json
import secrets
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, Mock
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

from app.fragment_source.client import Payer
from app.fragment_source.connection import Connection, Unavailable
from app.fragment_source.ownership import proof_digest
from app.fragment_source.session import Challenge, Identity, _wallet_proof
from app.fragment_source.transport import Wire
from app.fragment_source.vault import VaultError
from deploy.fragment_live.bridge import connect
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
            "platform": "test",
            "appName": "demo",
            "appVersion": "1",
            "maxProtocolVersion": 2,
            "features": [],
        }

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

    async def test_bridge_to_proof(self) -> None:
        now = int(time.time())
        challenge = Challenge("local-only", now, now + 90, self.payer.address)
        display = AsyncMock()
        wire = Mock(spec=Wire)
        wire.connection = Connection(
            timeout=5, spacing=1, rate_floor=10, on_stop=lambda _: None
        )
        signature = self.key.sign(
            proof_digest(self.payer.address, challenge.payload, now)
        ).signature
        items = [
            dict(name="ton_addr", **json.loads(self.payer.account())),
            {
                "name": "ton_proof",
                "proof": {
                    "timestamp": now,
                    "payload": challenge.payload,
                    "domain": {"value": "fragment.com", "lengthBytes": 12},
                    "signature": base64.b64encode(signature).decode(),
                },
            },
        ]

        def handle(req: httpx.Request) -> httpx.Response:
            self.assertEqual(req.method, "GET")
            self.assertEqual(req.url.host, "bridge.tonapi.io")
            peer = PrivateKey.generate()
            session = PublicKey(bytes.fromhex(req.url.params["client_id"]))
            message = json.dumps(
                {"event": "connect", "payload": {"items": items, "device": self.device}}
            ).encode()
            enc = Box(peer, session).encrypt(message)
            data = json.dumps(
                {
                    "from": bytes(peer.public_key).hex(),
                    "message": base64.b64encode(enc).decode(),
                }
            )
            return httpx.Response(
                200,
                headers={"Content-Type": "text/event-stream"},
                stream=httpx.ByteStream(
                    b": ping\n\ndata: " + data.encode() + b"\r\n\r\n"
                ),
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


if __name__ == "__main__":
    unittest.main()
