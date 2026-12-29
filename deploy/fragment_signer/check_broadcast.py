"""قرارداد حمل‌ونقل با پاسخ در حافظه و امضای نامعتبر. بدون دسترسی به شبکه."""

import base64
import json
import time
import unittest
from unittest.mock import patch

import httpx
from ton_core import (
    ExternalMessage,
    NetworkGlobalID,
    OpCode,
    WalletV5SubwalletID,
    begin_cell,
)

from deploy.fragment_review import _CODE

from . import Stop, broadcast, chain
from .check_purchase import _SIGNED, sample, trace


def _fixture(
    *,
    network: NetworkGlobalID = NetworkGlobalID.MAINNET,
    expired: bool = False,
    seqno: int = 37,
) -> tuple[bytes, dict[str, str]]:
    dest = "0:" + "ef" * 32
    body = (
        begin_cell()
        .store_uint(OpCode.AUTH_SIGNED_EXTERNAL, 32)
        .store_uint(WalletV5SubwalletID(network=network).pack(), 32)
        .store_uint(int(time.time()) + (-1 if expired else 45), 32)
        .store_uint(seqno, 32)
        .store_maybe_ref(begin_cell().end_cell())
        .store_bit(0)
        .store_bytes(b"x" * 64)
        .end_cell()
    )
    message = ExternalMessage(dest=dest, body=body)
    root = message.serialize()
    normalized = (
        begin_cell()
        .store_cell(message.info.serialize())
        .store_bit(0)
        .store_bit(1)
        .store_ref(body)
        .end_cell()
    )
    return root.to_boc(), {
        "@type": "raw.extMessageInfo",
        "hash": base64.b64encode(root.hash).decode(),
        "hash_norm": base64.b64encode(normalized.hash).decode(),
    }


class BroadcastTest(unittest.IsolatedAsyncioTestCase):
    async def test_exact_wire_and_both_hashes(self) -> None:
        packet, info = _fixture()
        seen: list[httpx.Request] = []

        def response(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            return httpx.Response(
                200,
                stream=httpx.ByteStream(
                    json.dumps({"ok": True, "result": info}).encode()
                ),
            )

        with patch.object(
            httpx, "AsyncHTTPTransport", return_value=httpx.MockTransport(response)
        ) as backend:
            await broadcast.submit(packet, rpc_timeout=3)
            backend.assert_called_once_with(trust_env=False, retries=0)
        self.assertEqual(len(seen), 1)
        self.assertEqual(
            str(seen[0].url), "https://toncenter.com/api/v2/sendBocReturnHash"
        )
        self.assertEqual(seen[0].method, "POST")
        self.assertTrue(
            json.loads(seen[0].content) == {"boc": base64.b64encode(packet).decode()}
        )

    async def test_packet_preflight_before_transport(self) -> None:
        packet, _ = _fixture()
        zero, expected = _fixture(seqno=0)
        self.assertEqual(
            broadcast._fingerprints(zero)[0], base64.b64decode(expected["hash"])
        )
        with patch.object(httpx, "AsyncHTTPTransport") as backend:
            for bad in (
                packet + b"x",
                packet[:90],
                _fixture(expired=True)[0],
                _fixture(network=NetworkGlobalID.TESTNET)[0],
                _fixture(seqno=2**32 - 1)[0],
            ):
                with self.assertRaises(Stop):
                    await broadcast.submit(bad, rpc_timeout=2)
            with self.assertRaises(Stop):
                await broadcast.submit(packet, rpc_timeout=0)
            backend.assert_not_called()

    async def test_uncertain_reply_never_resubmits_or_leaks(self) -> None:
        packet, info = _fixture()
        count = 0

        def respond(request: httpx.Request) -> httpx.Response:
            nonlocal count
            count += 1
            if reply is None:
                raise httpx.ReadTimeout("private:" + str(request.content))
            if isinstance(reply, int):
                return httpx.Response(
                    reply, headers={"Location": "https://example.org"}
                )
            data = reply if isinstance(reply, bytes) else json.dumps(reply).encode()
            return httpx.Response(200, stream=httpx.ByteStream(data))

        variants: list[object] = [
            None,
            307,
            429,
            500,
            b'{"ok":true,"ok":true}',
            b" " * 17000,
            {"ok": False, "result": info},
            {"ok": True, "error": "private", "result": info},
            *(
                {"ok": True, "result": {**info, **extra}}
                for extra in (
                    {"hash": "00" * 32},
                    {"hash_norm": "01" * 32},
                    {"@type": "other"},
                    {"hash": info["hash_norm"]},
                )
            ),
        ]
        for reply in variants:
            prior = count
            with (
                patch.object(
                    httpx,
                    "AsyncHTTPTransport",
                    return_value=httpx.MockTransport(respond),
                ),
                self.assertRaises(Stop) as failure,
            ):
                await broadcast.submit(packet, rpc_timeout=2)
            self.assertEqual(count, prior + 1)
            self.assertNotIn("private", str(failure.exception))

    async def test_read_both_finalized_transactions_no_broadcast(self) -> None:
        plan, _ = sample()
        source, target = trace(plan)
        source["finality"] = target["finality"] = "finalized"
        for name in ("account_state_before", "account_state_after"):
            chain.obj(source[name]).update(
                account_status="active", code_hash=base64.b64encode(_CODE.hash).decode()
            )
        queries: list[httpx.Request] = []

        def response(request: httpx.Request) -> httpx.Response:
            queries.append(request)
            row = source if len(queries) == 1 else target
            return httpx.Response(
                200,
                stream=httpx.ByteStream(json.dumps({"transactions": [row]}).encode()),
            )

        with patch.object(
            httpx,
            "AsyncHTTPTransport",
            side_effect=lambda **_: httpx.MockTransport(response),
        ):
            result = await chain.observe(plan, _SIGNED, rpc_timeout=2, interval=1)
        self.assertEqual(result.fee, 150)
        self.assertEqual(len(queries), 2)
        for request in queries:
            self.assertTrue(
                request.method == "GET"
                and request.url.host == "toncenter.com"
                and request.url.path == "/api/v3/transactionsByMessage"
            )
            self.assertEqual(request.url.params["direction"], "in")
            self.assertEqual(request.url.params["limit"], "2")
        self.assertEqual(queries[0].url.params["body_hash"], _SIGNED.hex())
        self.assertEqual(
            queries[1].url.params["msg_hash"], chain.obj(target["in_msg"])["hash"]
        )

    def test_incomplete_or_inconsistent_evidence(self) -> None:
        plan, _ = sample()
        source, target = trace(plan)
        wrong: tuple[dict[str, object], ...] = (
            {"total_fees_extra_currencies": {"1": "1"}},
            {
                "account_state_after": {
                    **chain.obj(source["account_state_after"]),
                    "code_hash": "ab" * 32,
                }
            },
            {
                "in_msg": {
                    **chain.obj(source["in_msg"]),
                    "source": plan.expected.sender_address,
                }
            },
            {"orig_status": "frozen"},
        )
        for change in wrong:
            with self.assertRaises(Stop):
                chain.verify(plan, _SIGNED, {**source, **change}, target)
        for finality in ("confirmed", "pending", "2", 2.0, True, None, "finalized "):
            with self.assertRaises(Stop):
                chain.verify(plan, _SIGNED, source, {**target, "finality": finality})
        with self.assertRaises(Stop):
            chain.verify(
                plan,
                _SIGNED,
                source,
                {**target, "in_msg": {**chain.obj(target["in_msg"]), "fwd_fee": "31"}},
            )
