"""پایانه خصوصی سرور. بدون کلید در Docker، بدون فرمان آزاد و بدون ورودی از چت."""

import fcntl
import json
import os
import re
import resource
import select
import stat
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from . import device, vault_admin
from .fee_policy import valid_storage, within_authorization

ROOT = Path("/opt/starino-fragment-vault")
STATE = Path("/var/lib/starino-fragment")
SOCKET = STATE / "session/control.sock"
CREDENTIAL = Path("/etc/credstore.encrypted/starino-owner.bundle")
PENDING = STATE / "awaiting-proof"


def require(ok: bool) -> None:
    if not ok:
        raise PermissionError


def ton(value: int) -> str:
    require(type(value) is int and value >= 0)
    return f"{value // 10**9}.{value % 10**9:09d}".rstrip("0").rstrip(".")


def code(value: str) -> str:
    require(bool(re.fullmatch(r"[a-z0-9_]{1,60}", value)))
    return value


def private_tty() -> bool:
    return (
        all(os.isatty(fd) for fd in (0, 1, 2))
        and len({os.fstat(fd).st_rdev for fd in (0, 1, 2)}) == 1
        and os.tcgetpgrp(0) == os.getpgrp()
    )


def prompt(word: str, until: float) -> bool:
    require(private_tty())
    print(f"Type {word} to confirm or press Enter to cancel > ", end="", flush=True)
    ready = select.select([0], [], [], max(0, until - time.time()))[0]
    if not ready:
        print("Time expired. Nothing authorized.", flush=True)
        return False
    return os.read(0, 128) == (word + "\n").encode() and time.time() < until


def show(request: dict[str, Any], storage: int) -> bool:
    device.validate(request)
    require(type(storage) is int and valid_storage(request["fee"], storage))
    left = int(request["valid_until"] - time.time())
    if left <= 15:
        return False
    print(
        f"""One private purchase | Telegram Stars x 50
Account @{request["username"]} | Order {request["order_id"]}
Mainnet -239 | {request["network_source"]} | V5R1
Verified destination {request["destination"]}
Price {ton(request["amount"])} TON | Library fee 0
Estimated network fee {ton(request["fee"])} TON
Storage included {ton(storage)} TON
Estimated total {ton(request["amount"] + request["fee"])} TON
Maximum network fee {ton(request["fee_cap"])} TON | Maximum total {ton(request["cap"])} TON
Available {ton(request["balance"])} TON
Invoice valid for {left}s. Please decide within {left - 14}s.
BUY allows time-based storage fee changes within these limits.
Any increase in other fees or change to the invoice or wallet stops the purchase.""",
        flush=True,
    )
    return prompt("BUY", request["valid_until"] - 14)


def signing_allowed(
    shown: dict[str, Any], current: dict[str, Any], shown_storage: int, storage: int
) -> None:
    device.validate(current)
    renewable = {"fee", "synced", "checked", "expires", "payment_digest"}
    for k in set(shown) | set(current):
        if k not in renewable:
            require(shown[k] == current[k])
    require(
        type(shown_storage) is int
        and type(storage) is int
        and within_authorization(
            shown["fee"], shown_storage, current["fee"], storage, shown["fee_cap"]
        )
        and current["checked"] >= shown["checked"]
        and current["synced"] >= shown["synced"]
    )


def sign(request: dict[str, Any]) -> dict[str, object]:
    # فقط از طریق لوله خصوصی با خدمت پویا. کلید هرگز در این فرایند نیست.
    result = subprocess.run(
        device.command(),
        input=json.dumps(request, separators=(",", ":")).encode(),
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        timeout=18,
        check=True,
    )
    answer = json.loads(result.stdout)
    require(isinstance(answer, dict) and set(answer) == {"packet"})
    return dict(answer)


def inspect_worker() -> list[str]:
    path = ROOT / "worker.image"
    info = path.lstat()
    require(
        stat.S_ISREG(info.st_mode) and info.st_uid == 0 and not info.st_mode & 0o022
    )
    image = path.read_text().strip()
    require(bool(re.fullmatch("sha256:[0-9a-f]{64}", image)))
    info = SOCKET.lstat()
    require(stat.S_ISSOCK(info.st_mode) and info.st_uid != 0)
    return [
        "/usr/bin/docker",
        "run",
        "--rm",
        "--pull=never",
        "-i",
        "--read-only",
        "--cap-drop",
        "ALL",
        "--security-opt",
        "no-new-privileges",
        "--ulimit",
        "core=0",
        "--pids-limit",
        "40",
        "--cpus",
        "0.70",
        "--memory",
        "288m",
        "--memory-swap",
        "352m",
        "--log-driver",
        "none",
        "--user",
        f"{info.st_uid}:{info.st_uid}",
        "--network",
        "starino-fragment_private",
        "--network",
        "starino-fragment_outbound",
        "--mount",
        f"type=bind,src={SOCKET},dst=/tmp/fragment.sock,readonly",
        image,
        "python",
        "-E",
        "-s",
        "-B",
        "-m",
        "deploy.fragment_signer.owner_worker",
    ]


def run(action: str) -> None:
    if action == "buy":
        require(not PENDING.exists())
        require(
            (Path("/var/lib/private") / vault_admin.STATE / "purchase.v1").is_file()
        )
        require(
            not (Path("/var/lib/private") / vault_admin.STATE / "revoked.v1").exists()
        )
        subprocess.run(
            vault_admin.command("check", vault_admin.CONFIG, vault_admin.STATE),
            check=True,
            timeout=25,
        )
    info = CREDENTIAL.lstat()
    require(
        info.st_uid == 0
        and stat.S_ISREG(info.st_mode)
        and stat.S_IMODE(info.st_mode) == 0o400
    )
    bundle = json.loads(
        subprocess.run(
            [
                "/usr/bin/systemd-creds",
                "decrypt",
                "--name=owner.bundle",
                str(CREDENTIAL),
                "-",
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            check=True,
            timeout=10,
        ).stdout
    )
    require(set(bundle) == {"password", "storage", "actor"})
    approved = None
    with subprocess.Popen(
        inspect_worker(),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    ) as child:
        require(child.stdin is not None and child.stdout is not None)
        assert child.stdin is not None and child.stdout is not None

        def reply(data: dict[str, object]) -> None:
            assert child.stdin is not None
            child.stdin.write(json.dumps(data, separators=(",", ":")).encode() + b"\n")
            child.stdin.flush()

        reply({**bundle, "action": action})
        del bundle
        while raw := child.stdout.readline(32769):
            require(raw.endswith(b"\n") and len(raw) <= 32768)
            message = json.loads(raw)
            event = message["event"]
            if event == "approve":
                require(action == "buy" and approved is None)
                request = message["request"]
                if show(request, message["storage"]):
                    approved = request, message["storage"]
                    reply({"permit": message["decision"]})
                else:
                    reply({"cancel": True})
            elif event == "sign":
                require(action == "buy" and approved is not None)
                assert approved is not None
                signing_allowed(
                    approved[0], message["request"], approved[1], message["storage"]
                )
                approved = None
                print(
                    "Rechecked network fee",
                    ton(message["request"]["fee"]),
                    "TON",
                    flush=True,
                )
                # اگر نشست SSH همین‌جا قطع شود، پایش مجدد فقط وضعیت را می‌خواند.
                PENDING.touch(mode=0o600, exist_ok=False)
                reply(sign(message["request"]))
            elif event == "receipt":
                require(
                    action == "received"
                    and bool(
                        re.fullmatch("[a-zA-Z][a-zA-Z0-9_]{0,31}", message["username"])
                    )
                )
                require(bool(re.fullmatch("[a-f0-9-]{36}", message["order"])))
                print(f"Order {message['order']} | @{message['username']} | 50 Stars")
                print(
                    "Check the credit for this order in Telegram Stars history. Confirm only after receipt."
                )
                reply(
                    {"receipt": message["binding"]}
                    if prompt("RECEIVED", time.time() + 300)
                    else {"cancel": True}
                )
            elif event == "network":
                print(
                    f"TON finalized | Amount {ton(message['amount'])} | Fee {ton(message['fee'])} | Total {ton(message['total'])} TON"
                )
                print(
                    "Fragment",
                    code(message["fragment"]),
                    "report acknowledged",
                    message["reported"] is True,
                )
            elif event in ("end", "notice"):
                result = code(message["code"])
                print(
                    result,
                    code(message["reason"]) if message.get("reason") else "",
                    flush=True,
                )
                if event == "end":
                    if result in ("not_sent", "delivered", "awaiting_receipt"):
                        PENDING.unlink(missing_ok=True)
                    if "amount" in message:
                        print("Total", ton(message["total"]), "TON")
                    status = child.wait(timeout=12)
                    if result == "stopped":
                        raise SystemExit(1)
                    require(status == 0)
                    return
            else:
                raise PermissionError
    raise RuntimeError


def main() -> None:
    require(os.geteuid() == 0 and sys.flags.isolated == 1 and len(sys.argv) == 2)
    action = sys.argv[1]
    require(action in {"check", "buy", "status", "report", "received", "watch"})
    require(action not in {"buy", "received", "report"} or private_tty())
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    os.umask(0o077)
    os.environ.clear()
    os.environ.update(PATH="/usr/bin:/bin", LANG="C.UTF-8", TERM="xterm")
    if action == "watch" and not PENDING.exists():
        return
    with Path("/run/starino-owner.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        run("status" if action == "watch" else action)


if __name__ == "__main__":
    try:
        main()
    except (Exception, KeyboardInterrupt):  # noqa: BLE001 - خطای ابزار خارجی چاپ نمی‌شود
        print("stopped private_terminal check_status", flush=True)
        raise SystemExit(1) from None
