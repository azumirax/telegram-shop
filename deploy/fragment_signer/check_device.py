"""تمرین دستگاه با کلید بی‌ارزش همان اجرا، بدون شبکه، پایگاه یا اعتبارنامه مالک."""

import asyncio
import base64
import io
import json
import re
import subprocess
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from nacl.signing import SigningKey
from ton_core import (
    Address,
    ExternalMessage,
    WalletV5Params,
    begin_cell,
    mnemonic_to_private_key,
)
from tonutils.contracts.wallet import WalletV5R1

from . import Stop, check_key_vault, device


def sample(words: list[str]) -> dict[str, object]:
    wallet = WalletV5R1.from_mnemonic(check_key_vault._PublicNetwork(), words)[0]
    key = SigningKey(mnemonic_to_private_key(words)[1][:32])
    now = int(time.time())
    payload = (
        begin_cell()
        .store_bytes(bytes(4) + b"50 Telegram Stars \n\nRef#sample123")
        .end_cell()
    )
    request: dict[str, object] = {
        "order_id": str(uuid4()),
        "payment_id": str(uuid4()),
        "username": "sample_owner",
        "telegram_id": 123,
        "req_id": "sample-order-id",
        "network": "-239",
        "network_source": "connected_v5r1_mainnet",
        "sender": wallet.address.to_str(is_user_friendly=False),
        "public_key": bytes(key.verify_key).hex(),
        "destination": Address(device._DESTINATION).to_str(
            is_user_friendly=True, is_bounceable=False
        ),
        "payload": base64.b64encode(payload.to_boc()).decode("ascii"),
        "amount": 5100,
        "fee": 153,
        "fee_cap": 300,
        "cap": 5400,
        "balance": 10000,
        "seqno": 37,
        "synced": now,
        "checked": now,
        "expires": now + 55,
        "valid_until": now + 120,
        "scope_digest": "ca" * 32,
    }
    request["body_hash"] = device._build(request).hash.hex()
    request["payment_digest"] = device._evidence(request)
    return request


async def _matches(words: list[str], request: dict[str, object], packet: bytes) -> bool:
    wallet = WalletV5R1.from_mnemonic(check_key_vault._PublicNetwork(), words)[0]
    reference = await wallet._build_signed_msg_cell(
        [device._message(request)],
        WalletV5Params(seqno=request["seqno"], valid_until=request["valid_until"]),
    )
    return bool(
        ExternalMessage(dest=wallet.address, body=reference).serialize().to_boc()
        == packet
    )


class DeviceTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.fixture = check_key_vault.KeyVaultTest()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.request = sample(self.fixture.words)

    async def test_vault_packet_matches_pinned_sdk(self) -> None:
        self.fixture.enroll()
        received = device._seal(self.request, self.fixture.state, self.fixture.creds)
        self.assertTrue(await _matches(self.fixture.words, self.request, received))
        self.fixture.action("revoke")
        with self.assertRaises(Stop):
            device._seal(self.request, self.fixture.state, self.fixture.creds)

    def test_strict_envelope_and_basis(self) -> None:
        device.validate(self.request)
        explicit = self.request | {
            "network_source": "transaction_mainnet",
            "transaction_network": "-239",
        }
        with self.assertRaises(Stop):
            device.validate(explicit)
        explicit["payment_digest"] = device._evidence(explicit)
        device.validate(explicit)
        for key in device._FIELDS:
            with self.assertRaises(Stop):
                device.validate({k: v for k, v in self.request.items() if k != key})
        for key, value in (
            ("network", "-3"),
            ("network_source", "transaction_mainnet"),
            ("transaction_network", "-239"),
            ("payload", "AAAA"),
            ("telegram_id", True),
            ("telegram_id", 124),
            ("username", "other_recipient"),
            ("username", "bad\nname"),
            ("payment_id", self.request["order_id"]),
            ("payment_id", str(uuid4())),
            ("req_id", "not valid"),
            ("req_id", "another-ref"),
            ("extra", 1),
            ("public_key", "ab" * 32),
            ("sender", device._DESTINATION),
            ("destination", self.request["sender"]),
            ("body_hash", "ab" * 32),
            ("payment_digest", "ab" * 32),
            ("scope_digest", "ab" * 32),
            ("amount", "5100"),
            ("amount", 5101),
            ("fee", 154),
            ("fee", True),
            ("fee", 1.3),
            ("cap", 5399),
            ("cap", 5401),
            ("fee_cap", 152),
            ("balance", 5399),
            ("seqno", 38),
            ("valid_until", int(time.time())),
            ("checked", 0),
            ("synced", int(time.time()) - 70),
        ):
            with self.assertRaises(Stop):
                device.validate(self.request | {key: value})
        for value in (None, "", "-3", -239):
            with self.assertRaises(Stop):
                device.validate(explicit | {"transaction_network": value})

    def test_no_arbitrary_message_or_extra_cells(self) -> None:
        for comment in (
            b"49 Telegram Stars Ref#sample123",
            b"50 Telegram Stars Ref#123",
            b"50 Telegram Stars Ref#sample123\n",
            b"50 Telegram Stars Ref#other1234",
        ):
            cell = begin_cell().store_bytes(bytes(4) + comment).end_cell()
            with self.assertRaises(Stop):
                device.validate(
                    self.request
                    | {"payload": base64.b64encode(cell.to_boc()).decode("ascii")}
                )
        with self.assertRaises(Stop):
            device._read(b'{"amount":1,"amount":1}')
        with self.assertRaises(Stop):
            device._read(bytes(device._LIMIT + 1))

    def test_failure_is_silent(self) -> None:
        out, err = io.StringIO(), io.StringIO()
        with (
            patch.object(
                device, "_environment", side_effect=RuntimeError("confidential")
            ),
            redirect_stdout(out),
            redirect_stderr(err),
        ):
            self.assertNotEqual(device.main(), 0)
        self.assertFalse(out.getvalue() or err.getvalue())


def host_exercise(config: Path, state: str, words: list[str]) -> None:
    """در همان تمرین مجاز systemd فقط با حالت موقت. هیچ خروجی فرزند منتشر نمی‌شود."""
    if not re.fullmatch(
        "starino-rehearsal-[a-f0-9]{12}", state
    ) or config.parent.parent != Path("/run"):
        raise PermissionError
    args = device._command(config, state)
    request = sample(words)
    for valid in (True, False):
        body = request if valid else request | {"network": "-3"}
        result = subprocess.run(
            args,
            input=json.dumps(body).encode("ascii"),
            capture_output=True,
            timeout=45,
            check=False,
        )
        if valid:
            if result.returncode or result.stderr:
                print("device_status", result.returncode)
                raise RuntimeError
            response = device._read(result.stdout)
            value = response.get("packet")
            if response.keys() != {"packet"} or not isinstance(value, str):
                raise RuntimeError
            packet = base64.b64decode(value, validate=True)
            if not asyncio.run(_matches(words, request, packet)):
                raise RuntimeError
        elif not result.returncode or result.stdout:
            raise RuntimeError
