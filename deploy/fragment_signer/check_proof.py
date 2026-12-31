"""آزمون بدون شبکه و بدون دسترسی به حساب یا کلید بیرونی، فقط روی لینوکس مجزا."""

import base64
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from nacl.signing import SigningKey
from ton_core import Cell, NetworkGlobalID, StateInit, WalletV5Data, WalletV5SubwalletID

from app.fragment_source.client import Payer
from app.fragment_source.connection import Unavailable
from app.fragment_source.ownership import verify_v2

from . import Stop
from .proof import DemoAuthenticator, Proof, accept_demo, public_identity


class ProofTest(unittest.TestCase):
    def setUp(self) -> None:
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.folder = Path(temporary.name)
        self.device = DemoAuthenticator(self.folder)
        self.request = self.device.request

    def sign(self) -> Proof:
        return self.device.prove(
            self.request, approve_login=lambda req: req == self.request
        )

    def test_public_identity_without_signing_a_live_challenge(self) -> None:
        # فقط بازسازی داده عمومی با کلید ساختگی، بدون دسترسی به شبکه یا امضای مالی.
        proof = self.sign()
        init = StateInit.deserialize(Cell.one_from_boc(proof.state_init).begin_parse())
        data = WalletV5Data.deserialize(
            init.data.begin_parse(), NetworkGlobalID.TESTNET
        )
        public_state = StateInit(
            code=init.code,
            data=WalletV5Data(data.public_key, WalletV5SubwalletID()).serialize(),
        ).serialize()
        address = "0:" + public_state.hash.hex()
        payer = Payer(
            address,
            proof.public_key.hex(),
            base64.b64encode(public_state.to_boc()).decode(),
        )
        self.assertEqual(
            public_identity(
                telegram_id=101, approved_address=address, payer=payer
            ).payer,
            payer,
        )
        for changed in (
            replace(payer, public_key="ab" * 32),
            replace(payer, address="0:" + "cd" * 32),
            replace(payer, state_init=base64.b64encode(proof.state_init).decode()),
            replace(payer, state_init="YQ=="),
        ):
            with self.assertRaises(Stop):
                public_identity(
                    telegram_id=101, approved_address=address, payer=changed
                )

    def test_upstream_v2_wire_vector(self) -> None:
        # فیلدهای ثابت مستقل از تابع ساخت پیام، با زمان little-endian و چالش غیرواقعی
        account = bytes(range(32))
        payload = "example-nonce"
        timestamp = 0x65432101
        message = (
            b"ton-proof-item-v2/\x00\x00\x00\x00"
            + account
            + b"\x0c\x00\x00\x00fragment.com\x01\x21\x43\x65\x00\x00\x00\x00"
            + payload.encode()
        )
        key = SigningKey.generate()
        digest = sha256(b"\xff\xffton-connect" + sha256(message).digest()).digest()
        fields = {
            "address": "0:" + account.hex(),
            "domain": "fragment.com",
            "public_key": bytes(key.verify_key),
            "expected_payload": payload,
            "payload": payload,
            "timestamp": timestamp,
            "issued": timestamp - 1,
            "expires": timestamp + 30,
            "now": timestamp + 1,
            "signature": key.sign(digest).signature,
        }
        verify_v2(**fields)
        for change in (
            {"address": "0:" + "aa" * 32},
            {"domain": "fragment.com.example"},
            {"public_key": bytes(32)},
            {"payload": "other"},
            {"expected_payload": "other"},
            {"timestamp": True},
            {"timestamp": timestamp + 1},
            {"issued": timestamp + 1},
            {"now": timestamp + 30},
            {"now": timestamp - 1},
            {"signature": bytes(64)},
        ):
            with self.assertRaisesRegex(Unavailable, "^session$"):
                verify_v2(**(fields | change))

    def test_one_use_even_with_fresh_reader(self) -> None:
        proof = self.sign()
        accept_demo(self.folder, self.request, proof)
        with self.assertRaises(Stop):
            self.sign()
        with self.assertRaises(Stop):
            accept_demo(Path(str(self.folder)), self.request, proof)
        markers = list(self.folder.iterdir())
        self.assertEqual(len(markers), 2)
        for marker in markers:
            self.assertEqual(marker.read_bytes(), b"")
            self.assertNotIn(self.request.payload, marker.name)
        self.assertNotIn(self.request.payload, repr(self.request))
        self.assertNotIn(proof.signature.hex(), repr(proof))

    def test_approval_and_single_domain_only(self) -> None:
        with self.assertRaises(Stop):
            self.device.prove(self.request, approve_login=lambda _: False)
        for altered in (
            replace(self.request, domain="example.com"),
            replace(self.request, payload="signTransaction"),
            replace(self.request, address="0:" + "bb" * 32),
            replace(self.request, network=-239),
            replace(self.request, expires=self.request.expires + 1),
        ):
            with self.assertRaises(Stop):
                self.device.prove(altered, approve_login=lambda _: True)
        self.assertFalse(list(self.folder.iterdir()))

    def test_reject_changed_data_and_demo_challenge_in_server_path(self) -> None:
        proof = self.sign()
        other = DemoAuthenticator(self.folder)
        second = other.prove(other.request, approve_login=lambda _: True)
        for altered in (
            replace(proof, timestamp=proof.timestamp - 1),
            replace(proof, state_init=b"invalid"),
            replace(proof, state_init=second.state_init),
            replace(proof, public_key=second.public_key),
            replace(proof, signature=second.signature),
            second,
        ):
            with self.assertRaisesRegex(Stop, "^proof_rejected$"):
                accept_demo(self.folder, self.request, altered)
        with self.assertRaises(Unavailable):
            verify_v2(
                address=self.request.address,
                public_key=proof.public_key,
                domain=self.request.domain,
                payload=self.request.payload,
                expected_payload=self.request.payload,
                issued=self.request.issued,
                expires=self.request.expires,
                timestamp=proof.timestamp,
                signature=proof.signature,
                now=proof.timestamp,
            )
        accept_demo(self.folder, self.request, proof)

    def test_expiry_before_signing_and_before_acceptance(self) -> None:
        with (
            patch(
                "deploy.fragment_signer.proof.time.time",
                return_value=self.request.expires,
            ),
            self.assertRaises(Stop),
        ):
            self.sign()
        proof = self.sign()
        with (
            patch(
                "deploy.fragment_signer.proof.time.time",
                return_value=self.request.expires,
            ),
            self.assertRaises(Stop),
        ):
            accept_demo(self.folder, self.request, proof)

    def test_private_directory_required(self) -> None:
        self.folder.chmod(0o755)
        with self.assertRaises(Stop):
            self.sign()
        self.assertFalse(list(self.folder.iterdir()))

    def test_only_one_concurrent_attempt(self) -> None:
        def attempt(_: int) -> bool:
            try:
                self.sign()
            except Stop:
                return False
            return True

        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertEqual(sum(pool.map(attempt, range(2))), 1)
