"""آزمون بدون pytest در محیط مستقل با قفل ابزار Testnet."""

import asyncio
import json
import multiprocessing
import os
import time
import unittest
from dataclasses import replace
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, patch
from uuid import UUID, uuid4

from tonutils.contracts.wallet import WalletV5R1

from . import Checkpoint, Claim, OfflineDevice, Stop, sign_once
from .__main__ import DemoStore, example


def _save_fixture(path: Path, content: bytes) -> None:
    with path.open("xb") as f:
        f.write(content)
        f.flush()
        os.fsync(f.fileno())


def _crash(path: Path, stage: str) -> None:
    """تصویر موقت فقط یک رخداد مصنوعی است. هیچ کلید یا پیامی ذخیره نمی‌شود."""

    class Interrupted(DemoStore):
        async def claim(self, claim: Claim, checked: Checkpoint) -> bool:
            if not await super().claim(claim, checked):
                return False
            fields = [
                claim.payment.hex,
                claim.order.hex,
                claim.reference.hex(),
                claim.wallet.hex(),
                claim.seqno,
                claim.invoice_hash.hex(),
                claim.attempt.hex,
            ]
            _save_fixture(path / "event", json.dumps(fields).encode())
            if stage == "claimed":
                os._exit(71)
            return True

        async def record(self, claim: Claim, digest: bytes) -> None:
            if stage == "signed":
                os._exit(72)
            await super().record(claim, digest)
            _save_fixture(path / "result", digest)
            os._exit(73)

    device = OfflineDevice()
    data = example(device)
    asyncio.run(sign_once(data.order.payment, Interrupted(data), device))


class TestRestart(unittest.TestCase):
    def test_process_exit_around_signature(self) -> None:
        for stage, code in (("claimed", 71), ("signed", 72), ("recorded", 73)):
            with self.subTest(stage=stage), TemporaryDirectory() as directory:
                path = Path(directory)
                process = multiprocessing.get_context("spawn").Process(
                    target=_crash, args=(path, stage)
                )
                process.start()
                process.join(30)
                if process.is_alive():
                    process.terminate()
                    process.join()
                    self.fail("trial timeout")
                self.assertEqual(process.exitcode, code)
                p, o, r, w, n, h, a = json.loads((path / "event").read_bytes())
                result = path / "result"
                self.assertEqual(result.exists(), stage == "recorded")
                claim = Claim(
                    UUID(p),
                    UUID(o),
                    bytes.fromhex(r),
                    bytes.fromhex(w),
                    n,
                    bytes.fromhex(h),
                    UUID(a),
                    result.read_bytes() if result.exists() else None,
                )
                recovered = DemoStore()
                recovered.claims[claim.payment] = claim
                with (
                    patch.object(WalletV5R1, "_build_signed_msg_cell") as signer,
                    patch.object(recovered, "claim") as repeat,
                    self.assertRaisesRegex(Stop, "^reconcile_only$"),
                ):
                    asyncio.run(sign_once(claim.payment, recovered, OfflineDevice()))
                signer.assert_not_called()
                repeat.assert_not_called()
                self.assertEqual(recovered.alerts, ["reconcile_only"])


class TestOffline(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.device = OfflineDevice()
        self.data = example(self.device)
        self.payment = self.data.order.payment

    async def rejected(self, data: Checkpoint, reason: str) -> None:
        store = DemoStore(data)
        with self.assertRaisesRegex(Stop, f"^{reason}$"):
            await sign_once(data.order.payment, store, self.device)
        self.assertEqual(store.alerts, [reason])
        self.assertFalse(store.claims)
        self.assertFalse(any(c.digest for c in store.claims.values()))

    async def test_four_products_signature_verified_no_transport(self) -> None:
        for kind in ("stars", "premium", "giveaway_stars", "giveaway_premium"):
            with self.subTest(kind=kind):
                data = example(self.device, kind)
                store = DemoStore(data)
                payment = data.order.payment
                digest = await sign_once(payment, store, self.device)
                self.assertEqual(len(digest), 32)
                self.assertEqual(store.claims[payment].digest, digest)
                self.assertFalse(store.alerts)
                self.assertFalse(hasattr(self.device._wallet.client, "send_message"))

    async def test_no_approval_or_different_sender(self) -> None:
        data = self.data
        for proof, reason in (
            (replace(data.approval, network=-239), "wallet"),
            (replace(data.approval, network=-3.0), "wallet"),
            (replace(data.approval, sender=OfflineDevice().sender), "wallet"),
            (replace(data.approval, simulation_ok=False), "simulation"),
            (replace(data.approval, invoice_hash=bytes(32)), "simulation"),
            (replace(data.approval, fee_estimate=11), "reserve"),
            (replace(data.approval, reserved=1029), "reserve"),
            (replace(data.approval, amounts=(1000, -1)), "amount"),
            (replace(data.approval, amounts=(1,) * 256), "amount"),
        ):
            await self.rejected(replace(data, approval=proof), reason)

    async def test_order_substitution(self) -> None:
        data = example(self.device, "giveaway_premium")
        order = data.order
        for forged in (
            replace(order, payment=uuid4()),
            replace(order, order=uuid4()),
            replace(order, recipient="demo_other"),
            replace(order, target_id=order.target_id - 1),
            replace(order, units=3),
            replace(order, kind="premium"),
            replace(order, winners=4),
            replace(order, principal=1020),
            replace(order, reference="substituted"),
        ):
            await self.rejected(replace(data, order=forged), "order")
        await self.rejected(
            replace(data, approval=replace(data.approval, channel_admin=False)),
            "simulation",
        )

    async def test_even_approved_invalid_package_is_blocked(self) -> None:
        data = example(self.device, "giveaway_stars")
        order = data.order
        for forged, reason in (
            (replace(order, winners=16), "package"),
            (replace(order, units=15000), "package"),
            (replace(order, kind="giveaway_premium", units=5), "duration"),
            (replace(order, target_id=9), "channel"),
            (replace(order, recipient="demo_user"), "recipient"),
            (replace(order, expires=int(time.time())), "expired"),
        ):
            await self.rejected(
                replace(
                    data, order=forged, approval=replace(data.approval, expected=forged)
                ),
                reason,
            )

    async def test_all_fields_and_all_messages(self) -> None:
        data = self.data

        def sealed(raw: bytes) -> Checkpoint:
            return replace(
                data,
                raw_invoice=raw,
                approval=replace(data.approval, invoice_hash=sha256(raw).digest()),
            )

        for field, value in (
            ("address", "0:" + "ab" * 32),
            ("amount", "21"),
            ("payload", "AA=="),
            ("stateInit", "AA=="),
            ("sendMode", 128),
        ):
            raw = json.loads(data.raw_invoice)
            raw["transaction"]["messages"][1][field] = value
            await self.rejected(sealed(json.dumps(raw).encode()), "messages")
        tx = json.loads(data.raw_invoice)["transaction"]
        messages = tx["messages"]
        for key, tampered in (
            ("network", "-239"),
            ("from", OfflineDevice().sender),
            ("validUntil", data.order.expires + 1),
            ("messages", messages[1:]),
            ("messages", messages[::-1]),
            ("messages", messages + [messages[1]]),
        ):
            raw = json.loads(data.raw_invoice)
            raw["transaction"][key] = tampered
            await self.rejected(sealed(json.dumps(raw).encode()), "messages")
        await self.rejected(sealed(b'{"ok":true,' + data.raw_invoice[1:]), "duplicate")

    async def test_live_financial_controls(self) -> None:
        data = self.data
        limits = data.limits
        for denied, reason in (
            (replace(limits, revision=2), "paused"),
            (replace(limits, paused=True), "paused"),
            (replace(limits, seqno=2), "seqno"),
            (replace(limits, order_cap=1029), "limit"),
            (replace(limits, auto_cap=1029), "limit"),
            (replace(limits, auto_cap=1031), "limit"),
            (replace(limits, max_change_bps=10001), "price"),
            (replace(limits, minute_left=1029), "limit"),
            (replace(limits, hour_left=1029), "limit"),
            (replace(limits, day_left=1029), "limit"),
            (replace(limits, available=1029), "limit"),
            (replace(limits, current_cost=102), "price"),
            (replace(limits, current_cost=98), "price"),
            (
                replace(
                    limits,
                    auto_cap=0,
                    approved_payment=uuid4(),
                    approved_invoice_hash=data.approval.invoice_hash,
                ),
                "limit",
            ),
            (
                replace(
                    limits,
                    auto_cap=0,
                    approved_payment=self.payment,
                    approved_invoice_hash=bytes(32),
                ),
                "limit",
            ),
        ):
            await self.rejected(replace(data, limits=denied), reason)
        allowed = replace(
            limits,
            auto_cap=0,
            approved_payment=self.payment,
            approved_invoice_hash=data.approval.invoice_hash,
            current_cost=101,
        )
        await sign_once(
            self.payment, DemoStore(replace(data, limits=allowed)), self.device
        )

    async def test_concurrent_claim_and_seqno(self) -> None:
        other = example(self.device)
        store = DemoStore(self.data, other)
        results = await asyncio.gather(
            *(
                sign_once(key, store, self.device)
                for key in (self.payment, other.order.payment, self.payment)
            ),
            return_exceptions=True,
        )
        self.assertEqual(sum(isinstance(item, bytes) for item in results), 1)
        self.assertEqual(sum(c.digest is not None for c in store.claims.values()), 1)
        self.assertEqual(store.alerts, ["reconcile_only", "reconcile_only"])

    async def test_stop_or_expiry_after_claim(self) -> None:
        data = self.data
        store = DemoStore(data)
        before = store.claim

        async def stop(claim: Claim, checked: Checkpoint) -> bool:
            claimed = await before(claim, checked)
            payment = claim.payment
            store.data[payment] = replace(
                data, limits=replace(data.limits, paused=True)
            )
            return claimed

        with (
            patch.object(store, "claim", stop),
            patch.object(WalletV5R1, "_build_signed_msg_cell") as signer,
        ):
            with self.assertRaisesRegex(Stop, "changed"):
                await sign_once(self.payment, store, self.device)
            signer.assert_not_called()
        self.assertIn(self.payment, store.claims)
        self.assertFalse(any(c.digest for c in store.claims.values()))
        store = DemoStore(data)
        with (
            patch(
                "deploy.fragment_signer.time.time",
                side_effect=[data.order.expires - 1, data.order.expires],
            ),
            patch.object(WalletV5R1, "_build_signed_msg_cell") as signer,
        ):
            with self.assertRaisesRegex(Stop, "expired"):
                await sign_once(self.payment, store, self.device)
            signer.assert_not_called()
        self.assertIn(self.payment, store.claims)

    async def test_lost_result_surviving_claim_blocks_retry(self) -> None:
        store = DemoStore(self.data)
        with (
            patch.object(
                store, "record", AsyncMock(side_effect=TimeoutError("private"))
            ),
            self.assertRaisesRegex(Stop, "^reconcile_only$"),
        ):
            await sign_once(self.payment, store, self.device)
        self.assertFalse(any(c.digest for c in store.claims.values()))
        self.assertIn(self.payment, store.claims)
        # بازسازی آزمایشی فقط از قصد قبلی، بدون نتیجه امضا
        recovered = DemoStore(self.data)
        recovered.claims = store.claims.copy()
        with patch.object(WalletV5R1, "_build_signed_msg_cell") as signer:
            with self.assertRaisesRegex(Stop, "reconcile_only"):
                await sign_once(self.payment, recovered, self.device)
            signer.assert_not_called()

    async def test_independent_attempt_cannot_reuse_order_or_reference(self) -> None:
        original = self.data
        store = DemoStore(original)
        self.assertTrue(await store.claim(Claim.for_order(original, uuid4()), original))
        for changes in ({"reference": uuid4().hex}, {"order": uuid4()}):
            order = replace(original.order, payment=uuid4(), seqno=2, **changes)
            other = replace(original, order=order)
            store.data[order.payment] = other
            self.assertFalse(await store.claim(Claim.for_order(other, uuid4()), other))

    async def test_commit_timeout_cannot_reenter(self) -> None:
        store = DemoStore(self.data)
        before = store.claim

        async def timeout(claim: Claim, checked: Checkpoint) -> bool:
            await before(claim, checked)
            raise TimeoutError("private")

        with patch.object(WalletV5R1, "_build_signed_msg_cell") as signer:
            with (
                patch.object(store, "claim", timeout),
                self.assertRaisesRegex(Stop, "^reconcile_only$"),
            ):
                await sign_once(self.payment, store, self.device)
            with self.assertRaisesRegex(Stop, "^reconcile_only$"):
                await sign_once(self.payment, store, self.device)
            signer.assert_not_called()

    async def test_claim_must_be_visible_and_match_this_attempt(self) -> None:
        for visible in (None, Claim.for_order(self.data, uuid4())):
            store = DemoStore(self.data)
            with (
                patch.object(store, "event", AsyncMock(side_effect=[None, visible])),
                patch.object(WalletV5R1, "_build_signed_msg_cell") as signer,
                self.assertRaisesRegex(Stop, "^reconcile_only$"),
            ):
                await sign_once(self.payment, store, self.device)
            signer.assert_not_called()
            self.assertIsNone(store.claims[self.payment].digest)

    async def test_missing_result_after_apparent_success(self) -> None:
        store = DemoStore(self.data)
        with (
            patch.object(store, "record", AsyncMock(return_value=None)),
            self.assertRaisesRegex(Stop, "^reconcile_only$"),
        ):
            await sign_once(self.payment, store, self.device)
        self.assertIsNone(store.claims[self.payment].digest)
        with (
            patch.object(store, "load") as loader,
            self.assertRaisesRegex(Stop, "^reconcile_only$"),
        ):
            await sign_once(self.payment, store, OfflineDevice())
        loader.assert_not_called()

    async def test_storage_error_redacted(self) -> None:
        store = DemoStore()
        with (
            patch.object(store, "load", AsyncMock(side_effect=Stop("private"))),
            self.assertRaisesRegex(Stop, "^unavailable$"),
        ):
            await sign_once(self.payment, store, self.device)
        self.assertEqual(store.alerts, ["unavailable"])
        with (
            patch.object(store, "alert", AsyncMock(side_effect=ValueError("private"))),
            self.assertRaisesRegex(Stop, "^alert_unavailable$"),
        ):
            await sign_once(self.payment, store, self.device)
