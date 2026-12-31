"""دستگاه مشتری روی سوکت systemd. بدون شبکه، نشست، پایگاه یا دسترسی از ربات."""

import asyncio
import base64
import logging
import os
import resource
import socket
import sys
import time
from hashlib import sha256
from pathlib import Path
from uuid import UUID

from app.fragment_fulfilment import Plan
from app.fragment_source import Product, prepare_transaction, telegram_user_id
from app.fragment_source.inspection import (
    FeeEstimate,
    InvoiceExpectation,
    PaymentEvidence,
)
from deploy.fragment_live.market_rpc import AUTH_UID, DEVICE, reply
from deploy.fragment_review import destinations

from . import device, key_vault
from .customer import _restore
from .purchase import check

_MARKS = Path("/var/lib/starino-customer-issued")
_CREDS = Path("/run/credentials/starino-customer-device.service")


def verify(query: dict[str, object]) -> Plan:
    check(
        query.keys() == {"action", "expected", "plan", "authorize_until"}
        and query["action"] == "sign",
        "scope",
    )
    raw = query["plan"]
    check(raw.keys() == {"invoice", "request", "estimate", "evidence"}, "scope")
    expected = dict(query["expected"])
    expected["payment"] = UUID(expected["payment"])
    expected["product"] = Product(**expected["product"])
    expected["allowed_destinations"] = tuple(expected["allowed_destinations"])
    q = InvoiceExpectation(**expected)
    check(
        q.allowed_destinations == destinations()
        and (
            (q.customer_token is True and q.telegram_id is None)
            or (
                q.customer_token is False
                and type(q.telegram_id) is int
                and telegram_user_id(q.telegram_id) == q.telegram_id
            )
        )
        and q.total_limit_nanoton == q.payment_nanoton + q.fee_limit_nanoton,
        "scope",
    )
    fee = dict(raw["estimate"])
    fee["digest"] = bytes.fromhex(fee["digest"])
    invoice = prepare_transaction(
        raw["invoice"],
        product=q.product,
        req_id=raw["request"],
        sender_address=q.sender_address,
        payment_nanoton=q.payment_nanoton,
        now=int(time.time()),
    )
    plan = Plan(invoice, q, FeeEstimate(**fee), PaymentEvidence(**raw["evidence"]))
    now = time.time()
    plan.check(int(now))
    deadline = query["authorize_until"]
    check(
        type(deadline) is int
        and now < deadline <= min(now + 5, plan.estimate.valid_until),
        "clock",
    )
    return plan


def _consume(path: Path, payment: UUID) -> None:
    with key_vault._open_dir(key_vault._systemd_state(path)) as fd:
        name = sha256(b"starino:customer:consumed:v1:" + payment.bytes).hexdigest()
        marker = os.open(
            name, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o400, dir_fd=fd
        )
        os.close(marker)
        os.fsync(fd)


def execute(query: dict[str, object]) -> dict[str, object]:
    enabled = os.getenv("STARINO_DEVICE_SIGNING") == "on"
    if query in ({"action": "check"}, {"action": "wallet"}):
        key_vault._run("check", key_vault._systemd_state(key_vault._STATE), _CREDS)
        _, _, address = key_vault._credentials(_CREDS)
        if query["action"] == "wallet":
            return {"address": "0:" + address.hex(), "signing": enabled}
        check(enabled, "scope")
        return {"sender": sha256(("0:" + address.hex()).encode()).hexdigest()}
    check(enabled, "scope")
    plan = verify(query)
    proof, fee = plan.evidence, plan.estimate
    payer, body = _restore(plan.invoice, plan.expected, fee, proof)
    check(
        payer.address == proof.sender and payer.public_key == proof.public_key,
        "wallet_changed",
    )
    # عمر شاهد کیف، برآورد شبکه و فاکتور مستقل از زمان تأیید مشتری است.
    check(time.time() < query["authorize_until"], "clock")
    _consume(_MARKS, plan.expected.payment)
    packet = device._seal_checked(
        body,
        {
            "sender": proof.sender,
            "public_key": proof.public_key,
            "checked": fee.checked_at,
            "synced": proof.synced,
            "expires": query["authorize_until"],
            "valid_until": plan.invoice.valid_until,
        },
        key_vault._STATE,
        _CREDS,
    )
    return {"packet": base64.b64encode(packet).decode("ascii")}


def _state_directories(value: str) -> bool:
    # systemd may sort the two paths. Never accept missing or extra roots.
    return value in (f"{key_vault._STATE}:{_MARKS}", f"{_MARKS}:{key_vault._STATE}")


async def _serve(sock: socket.socket) -> None:
    # systemd already called listen as root. A second listen by asyncio would
    # change SO_PEERCRED to the dynamic service UID on Linux.
    check(sock.getsockopt(socket.SOL_SOCKET, socket.SO_ACCEPTCONN) == 1, "scope")
    sock.setblocking(False)
    loop = asyncio.get_running_loop()

    async def handle(message: dict[str, object]) -> dict[str, object]:
        return await asyncio.to_thread(execute, message)

    while True:
        client, _ = await loop.sock_accept(sock)
        try:
            reader, writer = await asyncio.open_unix_connection(
                sock=client, limit=16384
            )
        except ConnectionError:
            client.close()
            continue
        await reply(reader, writer, AUTH_UID, handle)


async def main() -> None:
    logging.disable(logging.CRITICAL)
    os.umask(0o077)
    check(
        sys.platform == "linux"
        and sys.flags.isolated == 1
        and len(sys.argv) == 1
        and os.geteuid() != 0
        and resource.getrlimit(resource.RLIMIT_CORE)[0] == 0
        and _state_directories(os.environ["STATE_DIRECTORY"])
        and Path(os.environ["CREDENTIALS_DIRECTORY"]) == _CREDS
        and os.environ["LISTEN_FDS"] == "1"
        and int(os.environ["LISTEN_PID"]) == os.getpid(),
        "scope",
    )
    with socket.socket(fileno=3) as sock:
        check(sock.family == socket.AF_UNIX and sock.getsockname() == DEVICE, "scope")
        await _serve(sock)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except Exception:  # noqa: BLE001 - جزئیات پاسخ یا نشانی منتشر نمی‌شود.
        raise SystemExit(1) from None
