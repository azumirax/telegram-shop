"""Private Linux Testnet trial. No account, RPC target or signing payload from CLI."""

import asyncio
import fcntl
import hashlib
import hmac
import http.client
import json
import logging
import os
import re
import resource
import secrets
import stat
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

NETWORK = -3
WALLET_ID = 0x7FFFFFFD
CODE_HASH = "20834b7b72b112147e1b2fb457b84e74d1a30f04f737d4f62a668e9552d2b72f"
VERSION = "testnet-v5r1-1"
AMOUNT = 100_000_000
MAX_FEE = 10_000_000


class Stop(Exception):
    """Codes are internal constants only. Never print a dependency exception."""


def require(ok: bool, code: str) -> None:
    if not ok:
        raise Stop(code)


def check_private(path: Path, *, directory: bool = False) -> None:
    info = path.lstat()
    require(
        info.st_uid == os.geteuid()
        and stat.S_IMODE(info.st_mode) == (0o700 if directory else 0o600)
        and (
            stat.S_ISDIR(info.st_mode)
            if directory
            else stat.S_ISREG(info.st_mode) and info.st_nlink == 1
        ),
        "private_permissions_required",
    )


def sync_directory(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def create(path: Path, data: bytes) -> None:
    with path.open("xb") as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())
    check_private(path)
    sync_directory(path.parent)


def encode(data: dict[str, Any]) -> bytes:
    return json.dumps(data, sort_keys=True, separators=(",", ":")).encode()


def make_wallet(seed: bytes) -> Any:
    from ton_core import NetworkGlobalID, PrivateKey
    from tonutils.clients import TonapiClient
    from tonutils.contracts.wallet import WalletV5R1

    require(len(seed) == 32, "invalid_seed_length")
    client = TonapiClient(network=NetworkGlobalID.TESTNET, retry_policy=None)
    wallet = WalletV5R1.from_private_key(client, PrivateKey(seed))
    require(
        client.network.value == NETWORK
        and wallet.config.subwallet_id.pack() == WALLET_ID
        and wallet.address.wc == 0
        and wallet.state_init.code.hash.hex() == CODE_HASH,
        "wrong_wallet",
    )
    return wallet


def public_address(wallet: Any) -> str:
    return str(wallet.address.to_str(is_test_only=True, is_bounceable=False))


def init(root: Path) -> dict[str, str]:
    require(root.parent.is_dir() and not root.exists(), "new_directory_required")
    root.mkdir(mode=0o700)
    check_private(root, directory=True)
    sync_directory(root.parent)
    pair = {}
    for role in ("receiver", "sender"):
        folder = root / role
        folder.mkdir(mode=0o700)
        seed = secrets.token_bytes(32)
        wallet = make_wallet(seed)
        pair[role] = public_address(wallet)
        if role == "receiver":
            receiver_init = wallet.state_init.serialize().to_boc()
        create(folder / "key", seed)
        require(
            public_address(make_wallet((folder / "key").read_bytes())) == pair[role],
            "wallet_readback_failed",
        )
    require(pair["sender"] != pair["receiver"], "duplicate_wallet")
    # Only the sender's own secret authenticates the recipient allowlist.
    manifest = encode({"wallets": pair, "version": VERSION, "network": NETWORK})
    sender = root / "sender"
    create(sender / "receiver.boc", receiver_init)
    create(sender / "manifest", manifest)
    create(sender / "manifest.mac", hmac.digest(seed, manifest, hashlib.sha256))
    create(sender / "lock", b"")
    sync_directory(root)
    return pair


def load_sender(folder: Path) -> tuple[Any, str]:
    from ton_core import Address

    for name in ("manifest", "manifest.mac", "key"):
        check_private(folder / name)
    seed = (folder / "key").read_bytes()
    raw = (folder / "manifest").read_bytes()
    require(
        hmac.compare_digest(
            hmac.digest(seed, raw, hashlib.sha256),
            (folder / "manifest.mac").read_bytes(),
        ),
        "manifest_changed",
    )
    manifest = json.loads(raw)
    wallet = make_wallet(seed)
    pair = manifest["wallets"]
    target = Address(pair["receiver"])
    require(
        manifest["network"] == NETWORK
        and manifest["version"] == VERSION
        and target.is_test_only
        and target.wc == 0
        and target.to_str(is_test_only=True, is_bounceable=False) == pair["receiver"]
        and not target.is_bounceable
        and target != wallet.address
        and pair["sender"] == public_address(wallet),
        "invalid_testnet_pair",
    )
    return wallet, str(pair["receiver"])


def shared(folder: Path) -> Path:
    observer = folder / "observer"
    if observer.exists():
        check_private(observer, directory=True)
        return observer
    return folder


def prepare_observer(folder: Path) -> dict[str, Any]:
    # Only after all authorized payments. Move the locked inode along with its
    # cooldown into the observer mount. No signing material enters that mount.
    require(next_slot(folder) == 4, "complete_trial_first")
    if shared(folder) == folder:
        stage = folder / ".observer"
        stage.mkdir(mode=0o700)
        for name in ("manifest", "receiver.boc", "not-before"):
            check_private(folder / name)
            create(stage / name, (folder / name).read_bytes())
        expected = [
            digest(read_record(folder / f"{slot}.done")["receiver_tx"])
            for slot in (1, 2, 3)
        ]
        create(stage / "expected", encode({"transactions": expected}))
        os.rename(folder / "lock", stage / "lock")
        sync_directory(stage)
        os.rename(stage, folder / "observer")
        sync_directory(folder)
    return {"network": NETWORK, "state": "observer_ready"}


def run(command: str, folder: Path) -> dict[str, Any]:
    require(
        folder.is_absolute() and folder.resolve() == folder,
        "absolute_private_path_required",
    )
    if command == "init":
        return init(folder)
    check_private(folder, directory=True)
    path = shared(folder) / "lock"
    check_private(path)
    with path.open("rb") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        wallet, target = load_sender(folder)
        if command == "addresses":
            return {"sender": public_address(wallet), "receiver": target}
        if command == "observer":
            receiver_state(folder, target)
            return prepare_observer(folder)
        return trial(command, folder, wallet, target)


def main() -> int:
    os.umask(0o077)
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    logging.disable(logging.CRITICAL)
    os.environ.pop("SSLKEYLOGFILE", None)
    try:
        require(sys.flags.isolated and len(sys.argv) == 3, "isolated_cli_required")
        result = run(sys.argv[1], Path(sys.argv[2]))
    except Stop as exc:
        print(json.dumps({"error": str(exc)}))
        return 1
    except Exception:  # noqa: BLE001 - dependency errors can contain private payloads
        print('{"error":"private_operation_failed"}')
        return 1
    print(json.dumps(result))
    return 0


class Testnet:
    """No proxy, redirects, transport retries, alternative host or API key."""

    def __init__(self, folder: Path) -> None:
        self.limit = folder / "not-before"

    def reserve(self, delay: float = 4.25) -> None:
        # The observer also mounts this directory. Never truncate a named path
        # controlled by another process, even for a public timestamp.
        with tempfile.NamedTemporaryFile(dir=self.limit.parent, delete=False) as stream:
            stream.write(str(time.time() + delay).encode("ascii"))
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(stream.name, self.limit)
        sync_directory(self.limit.parent)

    def request(
        self,
        path: str,
        boc: str | None = None,
        *,
        drop_reply: bool = False,
        expires: int | None = None,
    ) -> dict[str, Any]:
        if self.limit.exists():
            check_private(self.limit)
            wait = float(self.limit.read_text()) - time.time()
            require(wait < 10, "request_backoff")
            if wait > 0:
                time.sleep(wait)
        self.reserve()
        if expires is not None:
            require(30 <= expires - time.time() <= 90, "expired_before_broadcast")
        conn = http.client.HTTPSConnection("testnet.tonapi.io", timeout=12)
        delay = 4.25
        try:
            conn.request(
                "GET" if boc is None else "POST",
                "/v2/" + path,
                None if boc is None else encode({"boc": boc}),
                {"Content-Type": "application/json", "Cache-Control": "no-cache"},
            )
            response = conn.getresponse()
            if drop_reply:
                # Discard without interpreting even the status. The journal remains pending.
                return {}
            if response.status == 429:
                backoff = response.getheader("Retry-After", "60")
                delay = max(60, int(backoff)) if backoff.isdigit() else 60
            require(response.status == 200, f"testnet_http_{response.status}")
            if path == "blockchain/message":
                return {}
            body = response.read(4_000_001)
            require(len(body) <= 4_000_000, "response_size")
            result = json.loads(body)
            require(isinstance(result, dict), "invalid_response")
            return result
        except (OSError, http.client.HTTPException, ValueError) as exc:
            raise Stop("network_error") from exc
        finally:
            conn.close()
            self.reserve(delay)

    def head(self) -> int:
        block = self.request("blockchain/masterchain-head")
        require(
            block.get("global_id") == NETWORK
            and block.get("workchain_id") == -1
            and -5 <= time.time() - natural(block["gen_utime"]) <= 45,
            "wrong_or_stale_network",
        )
        return natural(block["seqno"])

    def account(self, address: str, initial: Any) -> dict[str, Any]:
        from ton_core import Cell

        try:
            data = self.request("blockchain/accounts/" + address)
        except Stop as exc:
            if str(exc) != "testnet_http_404":
                raise
            # A 404 by itself does not justify a non-bounceable transfer.
            data = self.request("accounts/" + address)
            require(
                data["status"] == "nonexist"
                and natural(data["balance"]) == 0
                and data.get("last_activity", 0) == 0,
                "unknown_account",
            )
            data["last_transaction_lt"] = 0
        status = data["status"]
        require(
            data["address"] == address
            and status in {"nonexist", "uninit", "active"}
            and not data.get("extra_balance"),
            "invalid_account",
        )
        seqno = 0
        if status == "active":
            require(
                Cell.one_from_boc(data["code"]).hash.hex() == CODE_HASH, "invalid_code"
            )
            stored = wallet_data(Cell.one_from_boc(data["data"]))
            require(
                stored.public_key.as_bytes
                == wallet_data(initial.data).public_key.as_bytes,
                "unexpected_public_key",
            )
            seqno = stored.seqno
        lt = natural(data["last_transaction_lt"])
        return {
            "address": address,
            "status": status,
            "seqno": seqno,
            "balance": natural(data["balance"]),
            "lt": lt,
            "hash": digest(data["last_transaction_hash"]) if lt else "0" * 64,
        }


def natural(number: Any) -> int:
    require(type(number) is int and number >= 0, "invalid_nano_or_number")
    return number


def digest(value: str) -> str:
    require(re.fullmatch(r"[a-fA-F0-9]{64}", value) is not None, "invalid_hash")
    return value.lower()


def wallet_data(cell: Any) -> Any:
    from ton_core import NetworkGlobalID, WalletV5Data

    data = WalletV5Data.deserialize(cell.begin_parse(), NetworkGlobalID.TESTNET)
    require(
        data.is_signature_allowed
        and data.extensions is None
        and data.subwallet_id.pack() == WALLET_ID
        and data.serialize().hash == cell.hash,
        "invalid_v5_state",
    )
    return data


def receiver_state(folder: Path, target: str) -> Any:
    from ton_core import Address, Cell, StateInit

    path = folder / "receiver.boc"
    check_private(path)
    initial = StateInit.deserialize(Cell.one_from_boc(path.read_bytes()).begin_parse())
    require(
        initial.serialize().hash == Address(target).hash_part
        and initial.code.hash.hex() == CODE_HASH
        and wallet_data(initial.data).seqno == 0,
        "invalid_receiver_state",
    )
    return initial


def snapshot(api: Testnet, wallet: Any, target: str, initial: Any) -> dict[str, Any]:
    from ton_core import Address

    height = api.head()
    sender = api.account(
        wallet.address.to_str(is_user_friendly=False), wallet.state_init
    )
    receiver = api.account(Address(target).to_str(is_user_friendly=False), initial)
    return {"height": height, "sender": sender, "receiver": receiver}


def read_record(path: Path) -> dict[str, Any]:
    check_private(path)
    return json.loads(path.read_bytes())


def next_slot(folder: Path) -> int:
    for slot in range(4):
        path = folder / f"{slot}.done"
        if not path.exists():
            return slot
        record = read_record(path)
        sent = read_record(folder / f"{slot}.sent")
        require(
            record["slot"] == slot
            and record["state"] == "confirmed"
            and record["external"] == sent["external"],
            "broken_history",
        )
    return 4


def operation(folder: Path, slot: int, *, execute: bool) -> dict[str, Any]:
    path = folder / f"{slot}.plan"
    if not path.exists():
        require(not execute, "preflight_required")
        create(
            path,
            encode(
                {
                    "payment_id": secrets.token_hex(16),
                    "memo": secrets.token_hex(16).upper() if slot == 2 else "",
                }
            ),
        )
    record = read_record(path)
    require(
        set(record) == {"payment_id", "memo"}
        and re.fullmatch("[0-9a-f]{32}", record["payment_id"]) is not None
        and (
            re.fullmatch("[0-9A-F]{32}", record["memo"]) is not None
            if slot == 2
            else record["memo"] == ""
        ),
        "invalid_payment",
    )
    return {
        "version": VERSION,
        "network": NETWORK,
        "slot": slot,
        "amount": AMOUNT if slot else 0,
        **record,
    }


def trial(command: str, folder: Path, wallet: Any, target: str) -> dict[str, Any]:
    api = Testnet(shared(folder))
    initial = receiver_state(folder, target)
    slot = next_slot(folder)
    if command == "status":
        state = snapshot(api, wallet, target, initial)
        state["sender"]["address"] = public_address(wallet)
        state["receiver"]["address"] = target
        return {
            "network": NETWORK,
            "next": slot if slot < 4 else None,
            "pending": (folder / f"{slot}.intent").exists(),
            **state,
        }
    if command == "reconcile":
        if (folder / f"{slot}.sent").exists():
            return reconcile(api, folder, slot, wallet, target, initial)
        require(not (folder / f"{slot}.intent").exists(), "uncertain_intent")
        require(slot > 0, "no_broadcast")
        return read_record(folder / f"{slot - 1}.done")
    require(
        slot < 4 and command in {f"preflight-{slot}", f"send-{slot}"},
        "invalid_or_repeated_operation",
    )
    require(
        not (folder / f"{slot}.intent").exists()
        and not (folder / f"{slot}.sent").exists(),
        "reconcile_only",
    )
    execute = command.startswith("send-")
    plan = operation(folder, slot, execute=execute)
    approved = folder / f"{slot}.ready"
    if execute:
        require(
            approved.exists() and read_record(approved) == plan, "preflight_required"
        )
    result = preflight(api, wallet, target, initial, plan)
    if not execute:
        if not approved.exists():
            create(approved, encode(plan))
        return {**plan, "state": "simulated", "estimated_fee": result["estimated_fee"]}
    return submit(api, folder, wallet, target, initial, result)


async def compose(
    wallet: Any, target: str, initial: Any, record: dict[str, Any], *, sign: bool
) -> Any:
    from ton_core import Address, WalletV5Params
    from tonutils.contracts.wallet import ExternalMessage, TONTransferBuilder

    slot = record["slot"]
    require(
        slot in range(4)
        and record["amount"] == (AMOUNT if slot else 0)
        and record["network"] == NETWORK
        and record["version"] == VERSION,
        "invalid_transfer",
    )
    messages = []
    if slot:
        transfer = TONTransferBuilder(
            destination=Address(target),
            amount=AMOUNT,
            body=record["memo"] or None,
            state_init=initial if slot == 1 else None,
            send_mode=3,
            bounce=slot > 1,
        )
        messages.append(await transfer.build(wallet))
    # Use pure encoders in the pinned SDK. The convenience helper refreshes via
    # a transport outside the trial limiter. Slot 0 also has an explicit expiry.
    params = WalletV5Params(seqno=slot, valid_until=record["expires"])
    if sign:
        payload = await wallet._build_signed_msg_cell(messages, params)
    else:
        unsigned = await wallet._build_msg_cell(messages, params)
        payload = await wallet._build_sign_msg_cell(unsigned, bytes(64))
    return ExternalMessage(
        dest=wallet.address,
        body=payload,
        state_init=None if slot else wallet.state_init,
    )


def validate_tx(tx: dict[str, Any], before: dict[str, Any], outputs: int) -> None:
    require(
        tx["account"]["address"] == before["address"]
        and tx["success"] is True
        and tx["end_status"] == "active"
        and tx["aborted"] is False
        and tx["destroyed"] is False
        and not tx.get("bounce_phase")
        and tx.get("action_phase", {}).get("skipped_actions", 0) == 0
        and len(tx["out_msgs"]) == outputs,
        "transaction_failed_or_unexpected",
    )


def internal(msg: dict[str, Any], record: dict[str, Any]) -> str:
    from ton_core import Cell, TextCommentBody

    require(
        msg["msg_type"] == "int_msg"
        and msg["bounced"] is False
        and msg["bounce"] is (record["slot"] > 1)
        and not msg.get("value_extra")
        and natural(msg["value"]) == AMOUNT
        and msg["source"]["address"] == record["sender"]["address"]
        and msg["destination"]["address"] == record["receiver"]["address"],
        "internal_message_mismatch",
    )
    actual = Cell.one_from_boc(msg["raw_body"]) if msg.get("raw_body") else Cell.empty()
    expected = (
        TextCommentBody(record["memo"]).serialize() if record["memo"] else Cell.empty()
    )
    require(actual.hash == expected.hash, "memo_mismatch")
    return digest(msg["hash"])


def check_transfer(
    record: dict[str, Any], source: dict[str, Any], destination: dict[str, Any] | None
) -> dict[str, Any]:
    sender, receiver = record["sender"], record["receiver"]
    validate_tx(source, sender, int(bool(record["slot"])))
    require(
        source["in_msg"]["msg_type"] == "ext_in_msg"
        and source["in_msg"]["destination"]["address"] == sender["address"],
        "unexpected_external",
    )
    fee = sender["balance"] - natural(source["end_balance"]) - record["amount"]
    require(0 < fee <= MAX_FEE, "sender_fee_outside_limit")
    if not record["slot"]:
        require(destination is None, "unexpected_transfer")
        return {"sender_fee": fee}
    require(destination is not None, "missing_delivery")
    assert destination is not None
    validate_tx(destination, receiver, 0)
    outgoing = internal(source["out_msgs"][0], record)
    require(outgoing == internal(destination["in_msg"], record), "delivery_mismatch")
    received = natural(destination["end_balance"]) - receiver["balance"]
    require(AMOUNT - MAX_FEE <= received <= AMOUNT, "receiver_fee_outside_limit")
    return {
        "sender_fee": fee,
        "internal": outgoing,
        "receiver_net": received,
        "receiver_fee": AMOUNT - received,
    }


def validate_balances(state: dict[str, Any], slot: int) -> None:
    sender, receiver = state["sender"], state["receiver"]
    require(
        sender["status"] == ("uninit" if slot == 0 else "active")
        and sender["lt"] > 0
        and sender["seqno"] == slot,
        "sender_inactive_or_wrong_sequence",
    )
    require(
        sender["balance"] >= AMOUNT * min(3, 4 - slot) + MAX_FEE * (4 - slot),
        "insufficient_free_testnet_funds",
    )
    require(
        receiver["seqno"] == 0
        and (
            (
                slot < 2
                and receiver["status"] in {"nonexist", "uninit"}
                and receiver["balance"] == 0
                and receiver["lt"] == 0
            )
            or (slot >= 2 and receiver["status"] == "active" and receiver["lt"] > 0)
        ),
        "receiver_state_mismatch",
    )


def emitted_hash(cell: Any) -> str:
    # transaction$0111 stores [in_msg, out_msgs] in its first reference.
    messages = cell.refs[0].begin_parse()
    require(messages.load_maybe_ref() is not None, "missing_external_input")
    outgoing = messages.load_dict(15, value_deserializer=lambda entry: entry.load_ref())
    require(outgoing is not None and set(outgoing) == {0}, "unexpected_outgoing_count")
    return str(outgoing[0].hash.hex())


def trace_source(tx: dict[str, Any], children: list[dict[str, Any]]) -> dict[str, Any]:
    if tx["out_msgs"] or not children:
        return tx
    # TonAPI can suppress the source message already consumed in a trace.
    # Reuse the child input only after proving its hash from the original BoC.
    from ton_core import Cell

    incoming = children[0]["transaction"]["in_msg"]
    require(
        emitted_hash(Cell.one_from_boc(tx["raw"])) == digest(incoming["hash"]),
        "missing_emulated_output",
    )
    return {**tx, "out_msgs": [incoming]}


def simulated_tx(tx: dict[str, Any], balance_after_principal: int) -> dict[str, Any]:
    # Testnet emulation returns an artificial zero end_balance. Sender total_fees
    # already includes the action fee. Only the remaining forwarding fee is extra.
    if natural(tx["end_balance"]):
        return tx
    action = tx["action_phase"]
    require(
        action["success"] is True and action["result_code"] == 0,
        "emulation_action_failed",
    )
    forwarding = natural(action["fwd_fees"]) - natural(action["total_fees"])
    message_fees = sum(natural(msg["fwd_fee"]) for msg in tx["out_msgs"])
    require(forwarding >= 0, "invalid_forwarding_fee")
    fee = natural(tx["total_fees"]) + max(forwarding, message_fees)
    require(0 < fee <= MAX_FEE, "simulation_fee_outside_limit")
    return {**tx, "end_balance": balance_after_principal - fee}


def preflight(
    api: Testnet, wallet: Any, target: str, initial: Any, plan: dict[str, Any]
) -> dict[str, Any]:
    before = snapshot(api, wallet, target, initial)
    validate_balances(before, plan["slot"])
    record = {**plan, **before, "expires": int(time.time()) + 90}
    draft = asyncio.run(compose(wallet, target, initial, record, sign=False))
    trace = api.request("traces/emulate?ignore_signature_check=true", draft.as_hex)
    children = trace.get("children", [])
    require(
        len(children) == int(bool(plan["slot"]))
        and all(not child.get("children") for child in children),
        "trace_incomplete",
    )
    transfer = check_transfer(
        record,
        simulated_tx(
            trace_source(trace["transaction"], children),
            record["sender"]["balance"] - record["amount"],
        ),
        simulated_tx(
            children[0]["transaction"], record["receiver"]["balance"] + record["amount"]
        )
        if children
        else None,
    )
    after = snapshot(api, wallet, target, initial)
    require(
        after["height"] >= before["height"]
        and before["sender"] == after["sender"]
        and before["receiver"] == after["receiver"],
        "account_changed",
    )
    require(40 <= record["expires"] - time.time() <= 90, "preflight_too_slow")
    return {**record, "estimated_fee": transfer["sender_fee"]}


def submit(
    api: Testnet,
    folder: Path,
    wallet: Any,
    target: str,
    initial: Any,
    record: dict[str, Any],
) -> dict[str, Any]:
    slot = record["slot"]
    create(folder / f"{slot}.intent", encode(record))
    message = asyncio.run(compose(wallet, target, initial, record, sign=True))
    external = digest(message.normalized_hash)
    create(folder / f"{slot}.sent", encode({**record, "external": external}))
    result = {
        "payment_id": record["payment_id"],
        "slot": slot,
        "external": external,
        "expires": record["expires"],
        "state": "pending",
    }
    try:
        api.request(
            "blockchain/message",
            message.as_hex,
            drop_reply=slot == 3,
            expires=record["expires"],
        )
    except Stop:
        return {**result, "state": "unknown"}
    return {**result, "state": "response_discarded" if slot == 3 else "pending"}


def transaction(
    api: Testnet, expected: str, before: dict[str, Any], *, external: bool
) -> dict[str, Any]:
    tx = api.request(f"blockchain/messages/{digest(expected)}/transaction")
    verify_raw(tx, expected, before, external=external)
    return tx


def verify_raw(
    tx: dict[str, Any], expected: str, before: dict[str, Any], *, external: bool
) -> Any:
    from ton_core import Cell, Transaction, normalize_hash

    cell = Cell.one_from_boc(tx["raw"])
    raw = Transaction.deserialize(cell.begin_parse())
    require(
        cell.hash.hex() == digest(tx["hash"])
        and "0:" + raw.account_addr.hex() == before["address"]
        and raw.lt == natural(tx["lt"])
        and raw.now == natural(tx["utime"])
        and raw.prev_trans_hash.hex() == before["hash"]
        and raw.prev_trans_lt == before["lt"]
        and raw.outmsg_cnt == len(tx["out_msgs"])
        and raw.in_msg is not None
        and raw.in_msg.is_external == external,
        "transaction_history_gap",
    )
    # The payload may have been either inline or referenced. Use the exact
    # incoming cell for internal messages, TEP-467 only for external input.
    incoming = (
        normalize_hash(raw.in_msg) if external else cell.refs[0].refs[0].hash.hex()
    )
    require(incoming == expected, "message_hash_mismatch")
    return raw


def block_id(value: str, chain: int) -> tuple[str, int]:
    match = re.fullmatch(r"\((-?\d+),([0-9a-fA-F]+),([0-9a-fA-F]+)\)", value)
    require(match is not None and int(match[1]) == chain, "invalid_block_reference")
    assert match is not None
    shard, height = match[2], match[3]
    if len(height) == 16:
        shard, height = height, shard
    require(
        len(shard) == 16 and height.isdigit() and 0 < int(height) < 2**32,
        "invalid_block_reference",
    )
    return shard.lower(), int(height)


def finality(api: Testnet, tx: dict[str, Any]) -> int:
    shard, seqno = block_id(tx["block"], 0)
    block = api.request("blockchain/blocks/" + tx["block"])
    require(
        block["global_id"] == NETWORK
        and block["workchain_id"] == 0
        and block["shard"].lower() == shard
        and natural(block["seqno"]) == seqno
        and natural(block["start_lt"]) <= tx["lt"] < natural(block["end_lt"]),
        "block_mismatch",
    )
    _, base = block_id(block["master_ref"], -1)
    # A shard's master_ref is the preceding masterchain block. Look for
    # inclusion by precise shard block hash, not elapsed wall-clock time.
    for height in range(base + 1, base + 5):
        batch = api.request(f"blockchain/masterchain/{height}/blocks")
        if any(
            item["global_id"] == NETWORK
            and item["workchain_id"] == 0
            and item["shard"].lower() == shard
            and item["seqno"] == seqno
            and digest(item["root_hash"]) == digest(block["root_hash"])
            for item in batch["blocks"]
        ):
            return height
    raise Stop("masterchain_inclusion_pending")


def reconcile(
    api: Testnet, folder: Path, slot: int, wallet: Any, target: str, initial: Any
) -> dict[str, Any]:
    record = read_record(folder / f"{slot}.sent")
    require(
        slot in range(4)
        and slot == record["slot"]
        and record
        == {
            **read_record(folder / f"{slot}.intent"),
            "external": digest(record["external"]),
        },
        "inconsistent_journal",
    )
    after = snapshot(api, wallet, target, initial)
    for name in ("sender", "receiver"):
        require(record[name]["address"] == after[name]["address"], "changed_pair")
    require(
        after["sender"]["seqno"] == slot + 1 and after["receiver"]["seqno"] == 0,
        "awaiting_sequence",
    )
    source = transaction(api, record["external"], record["sender"], external=True)
    require(source["utime"] < record["expires"], "expired_execution")
    dest = None
    if slot:
        validate_tx(source, record["sender"], 1)
        outgoing = internal(source["out_msgs"][0], record)
        dest = transaction(api, outgoing, record["receiver"], external=False)
    receipt = check_transfer(record, source, dest)
    for name, tx in (("sender", source), ("receiver", dest)):
        if tx is None:
            continue
        current = after[name]
        require(
            current["status"] == "active"
            and digest(tx["hash"]) == current["hash"]
            and tx["lt"] == current["lt"]
            and tx["end_balance"] == current["balance"],
            "inconsistent_final_state",
        )
        receipt[name + "_tx"] = current["hash"]
        receipt[name + "_lt"] = current["lt"]
        receipt[name + "_utime"] = natural(tx["utime"])
        receipt[name + "_masterchain"] = finality(api, tx)
    receipt.update(
        {
            k: record[k]
            for k in (
                "slot",
                "payment_id",
                "amount",
                "memo",
                "external",
                "estimated_fee",
                "network",
            )
        }
    )
    receipt["state"] = "confirmed"
    create(folder / f"{slot}.done", encode(receipt))
    return receipt


if __name__ == "__main__":
    sys.exit(main())
