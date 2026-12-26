"""Synthetic trials only. No signing keys, provider requests or installed chain SDK required."""

import importlib
import json
import os
import time
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest

trial = importlib.import_module("deploy.testnet.wallet")
EXTERNAL = "a" * 64
INTERNAL = "b" * 64
DEPLOYED = "c" * 64


@pytest.fixture
def private(tmp_path: Path) -> Iterator[Path]:
    old = os.umask(0o077)
    try:
        yield tmp_path
    finally:
        os.umask(old)


def test_private_file_must_be_single_and_exclusive(private: Path) -> None:
    record = private / "file"
    trial.create(record, b"public")
    with pytest.raises(FileExistsError):
        trial.create(record, b"changed")
    assert record.read_bytes() == b"public"
    record.chmod(0o640)
    with pytest.raises(trial.Stop):
        trial.check_private(record)
    record.chmod(0o600)
    link = private / "link"
    link.symlink_to(record)
    with pytest.raises(trial.Stop):
        trial.check_private(link)
    (private / "duplicate").hardlink_to(record)
    with pytest.raises(trial.Stop):
        trial.check_private(record)


def test_secrets_never_in_output(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(
        trial,
        "sys",
        SimpleNamespace(
            flags=SimpleNamespace(isolated=True),
            argv=["wallet.py", "unknown", "/not-a-path"],
        ),
    )
    monkeypatch.setattr(
        trial, "run", Mock(side_effect=ValueError("must never reach log"))
    )
    monkeypatch.setattr(trial, "logging", Mock())
    monkeypatch.setattr(trial, "resource", Mock())
    monkeypatch.setattr(trial, "os", Mock())
    assert trial.main() == 1
    output = capsys.readouterr()
    assert output.err == ""
    assert json.loads(output.out) == {"error": "private_operation_failed"}


@pytest.mark.parametrize("network,age", [(-239, 0), (-3, 50), (-3, -10)])
def test_wrong_or_stale_chain_stops(network: int, age: int, private: Path) -> None:
    api = trial.Testnet(private)
    api.request = Mock(
        return_value={
            "workchain_id": -1,
            "global_id": network,
            "seqno": 33,
            "gen_utime": int(time.time()) - age,
        }
    )
    with pytest.raises(trial.Stop, match="wrong_or_stale"):
        api.head()


def test_throttle_no_redirect_and_no_automatic_retry(
    private: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn = Mock()
    monkeypatch.setattr(trial.http.client, "HTTPSConnection", conn)
    sleep = Mock()
    monkeypatch.setattr(trial.time, "sleep", sleep)
    conn.return_value.getresponse.return_value.status = 307
    for _ in range(2):
        with pytest.raises(trial.Stop, match="testnet_http_307"):
            trial.Testnet(private).request("status")
    assert conn.call_count == 2 and conn.return_value.request.call_count == 2
    assert conn.call_args.args == ("testnet.tonapi.io",)
    sleep.assert_called_once()
    assert 4.0 <= sleep.call_args.args[0] <= 4.25
    conn.return_value.getresponse.return_value.status = 429
    conn.return_value.getresponse.return_value.getheader.return_value = "90"
    with pytest.raises(trial.Stop, match="429"):
        trial.Testnet(private).request("status")
    with pytest.raises(trial.Stop, match="request_backoff"):
        trial.Testnet(private).request("status")
    assert conn.call_count == 3


def test_fee_reserve_and_account_state() -> None:
    sender = {"status": "uninit", "balance": 340_000_000, "seqno": 0, "lt": 1}
    receiver = {"status": "nonexist", "balance": 0, "seqno": 0, "lt": 0}
    state = {"sender": sender, "receiver": receiver}
    trial.validate_balances(state, 0)
    sender["balance"] = 339_999_999
    with pytest.raises(trial.Stop, match="insufficient"):
        trial.validate_balances(state, 0)
    with pytest.raises(trial.Stop, match="wrong_sequence"):
        trial.validate_balances(state, 1)
    sender.update(status="active", seqno=1)
    trial.validate_balances(state, 1)
    sender.update(seqno=2)
    with pytest.raises(trial.Stop, match="receiver_state"):
        trial.validate_balances(state, 2)
    receiver.update(status="active", lt=3, seqno=1)
    with pytest.raises(trial.Stop, match="receiver_state"):
        trial.validate_balances(state, 2)


@pytest.mark.parametrize("slot", range(4))
def test_intent_before_signature_no_retry_on_disconnect(
    slot: int, private: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(trial, "receiver_state", Mock())
    monkeypatch.setattr(trial, "next_slot", Mock(return_value=slot))
    monkeypatch.setattr(
        trial,
        "preflight",
        lambda *args: {
            **args[-1],
            "expires": int(time.time()) + 60,
            "estimated_fee": 9,
        },
    )

    def draft(*args: Any, **kwargs: Any) -> SimpleNamespace:
        assert kwargs["sign"]
        assert (private / f"{slot}.intent").is_file()
        return SimpleNamespace(as_hex="mock-boc", normalized_hash=EXTERNAL)

    compose = AsyncMock(side_effect=draft)
    monkeypatch.setattr(trial, "compose", compose)

    def post(*args: Any, **kwargs: Any) -> None:
        journal = (private / f"{slot}.sent").read_text()
        assert "mock-boc" not in journal
        assert json.loads(journal)["external"] == EXTERNAL
        assert kwargs["drop_reply"] == (slot == 3)
        raise trial.Stop("network_error")

    broadcast = Mock(side_effect=post)
    monkeypatch.setattr(trial.Testnet, "request", broadcast)

    def invoke(command: str) -> Any:
        return trial.trial(command, private, None, "")

    with pytest.raises(trial.Stop, match="preflight_required"):
        invoke(f"send-{slot}")
    plan = invoke(f"preflight-{slot}")
    assert plan == invoke(f"preflight-{slot}")
    assert plan["amount"] == (100_000_000 if slot else 0)
    assert len(plan["memo"]) == (32 if slot == 2 else 0)
    assert invoke(f"send-{slot}")["state"] == "unknown"
    for command in (
        f"send-{slot}",
        f"preflight-{slot}",
        f"send-{slot + 1}",
        "send-4",
        "sign",
    ):
        with pytest.raises(trial.Stop):
            invoke(command)
    broadcast.assert_called_once()
    compose.assert_awaited_once()


def test_three_and_done_no_new_slot(
    private: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(trial, "receiver_state", Mock())
    for slot in range(4):
        assert trial.next_slot(private) == slot
        trial.create(private / f"{slot}.sent", trial.encode({"external": EXTERNAL}))
        trial.create(
            private / f"{slot}.done",
            trial.encode({"slot": slot, "state": "confirmed", "external": EXTERNAL}),
        )
    assert trial.trial("reconcile", private, None, "")["slot"] == 3
    for command in ("preflight-4", "send-4", "send-1"):
        with pytest.raises(trial.Stop):
            trial.trial(command, private, None, "")


def successful(address: str) -> dict[str, Any]:
    return {
        "account": {"address": address},
        "success": True,
        "aborted": False,
        "destroyed": False,
        "end_status": "active",
        "out_msgs": [],
    }


def test_delivery_validation_and_actual_cost(monkeypatch: pytest.MonkeyPatch) -> None:
    record = {
        "slot": 1,
        "amount": 100_000_000,
        "sender": {"address": "origin", "balance": 400_000_000},
        "receiver": {"address": "destination", "balance": 1000},
    }
    source = successful("origin")
    source.update(
        in_msg={"msg_type": "ext_in_msg", "destination": {"address": "origin"}},
        out_msgs=[INTERNAL],
        end_balance=299_000_000,
    )
    dest = successful("destination")
    dest.update(in_msg=INTERNAL, end_balance=99_001_000)
    monkeypatch.setattr(trial, "internal", lambda msg, _: msg)
    assert trial.check_transfer(record, source, dest) == {
        "internal": INTERNAL,
        "sender_fee": 1_000_000,
        "receiver_fee": 1_000_000,
        "receiver_net": 99_000_000,
    }
    for change in (
        {"in_msg": EXTERNAL},
        {"end_balance": 1},
        {"destroyed": True},
        {"aborted": True},
        {"out_msgs": [EXTERNAL]},
        {"bounce_phase": "ok"},
    ):
        with pytest.raises(trial.Stop):
            trial.check_transfer(record, source, {**dest, **change})
    failed_source: dict[str, Any]
    for failed_source in (
        {"out_msgs": []},
        {"end_balance": 289_999_999},
        {"action_phase": {"skipped_actions": 1}},
    ):
        with pytest.raises(trial.Stop):
            trial.check_transfer(record, {**source, **failed_source}, dest)
    with pytest.raises(trial.Stop, match="missing_delivery"):
        trial.check_transfer(record, source, None)


def test_block_inclusion_requires_exact_network_and_root() -> None:
    tx = {"lt": 6, "block": "(0,8000000000000000,22)"}
    block = {
        "start_lt": 5,
        "end_lt": 8,
        "global_id": -3,
        "workchain_id": 0,
        "root_hash": DEPLOYED,
        "shard": "8000000000000000",
        "seqno": 22,
        "master_ref": "(-1,8000000000000000,32)",
    }
    api = Mock()
    api.request.side_effect = [
        block,
        {"blocks": [{**block, "global_id": -239}]},
        {"blocks": [block]},
    ]
    assert trial.finality(api, tx) == 34
    api.request.side_effect = [block] + [
        {"blocks": [{**block, "root_hash": EXTERNAL}]}
    ] * 4
    with pytest.raises(trial.Stop, match="pending"):
        trial.finality(api, tx)


def test_simulator_zero_balance_is_exclusive_to_estimation() -> None:
    activation = successful("origin")
    activation.update(
        in_msg={"msg_type": "ext_in_msg", "destination": {"address": "origin"}},
        total_fees=821_803,
        end_balance=0,
        action_phase={
            "success": True,
            "result_code": 0,
            "fwd_fees": 0,
            "total_fees": 0,
        },
    )
    record = {
        "slot": 0,
        "amount": 0,
        "sender": {"address": "origin", "balance": 2_000_000_000},
        "receiver": {},
    }
    simulated = trial.simulated_tx(activation, 2_000_000_000)
    assert trial.check_transfer(record, simulated, None) == {"sender_fee": 821_803}
    with pytest.raises(trial.Stop, match="sender_fee"):
        trial.check_transfer(record, activation, None)
    activation["action_phase"].update(fwd_fees=100_000, total_fees=25_000)
    activation["out_msgs"] = [{"fwd_fee": 75_000}]
    assert (
        trial.simulated_tx(activation, 1_000_000)["end_balance"]
        == 1_000_000 - 821_803 - 75_000
    )
    activation["total_fees"] = 10_000_000
    with pytest.raises(trial.Stop, match="simulation_fee"):
        trial.simulated_tx(activation, 2_000_000_000)


def test_observer_mount_only_receives_public_data_and_shared_cooldown(
    private: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with pytest.raises(trial.Stop, match="complete_trial_first"):
        trial.prepare_observer(private)
    for name in ("manifest", "receiver.boc", "lock", "not-before"):
        trial.create(private / name, b"fixture")
    inode = (private / "lock").stat().st_ino
    monkeypatch.setattr(trial, "next_slot", Mock(return_value=4))
    for slot in range(1, 4):
        trial.create(
            private / f"{slot}.done", trial.encode({"receiver_tx": str(slot) * 64})
        )
    result = trial.prepare_observer(private)
    assert trial.prepare_observer(private) == result
    observer = trial.shared(private)
    assert observer == private / "observer"
    assert {p.name for p in observer.iterdir()} == {
        "lock",
        "not-before",
        "manifest",
        "receiver.boc",
        "expected",
    }
    assert (observer / "lock").stat().st_ino == inode and not (
        private / "lock"
    ).exists()
    assert trial.Testnet(observer).limit.read_bytes() == b"fixture"


@pytest.mark.parametrize(
    "payload",
    [b"", b"\x01\x00\x00\x00" + b"B" * 32, bytes(4) + b"a" * 32, bytes(4) + b"1" * 32],
)
def test_observer_decodes_only_exact_plaintext_comments(payload: bytes) -> None:
    reader = importlib.import_module("deploy.testnet.reader")
    body = SimpleNamespace(
        bits=[0] * (len(payload) * 8),
        refs=[],
        begin_parse=lambda: SimpleNamespace(load_bytes=lambda n: payload[:n]),
    )
    expected = (payload.hex(), "1" * 32) if payload.endswith(b"1" * 32) else ("", "")
    assert reader.safe_comment(body) == expected
    body.refs = [object()]
    assert reader.safe_comment(body) == ("", "")


def test_observer_complete_order_and_tip_or_nothing(
    private: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    reader = importlib.import_module("deploy.testnet.reader")
    pair = {"sender": "sender", "receiver": "receiver"}
    trial.create(
        private / "manifest",
        trial.encode({"wallets": pair, "version": trial.VERSION, "network": -3}),
    )
    hashes = [str(i) * 64 for i in range(1, 4)]
    trial.create(private / "expected", trial.encode({"transactions": hashes}))
    api = Mock()
    monkeypatch.setattr(trial, "Testnet", Mock(return_value=api))
    monkeypatch.setattr(reader, "raw_id", lambda address: address)
    monkeypatch.setattr(trial, "receiver_state", Mock())
    tip = {
        "address": "receiver",
        "hash": hashes[-1],
        "lt": 3,
        "balance": 3,
        "seqno": 0,
        "status": "active",
    }
    api.account.return_value = tip
    rows = [{"lt": n, "end_balance": n, "hash": hashes[n - 1]} for n in (3, 2, 1)]
    api.request.return_value = {"transactions": rows}

    def event(
        _api: Any,
        tx: dict[str, Any],
        before: dict[str, Any],
        _sender: str,
        _receiver: str,
        expected: str | None,
    ) -> dict[str, Any]:
        assert before["lt"] == tx["lt"] - 1
        assert expected == (tx["hash"] if tx["hash"] in hashes else None)
        return {"position": tx["lt"], "tx": tx["hash"]}

    monkeypatch.setattr(reader, "incoming", event)
    assert [row["tx"] for row in reader.replay(private)["transfers"]] == hashes
    api.account.side_effect = [tip, {**tip, "lt": 4}]
    with pytest.raises(trial.Stop, match="account_history_changed"):
        reader.replay(private)
    api.account.side_effect = None
    tip.update(lt=4, balance=4)
    rows[0].update(lt=4, end_balance=4)
    rows.append({"lt": 3, "end_balance": 3, "hash": "f" * 64})
    assert [row["trial_slot"] for row in reader.replay(private)["transfers"]] == [
        1,
        2,
        0,
        3,
    ]
    rows[0]["hash"] = "a" * 64
    with pytest.raises(trial.Stop, match="missing_authorized_transfer"):
        reader.replay(private)
    rows[0]["hash"] = hashes[1]
    with pytest.raises(trial.Stop, match="duplicate_transaction"):
        reader.replay(private)
    rows.pop()
    rows.pop()
    with pytest.raises(trial.Stop, match="unexpected_transfer_count"):
        reader.replay(private)


def test_omitted_simulated_output_requires_matching_raw_hash(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    messages = Mock()
    messages.load_dict.return_value = {0: SimpleNamespace(hash=bytes.fromhex(INTERNAL))}
    cell = SimpleNamespace(refs=[SimpleNamespace(begin_parse=lambda: messages)])
    monkeypatch.setitem(
        trial.sys.modules,
        "ton_core",
        SimpleNamespace(Cell=SimpleNamespace(one_from_boc=lambda _raw: cell)),
    )
    source = {"out_msgs": [], "raw": "public-fixture"}
    message = {"hash": INTERNAL}
    trace = [{"transaction": {"in_msg": message}}]
    assert trial.trace_source(source, trace)["out_msgs"] == [message]
    assert not source["out_msgs"]
    message.update(hash=EXTERNAL)
    with pytest.raises(trial.Stop, match="missing_emulated_output"):
        trial.trace_source(source, trace)
    messages.load_dict.return_value = {0: None, 1: None}
    with pytest.raises(trial.Stop, match="unexpected_outgoing_count"):
        trial.trace_source(source, trace)


def test_only_the_three_authorized_receipts_can_include_the_invoice() -> None:
    import base64
    import binascii

    from app.ton_trial import parse_events

    def pair(n: int) -> tuple[str, str]:
        raw = bytes([n]) * 32
        tagged = bytes([0xD1, 0]) + raw
        return base64.urlsafe_b64encode(
            tagged + binascii.crc_hqx(tagged, 0).to_bytes(2, "big")
        ).decode(), "0:" + raw.hex()

    sender, sender_id = pair(1)
    receiver, receiver_id = pair(2)
    rows: list[dict[str, Any]] = []
    for i, slot in enumerate((1, 2, 0, 3), 1):
        value = 100_000_000 if slot else 10_000_000
        memo = "A" * 32 if slot == 2 else ""
        rows.append(
            {
                "trial_slot": slot,
                "tx": f"{i:064x}",
                "position": i,
                "previous_position": i - 1,
                "previous_tx": f"{i - 1:064x}",
                "destination": receiver,
                "body": (bytes(4) + memo.encode()).hex() if memo else "",
                "memo": memo,
                "utime": 1700000000 + i,
                "nano": value,
                "net_nano": value - 50000,
                "masterchain": i,
                "testnet": True,
                "final": True,
                "native": True,
                "internal": True,
                "success": True,
                "bounced": False,
            }
        )
    data = {
        "sender": sender,
        "sender_id": sender_id,
        "receiver": receiver,
        "receiver_id": receiver_id,
        "network": -3,
        "transfers": rows,
    }
    events = parse_events(data, receiver)
    assert [e.memo for e in events] == [None, "A" * 32, None, None]
    for patch in [
        {"trial_slot": 3},
        {"previous_position": 1},
        {"tx": rows[0]["tx"]},
        {"body": rows[1]["body"], "memo": rows[1]["memo"]},
        {"final": False},
    ]:
        with pytest.raises(ValueError):
            parse_events(
                {**data, "transfers": [*rows[:2], {**rows[2], **patch}, rows[-1]]},
                receiver,
            )
    with pytest.raises(ValueError, match="Missing"):
        parse_events({**data, "transfers": rows[:3]}, receiver)
