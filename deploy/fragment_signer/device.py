"""امضاکننده محدود ۵۰ استارز در خدمت آفلاین. فقط دو لوله خصوصی کارگزار ریشه."""

import base64
import binascii
import json
import os
import re
import resource
import stat
import sys
import time
from hashlib import sha256
from pathlib import Path
from typing import Any
from uuid import UUID

from nacl.signing import SigningKey
from ton_core import (
    CONTRACT_CODES,
    Cell,
    ContractVersion,
    ExternalMessage,
    InternalMessage,
    NetworkGlobalID,
    OpCode,
    OutActionSendMsg,
    PublicKey,
    SignatureDomain,
    StateInit,
    WalletMessage,
    WalletV5Data,
    WalletV5SubwalletID,
    begin_cell,
    to_cell,
)

from . import _CODE, Stop, key_vault, vault_admin

# مقصد عمومی ثابت Fragment در فهرست tonkeeper/ton-assets@8a97801، مستقل از ورودی.
_DESTINATION = "0:852443f8599fe6a5da34fe43049ac4e0beb3071bb2bfb56635ea9421287c283a"
_NETWORK = NetworkGlobalID.MAINNET
_FIELDS = {
    "order_id",
    "payment_id",
    "username",
    "telegram_id",
    "req_id",
    "network",
    "network_source",
    "sender",
    "public_key",
    "destination",
    "payload",
    "amount",
    "fee",
    "fee_cap",
    "cap",
    "balance",
    "seqno",
    "synced",
    "checked",
    "expires",
    "valid_until",
    "body_hash",
    "payment_digest",
    "scope_digest",
}
_LIMIT = 4096


def _require(ok: bool) -> None:
    if not ok:
        raise Stop("device_rejected")


def _number(value: object, minimum: int = 1, maximum: int = 2**63 - 1) -> bool:
    return type(value) is int and minimum <= value <= maximum


def _pairs(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result = dict(pairs)
    _require(len(result) == len(pairs))
    return result


def _read(data: bytes) -> dict[str, object]:
    _require(0 < len(data) <= _LIMIT)
    request = json.loads(data.decode("ascii"), object_pairs_hook=_pairs)
    if not isinstance(request, dict):
        raise Stop("device_rejected")
    return request


def _check_destination(address: str) -> None:
    if re.fullmatch("0:[a-fA-F0-9]{64}", address):
        _require(address.lower() == _DESTINATION)
        return
    _require(bool(re.fullmatch(r"[a-zA-Z0-9_-]{48}|[a-zA-Z0-9+/]{48}", address)))
    binary = base64.b64decode(address, altchars=b"-_", validate=True)
    _require(
        binary[0] in (0x11, 0x51)
        and binary[1] == 0
        and binascii.crc_hqx(binary[:34], 0).to_bytes(2, "big") == binary[34:]
        and "0:" + binary[2:34].hex() == _DESTINATION
    )


def _message(data: dict[str, Any]) -> WalletMessage:
    _check_destination(data["destination"])
    encoded = data["payload"]
    _require(0 < len(encoded) <= 344)
    payload = base64.b64decode(encoded, validate=True)
    _require(
        base64.b64encode(payload).decode("ascii") == encoded and len(payload) <= 256
    )
    body = Cell.one_from_boc(payload)
    _require(
        not body.is_exotic
        and not body.refs
        and not len(body.bits) % 8
        and bool(
            re.fullmatch(
                rb"\x00{4}50 Telegram Stars(?: |\n| \n\n)Ref#[a-zA-Z0-9]{9}",
                body.bits.tobytes(),
            )
        )
        and any(
            payload == body.to_boc(has_idx=index, hash_crc32=crc)
            for index in (False, True)
            for crc in (False, True)
        )
    )
    return WalletMessage(
        3, InternalMessage(dest=data["destination"], value=data["amount"], body=body)
    )


def _build(data: dict[str, Any]) -> Cell:
    action = (
        begin_cell()
        .store_ref(Cell.empty())
        .store_cell(OutActionSendMsg(_message(data)).serialize())
        .end_cell()
    )
    return (
        begin_cell()
        .store_uint(OpCode.AUTH_SIGNED_EXTERNAL, 32)
        .store_uint(WalletV5SubwalletID(network=_NETWORK).pack(), 32)
        .store_uint(data["valid_until"], 32)
        .store_uint(data["seqno"], 32)
        .store_maybe_ref(action)
        .store_bit(0)
        .end_cell()
    )


def _evidence(data: dict[str, Any]) -> str:
    # تطبیق مستقل قرارداد PaymentEvidence. اثر منبع از خرید احراز‌شده کارگزار می‌آید.
    fields = {
        "network": str(int(_NETWORK)),
        "sender": data["sender"],
        "public_key": data["public_key"],
        "code_hash": _CODE,
        "wallet_id": WalletV5SubwalletID(network=_NETWORK).pack(),
        "seqno": data["seqno"],
        "synced": data["synced"],
        "balance": data["balance"],
        "body_hash": data["body_hash"],
    }
    terms = {
        k: data[k]
        for k in (
            "network_source",
            "payment_id",
            "username",
            "telegram_id",
            "req_id",
            "amount",
            "fee_cap",
            "cap",
        )
    }
    encoded = json.dumps(
        [fields, terms, data["fee"], data["checked"], data["expires"]],
        sort_keys=True,
        separators=(",", ":"),
    ).encode()
    return sha256(
        b"fragment:payment-v5r1:v1:" + bytes.fromhex(data["scope_digest"]) + encoded
    ).hexdigest()


def _time(data: dict[str, Any]) -> None:
    now = int(time.time())
    _require(
        max(data["checked"], data["synced"])
        <= now
        < data["expires"]
        <= data["valid_until"]
        and data["expires"] <= min(data["checked"], data["synced"]) + 60
    )


def _validate(data: dict[str, Any]) -> Cell:
    _require(data.get("network") == "-239" == str(int(_NETWORK)))
    if data.get("network_source") == "transaction_mainnet":
        _require(
            data.keys() == _FIELDS | {"transaction_network"}
            and data["transaction_network"] == "-239"
        )
    else:
        _require(
            data.keys() == _FIELDS
            and data["network_source"] == "connected_v5r1_mainnet"
        )
    _require(all(type(v) in (str, int) for v in data.values()))
    for field in ("order_id", "payment_id"):
        key = UUID(data[field])
        _require(key.int != 0 and str(key) == data[field])
    _require(data["order_id"] != data["payment_id"])
    _require(bool(re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,31}", data["username"])))
    _require(bool(re.fullmatch(r"[A-Za-z0-9_:-]{1,256}", data["req_id"])))
    _require(_number(data["telegram_id"], maximum=2**52 - 1))
    _require(
        all(
            re.fullmatch("[0-9a-f]{64}", data[k]) and any(bytes.fromhex(data[k]))
            for k in ("body_hash", "scope_digest", "payment_digest", "public_key")
        )
    )
    _require(
        all(_number(data[k]) for k in ("amount", "fee", "fee_cap", "cap", "balance"))
    )
    _require(
        data["fee"] <= data["fee_cap"]
        and data["amount"] + data["fee_cap"] <= data["cap"]
        and data["amount"] + data["fee_cap"] <= data["balance"]
    )
    _require(_number(data["seqno"], 0, 2**32 - 2))
    _require(
        all(
            _number(data[k], maximum=2**32 - 1)
            for k in ("synced", "checked", "expires", "valid_until")
        )
    )
    _time(data)
    code = to_cell(CONTRACT_CODES[ContractVersion.WalletV5R1])
    public = PublicKey(bytes.fromhex(data["public_key"]))
    initial = WalletV5Data(public, WalletV5SubwalletID(network=_NETWORK)).serialize()
    _require(
        code.hash.hex() == _CODE
        and data["sender"] != _DESTINATION
        and "0:" + StateInit(code=code, data=initial).serialize().hash.hex()
        == data["sender"]
    )
    body = _build(data)
    _require(
        body.hash.hex() == data["body_hash"]
        and _evidence(data) == data["payment_digest"]
    )
    return body


def validate(request: dict[str, object]) -> None:
    """کنترل پیش از نمایش خصوصی خرید. به خزانه دسترسی ندارد."""
    try:
        _validate(request)
    except Exception:  # noqa: BLE001 - خطای مبدل‌ها می‌تواند شامل داده خصوصی باشد
        raise Stop("device_rejected") from None


def _seal(data: dict[str, Any], state: Path, creds: Path) -> bytes:
    return _seal_checked(_validate(data), data, state, creds)


def _seal_checked(body: Cell, data: dict[str, Any], state: Path, creds: Path) -> bytes:
    """مرز داخلی دستگاه پس از ساخت مستقل بدنه در یکی از دو مسیر اعتبارسنجی."""
    with key_vault._open_dir(key_vault._systemd_state(state)) as fd:
        _require(set(os.listdir(fd)) == {key_vault._FILE})
        cipher, aad, address = key_vault._credentials(creds)
        _require("0:" + address.hex() == data["sender"])
        seed = cipher.decrypt(
            key_vault._read(fd, key_vault._FILE, key_vault._LENGTH), aad=aad
        )
        key_vault._match(seed, address)
        key = SigningKey(seed)
        del seed
        _require(bytes(key.verify_key).hex() == data["public_key"])
        message = SignatureDomain(_NETWORK).data_to_sign(body.hash)
        _time(data)
        signature = key.sign(message).signature
        key.verify_key.verify(message, signature)
        signed = begin_cell().store_cell(body).store_bytes(signature).end_cell()
        packet = ExternalMessage(dest=data["sender"], body=signed).serialize().to_boc()
        _time(data)
        return bytes(packet)


def _command(config: Path, state: str) -> list[str]:
    args = vault_admin.command("check", config, state)
    args[args.index("--pty")] = "--pipe"
    _require(args[-2:] == ["deploy.fragment_signer.key_vault", "check"])
    return [*args[:-2], "deploy.fragment_signer.device"]


def command() -> list[str]:
    """فراخوانی تنها از کارگزار مدیریتی با دو لوله ناشناس خصوصی."""
    return _command(vault_admin.CONFIG, vault_admin.STATE)


def _environment() -> tuple[Path, Path]:
    _require(
        sys.platform == "linux"
        and sys.flags.isolated == 1
        and len(sys.argv) == 1
        and os.geteuid() != 0
        and resource.getrlimit(resource.RLIMIT_CORE)[0] == 0
    )
    for fd in (0, 1):
        info = os.fstat(fd)
        _require(
            stat.S_ISFIFO(info.st_mode)
            and info.st_uid == 0
            and not stat.S_IMODE(info.st_mode) & 0o077
            and os.readlink(f"/proc/self/fd/{fd}").startswith("pipe:[")
        )
    state = Path(os.environ["STATE_DIRECTORY"])
    creds = Path(os.environ["CREDENTIALS_DIRECTORY"])
    _require(
        state == key_vault._STATE
        or bool(re.fullmatch(r"/var/lib/starino-rehearsal-[a-f0-9]{12}", str(state)))
    )
    unit = vault_admin.UNIT if state == key_vault._STATE else state.name
    _require(creds == Path("/run/credentials") / (unit + ".service"))
    return state, creds


def main() -> int:
    stage = 10
    try:
        os.umask(0o077)
        state, creds = _environment()
        stage = 11
        request = _read(sys.stdin.buffer.read(_LIMIT + 1))
        stage = 12
        packet = _seal(request, state, creds)
        stage = 13
        result = json.dumps(
            {"packet": base64.b64encode(packet).decode("ascii")}, separators=(",", ":")
        ).encode()
        _time(request)
        _require(os.write(1, result) == len(result))
        return 0
    except (Exception, KeyboardInterrupt):  # noqa: BLE001 - هر خروجی غیر از پاسخ مجاز بسته است
        return stage


if __name__ == "__main__":
    sys.exit(main())
