"""Read-only observer of the three authorized, completed Testnet transfers."""

import fcntl
import json
import logging
import os
import re
import sys
from pathlib import Path
from typing import Any

if __package__:
    from . import wallet
else:
    # -I excludes the script directory. The immutable code mount is trusted.
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import wallet


def raw_id(text: str) -> str:
    from ton_core import Address

    address = Address(text)
    wallet.require(
        address.wc == 0
        and address.is_test_only
        and not address.is_bounceable
        and address.to_str(is_bounceable=False, is_test_only=True) == text,
        "invalid_testnet_address",
    )
    return str(address.to_str(is_user_friendly=False))


def safe_comment(body: Any) -> tuple[str, str]:
    # Do not pass arbitrary transaction text to the application or logs.
    if body.refs or len(body.bits) != 36 * 8:
        return "", ""
    raw = body.begin_parse().load_bytes(36)
    if not re.fullmatch(rb"\x00{4}[0-9A-F]{32}", raw):
        return "", ""
    return raw.hex(), raw[4:].decode("ascii")


def incoming(
    api: wallet.Testnet,
    tx: dict[str, Any],
    before: dict[str, Any],
    sender_id: str,
    receiver: str,
    expected: str | None,
) -> dict[str, Any]:
    wallet.validate_tx(tx, before, 0)
    wallet.require(
        (expected is None or wallet.digest(tx["hash"]) == expected)
        and tx["lt"] > before["lt"],
        "unexpected_transaction",
    )
    msg = tx["in_msg"]
    message = wallet.digest(msg["hash"])
    raw = wallet.verify_raw(tx, message, before, external=False)
    info = raw.in_msg.info
    wallet.require(
        raw.in_msg.is_internal
        and not info.bounced
        and not info.value.other.dict
        and (info.src.to_str(is_user_friendly=False) == sender_id)
        == (expected is not None)
        and info.dest.to_str(is_user_friendly=False) == before["address"]
        and info.value.grams == wallet.natural(msg["value"]) > 0
        and (expected is None or info.value.grams == wallet.AMOUNT)
        and msg["msg_type"] == "int_msg"
        and msg["bounced"] is False
        and not msg.get("value_extra")
        and not raw.description.aborted
        and not raw.description.destroyed
        and raw.description.bounce is None
        and raw.description.compute_ph.success,
        "invalid_testnet_transfer",
    )
    body, memo = safe_comment(raw.in_msg.body)
    # Never attribute an unsolicited transfer to a trial invoice. If it
    # even resembles a valid memo, stop for inspection instead of discarding it.
    wallet.require(expected is not None or not memo, "unplanned_invoice_memo")
    delta = wallet.natural(tx["end_balance"]) - before["balance"]
    wallet.require(
        0 < delta <= info.value.grams
        and info.value.grams - delta == raw.total_fees.grams <= wallet.MAX_FEE,
        "receiver_cost_mismatch",
    )
    return {
        "tx": wallet.digest(tx["hash"]),
        "position": raw.lt,
        "previous_tx": before["hash"],
        "previous_position": before["lt"],
        "destination": receiver,
        "body": body,
        "memo": memo,
        "utime": raw.now,
        "nano": info.value.grams,
        "testnet": True,
        "final": True,
        "internal": True,
        "native": True,
        "success": True,
        "bounced": False,
        "message": message,
        "masterchain": wallet.finality(api, tx),
        "block": tx["block"],
        "net_nano": delta,
    }


def replay(folder: Path) -> dict[str, Any]:
    manifest = wallet.read_record(folder / "manifest")
    wallet.require(
        manifest["version"] == wallet.VERSION and manifest["network"] == wallet.NETWORK,
        "wrong_wallet_version",
    )
    pair = manifest["wallets"]
    sender_id = raw_id(pair["sender"])
    receiver_id = raw_id(pair["receiver"])
    initial = wallet.receiver_state(folder, pair["receiver"])
    expected = wallet.read_record(folder / "expected")["transactions"]
    wallet.require(
        sender_id != receiver_id and len(expected) == len(set(expected)) == 3,
        "incomplete_authorized_trial",
    )
    api = wallet.Testnet(folder)
    api.head()
    account = api.account(receiver_id, initial)
    wallet.require(
        account["status"] == "active" and account["seqno"] == 0, "unexpected_receiver"
    )
    # Bound the complete history. Other native receipts must also be proven.
    items = api.request(
        "blockchain/accounts/" + receiver_id + "/transactions?limit=17&sort_order=asc"
    )["transactions"]
    wallet.require(3 <= len(items) <= 16, "unexpected_transfer_count")
    before = {"address": receiver_id, "hash": "0" * 64, "lt": 0, "balance": 0}
    transfers = []
    matched = 0
    seen: set[str] = set()
    for tx in sorted(items, key=lambda row: wallet.natural(row["lt"])):
        digest = wallet.digest(tx["hash"])
        wallet.require(digest not in seen, "duplicate_transaction")
        seen.add(digest)
        authorized = digest in expected
        if authorized:
            wallet.require(digest == expected[matched], "unexpected_trial_order")
            matched += 1
        row = incoming(
            api, tx, before, sender_id, pair["receiver"], digest if authorized else None
        )
        row["trial_slot"] = matched if authorized else 0
        transfers.append(row)
        before.update(hash=row["tx"], lt=row["position"], balance=tx["end_balance"])
    wallet.require(matched == 3, "missing_authorized_transfer")
    wallet.require(
        all(account[key] == before[key] for key in before)
        and account == api.account(receiver_id, initial),
        "account_history_changed",
    )
    return {
        "network": wallet.NETWORK,
        "sender": pair["sender"],
        "receiver": pair["receiver"],
        "sender_id": sender_id,
        "receiver_id": receiver_id,
        "transfers": transfers,
    }


def main() -> int:
    os.umask(0o077)
    os.environ.pop("SSLKEYLOGFILE", None)
    logging.disable(logging.CRITICAL)
    try:
        wallet.require(
            sys.flags.isolated and len(sys.argv) == 2, "isolated_cli_required"
        )
        folder = Path(sys.argv[1])
        wallet.require(
            folder.is_absolute()
            and folder.resolve() == folder
            and not (folder / "key").exists(),
            "observer_mount_required",
        )
        wallet.check_private(folder, directory=True)
        wallet.check_private(folder / "lock")
        with (folder / "lock").open("rb") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            data = replay(folder)
    except wallet.Stop as exc:
        print(json.dumps({"error": str(exc)}))
        return 1
    except Exception:  # noqa: BLE001 - never print opaque remote payloads
        print('{"error":"public_observation_failed"}')
        return 1
    print(json.dumps(data))
    return 0


if __name__ == "__main__":
    sys.exit(main())
