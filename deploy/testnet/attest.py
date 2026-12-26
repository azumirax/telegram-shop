"""Offline challenge signing and separate public observation. Never creates a TON message."""

import fcntl
import json
import logging
import os
import re
import resource
import sys
import time
from pathlib import Path
from typing import Any

if __package__:
    from . import reader, wallet
else:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import reader
    import wallet


def challenge(raw: str, origin: str, role: str) -> dict[str, Any]:
    data = json.loads(raw)
    wallet.require(
        raw == wallet.encode(data).decode("ascii")
        and set(data)
        == {
            "purpose",
            "origin",
            "version",
            "role",
            "network",
            "id",
            "revision",
            "expires",
            "address",
        }
        and data["origin"] == origin
        and data["network"] == wallet.NETWORK
        and data["role"] == role
        and data["purpose"] == "starino-wallet-control/v1"
        and data["version"] == "V5R1"
        and type(data["expires"]) is int
        and time.time() < data["expires"] <= time.time() + 605
        and bool(re.fullmatch("[a-f0-9]{32}", data["id"]))
        and bool(re.fullmatch(r"0|[1-9][0-9]{0,17}", data["revision"])),
        "invalid_challenge",
    )
    reader.raw_id(data["address"])
    return data


def prove(folder: Path, raw: str, origin: str, role: str) -> dict[str, str]:
    """One local invocation. Folder and origin come from the operator, never the panel."""
    from nacl.signing import SigningKey

    request = challenge(raw, origin, role)
    wallet.require(
        folder.name == {"sale": "sender", "receive": "receiver"}[role], "role_mismatch"
    )
    wallet.check_private(folder / "key")
    seed = (folder / "key").read_bytes()
    instance = wallet.make_wallet(seed)
    wallet.require(
        wallet.public_address(instance) == request["address"], "address_mismatch"
    )
    proof = SigningKey(seed).sign(raw.encode("ascii"))
    return {"challenge": raw, "signature": proof.signature.hex()}


def observe(
    folder: Path, origin: str, role: str, data: dict[str, str]
) -> dict[str, Any]:
    from nacl.signing import VerifyKey
    from ton_core import Cell, StateInit, WalletV5Data

    request = challenge(data["challenge"], origin, role)
    address = reader.raw_id(request["address"])
    manifest = wallet.read_record(folder / "manifest")
    sender = manifest["wallets"]["sender"]
    wallet.require(
        manifest["network"] == wallet.NETWORK
        and manifest["version"] == wallet.VERSION
        and (address != reader.raw_id(sender) or role == "sale"),
        "role_collision",
    )
    api = wallet.Testnet(folder)
    block = api.head()
    result = api.request("blockchain/accounts/" + address)
    wallet.require(
        result["address"] == address and result["status"] == "active", "inactive"
    )
    code = Cell.one_from_boc(result["code"])
    state = wallet.wallet_data(Cell.one_from_boc(result["data"]))
    wallet.require(
        code.hash.hex() == wallet.CODE_HASH and (role == "sale" or state.seqno == 0),
        "wrong_contract",
    )
    initial = StateInit(
        code=code, data=WalletV5Data(state.public_key, state.subwallet_id).serialize()
    )
    wallet.require(address == "0:" + initial.serialize().hash.hex(), "wrong_public_key")
    VerifyKey(state.public_key.as_bytes).verify(
        data["challenge"].encode("ascii"), bytes.fromhex(data["signature"])
    )
    account = api.account(address, initial)
    wallet.require(
        account["status"] == "active" and account["seqno"] == state.seqno,
        "account_changed",
    )
    return {
        "network": wallet.NETWORK,
        "code": wallet.CODE_HASH,
        "id": request["id"],
        "public_key": state.public_key.as_bytes.hex(),
        "signature": data["signature"],
        "source": "signer" if role == "sale" else "offline",
        "block": block,
        "observed": int(time.time()),
        "legacy_sender": sender,
        "balance": account["balance"],
        "position": account["lt"],
        "tx": account["hash"],
    }


def main() -> int:
    os.umask(0o077)
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    logging.disable(logging.CRITICAL)
    os.environ.pop("SSLKEYLOGFILE", None)
    try:
        wallet.require(
            sys.flags.isolated and len(sys.argv) == 5, "isolated_cli_required"
        )
        command, role, path, origin = sys.argv[1:]
        folder = Path(path)
        wallet.require(
            folder.is_absolute()
            and folder.resolve() == folder
            and role in {"receive", "sale"},
            "invalid_invocation",
        )
        wallet.check_private(folder, directory=True)
        raw = sys.stdin.buffer.read(4096).decode("ascii").removesuffix("\n")
        if command == "prove":
            result = prove(folder, raw, origin, role)
        else:
            wallet.require(
                command == "observe" and not (folder / "key").exists(), "observer_only"
            )
            wallet.check_private(folder / "lock")
            with (folder / "lock").open("rb") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                result = observe(folder, origin, role, json.loads(raw))
    except Exception:  # noqa: BLE001 - no external payloads in logs
        print('{"error":"ownership_check_failed"}')
        return 1
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    sys.exit(main())
