"""بخش پشتیبان منوی سرور. زمان‌بند از قفل مشترک و همین مسیر اجرایی استفاده می‌کند."""

import os
import re
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from pydantic import BaseModel, ConfigDict, Field

from deploy.operations.backup_archive import command, create, recover, verify
from deploy.operations.backup_delivery import Destination, deliver
from deploy.operations.display import choose, say
from deploy.operations.host import Host, verify_project
from deploy.operations.secure import atomic, audit, change, hidden, locked

_FILE = "schedule.json"
LABELS = {
    "recipient": "Set backup key",
    "create": "Save local backup",
    "schedule": "Set schedule",
    "cancel": "Cancel schedule",
    "retention": "Set number of copies",
    "destination": "Set private destination",
    "enable": "Enable scheduled sends",
    "disable": "Remove destination",
    "send": "Save and send now",
    "verify": "Verify latest backup",
    "rehearse": "Test restore",
    "export": "Restore in quarantine",
}
_ACTIONS = {
    "recipient": "Replace the age public key. This stops scheduling and sends.",
    "create": "Save an encrypted local backup and trim older copies.",
    "schedule": "Scheduled sends turn off.",
    "cancel": "Stop scheduling and sends. Keep existing backups.",
    "retention": "Older copies are removed after the next successful backup.",
    "destination": "Save this private Telegram destination. Scheduled sends turn off.",
    "enable": "Send encrypted backups to the saved private Telegram chat on each future run.",
    "disable": "Stop sends. Remove this destination and local token. Revoke the token in BotFather too.",
    "send": "Create a new encrypted backup and send it to the saved private Telegram chat now.",
    "rehearse": "Test restore on this separate host. No bot will start. Test data will be removed.",
    "export": "Restore to private disk on this separate host. Keep the result in quarantine.",
}
_RESULTS = {
    "off": "Off",
    "started": "Running or interrupted",
    "local": "Local copy verified",
    "failed": "Failed - check disk and database",
    "accepted": "Telegram accepted all parts",
    "uncertain": "Unknown - check chat before retry",
}


class Schedule(BaseModel):
    model_config = ConfigDict(
        strict=True, extra="forbid", hide_input_in_errors=True, validate_assignment=True
    )
    recipient: str = Field(default="", pattern=r"^(age1[a-z0-9]{58})?$", repr=False)
    sealed: str = Field(default="", max_length=16384, repr=False)
    minutes: int = Field(default=0, ge=0, le=5256000)
    keep: int = Field(default=7, ge=1, le=10000)
    send: bool = False
    due: int = 0
    last: int = 0
    result: Literal["off", "started", "local", "failed"] = "off"
    sent: int = 0
    delivery: Literal["off", "uncertain", "accepted"] = "off"


def _directory(state: Path) -> Path:
    directory = state / "backups"
    directory.mkdir(exist_ok=True, mode=0o700)
    if directory.is_symlink() or directory.stat().st_mode & 0o077:
        raise PermissionError
    return directory


def _load(directory: Path) -> Schedule:
    path = directory / _FILE
    if not path.exists():
        return Schedule()
    return Schedule.model_validate_json(path.read_bytes())


def _save(directory: Path, schedule: Schedule) -> None:
    atomic(directory / _FILE, schedule.model_dump_json().encode())


def _when(stamp: int) -> str:
    return (
        datetime.fromtimestamp(stamp, UTC).strftime("%Y-%m-%d %H:%M UTC")
        if stamp
        else "None"
    )


def status(state: Path) -> str:
    try:
        plan = _load(state / "backups")
        interval = f"Every {plan.minutes} min" if plan.minutes else "Off"
        return (
            f"Schedule {interval}   Keep {plan.keep} copies\n"
            f"Last {_when(plan.last)} - {_RESULTS[plan.result]}\n"
            f"Next {_when(plan.due)}\n"
            f"Key {'set' if plan.recipient else 'missing'}   Destination {'set' if plan.sealed else 'missing'}\n"
            f"Scheduled sends {'on' if plan.send else 'off'}\n"
            f"Last send {_when(plan.sent)} - {_RESULTS[plan.delivery]}"
        )
    except Exception:  # noqa: BLE001 - never show private settings
        return "Backup status unknown. Check private settings."


def _signer(directory: Path, initialize: bool = False) -> Ed25519PrivateKey:
    path, public = directory / "signing.key", directory / "signing.pub"
    if initialize and not public.exists() and not path.exists():
        key = Ed25519PrivateKey.generate()
        atomic(path, key.private_bytes_raw())
        atomic(public, key.public_key().public_bytes_raw())
    if path.is_symlink() or path.stat().st_mode & 0o077:
        raise PermissionError
    key = Ed25519PrivateKey.from_private_bytes(path.read_bytes())
    if key.public_key().public_bytes_raw() != public.read_bytes():
        raise ValueError
    return key


def _existing(directory: Path) -> list[Path]:
    return sorted(
        p
        for p in directory.glob("*.stb")
        if re.fullmatch(r"[0-9]{19}-[a-f0-9]{16}\.stb", p.name)
        and not p.is_symlink()
        and p.is_file()
    )


def _protect(target: Destination) -> str:
    sealed = command(
        ["systemd-creds", "encrypt", "--with-key=host", "--name=shop-backup", "-", "-"],
        target.model_dump_json().encode(),
    )
    if not sealed:
        raise ValueError
    return sealed.decode("ascii")


def _target(plan: Schedule) -> Destination:
    data = command(
        ["systemd-creds", "decrypt", "--name=shop-backup", "-", "-"],
        plan.sealed.encode("ascii"),
    )
    return Destination.model_validate_json(data)


def _run(
    root: Path,
    project: str,
    compose: list[str],
    directory: Path,
    plan: Schedule,
    send: bool,
) -> None:
    plan.last, plan.result = int(time.time()), "started"
    _save(directory, plan)
    try:
        # مقابله با یک پروژهٔ Compose همنام در پوشهٔ دیگر
        verify_project(root, project)
        key = _signer(directory)
        path = create(root, project, compose, directory, plan.recipient, key)
        plan.result = "local"
        _save(directory, plan)
    except Exception:
        plan.result = "failed"
        _save(directory, plan)
        raise
    # حذف فقط پس از رمزگذاری، امضا، بازخوانی و ثبت پایدار خروجی جدید
    older = [p for p in _existing(directory) if p != path]
    for previous in older[: max(0, len(older) + 1 - plan.keep)]:
        previous.unlink()
    if send:
        plan.sent, plan.delivery = int(time.time()), "uncertain"
        _save(directory, plan)
        deliver(_target(plan), path, key.public_key().public_bytes_raw())
        plan.delivery = "accepted"
        _save(directory, plan)


def tick(root: Path, project: str, compose: list[str], state: Path) -> None:
    """فراخوان زیر قفل مشترک کنسول. پیش‌ثبت نوبت مانع تکرار ارسال بعد از وقفه است."""
    directory = state / "backups"
    if not directory.exists():
        return
    plan = _load(_directory(state))
    now = int(time.time())
    if not plan.minutes or not plan.due or plan.due > now:
        return
    audit(state, "backup_timer", "scheduled")
    plan.due = now + 60 * plan.minutes
    _save(directory, plan)
    try:
        _run(root, project, compose, directory, plan, plan.send)
    except Exception:  # noqa: BLE001 - پیام پایانه فاقد دادهٔ خصوصی بماند
        audit(state, "backup_timer", "unconfirmed")
        raise RuntimeError("Scheduled backup unconfirmed") from None
    audit(state, "backup_timer", "ok")


def _destination() -> Destination:
    kind = choose(
        "Private Telegram chat", {"user": "User", "bot": "Bot - allow both bots first"}
    )
    token = hidden("Enter the sending bot token.")
    sender = hidden("Enter the sending bot ID.")
    chat = hidden("Enter the approved private chat ID.")
    if chat != hidden("Repeat the private chat ID.") or not all(
        re.fullmatch("[1-9][0-9]{0,15}", value) for value in (sender, chat)
    ):
        raise ValueError
    target = Destination(
        token=token,
        sender=int(sender),
        chat=int(chat),
        recipient_bot=hidden("Enter the receiving bot name without @.")
        if kind == "bot"
        else "",
    )
    if (kind == "bot" and not target.recipient_bot) or target.sender == target.chat:
        raise ValueError
    if target.token.partition(":")[0] != str(target.sender):
        raise ValueError
    return target


def _amount(maximum: int) -> int:
    while True:
        value = input(f"1 to {maximum} or 0 for Back > ").strip()
        if value == "0":
            raise InterruptedError
        if re.fullmatch("[0-9]{1,7}", value) and 1 <= int(value) <= maximum:
            return int(value)
        say("Enter a number in the range shown.", "warn")


def _prepare(plan: Schedule, action: str) -> tuple[str, Destination | None]:
    """Collect inputs without writing. Confirm the actual change under review."""
    summary = _ACTIONS[action]
    target = None
    if action in ("create", "schedule", "enable", "send") and not plan.recipient:
        say("Set the backup key first.", "warn")
        raise InterruptedError
    if action in ("enable", "send") and not plan.sealed:
        say("Set the private destination first.", "warn")
        raise InterruptedError
    match action:
        case "recipient":
            recipient = hidden("Enter the independent age public key.")
            if not recipient or recipient != hidden("Repeat the age public key."):
                raise ValueError
            plan.recipient = recipient
            plan.send, plan.minutes, plan.due = False, 0, 0
        case "schedule":
            unit = choose("Repeat every", {"minutes": "Minutes", "hours": "Hours"})
            factor = 1 if unit == "minutes" else 60
            plan.minutes, plan.send = _amount(5256000 // factor) * factor, False
            summary = f"Save locally every {plan.minutes} minutes. " + summary
        case "cancel":
            plan.send, plan.minutes, plan.due = False, 0, 0
        case "retention":
            plan.keep = _amount(10000)
            summary = f"Keep {plan.keep} local copies. " + summary
        case "destination":
            target = _destination()
            plan.send = False
        case "enable":
            if not plan.minutes:
                say("Set a schedule first.", "warn")
                raise InterruptedError
            summary += f" Every {plan.minutes} minutes."
            plan.send = True
        case "disable":
            plan.sealed, plan.send = "", False
    return summary, target


def menu(root: Path, project: str, compose: list[str], state: Path) -> None:
    while True:
        before = _load(state / "backups")
        say(status(state))
        try:
            action = choose("Backups - see BACKUP.md for restore", LABELS)
        except InterruptedError:
            return
        try:
            if action == "verify":
                with locked(state):
                    directory = _directory(state)
                    with _existing(directory)[-1].open("rb") as bundle:
                        verify(bundle, (directory / "signing.pub").read_bytes())
                    audit(state, "backup_verify", "ok")
                    say(
                        "Signature and file verified. Test restore on a separate host.",
                        "ok",
                    )
                continue
            plan = before.model_copy()
            summary, target = _prepare(plan, action)
            with change(state, "backup_" + action, summary):
                directory = _directory(state)
                if _load(directory) != before:
                    say("Backup settings changed. Check them again.", "warn")
                    raise InterruptedError
                if action in ("create", "send"):
                    _run(root, project, compose, directory, plan, action == "send")
                    say(
                        _RESULTS[plan.delivery if action == "send" else plan.result],
                        "ok",
                    )
                elif action in ("rehearse", "export"):
                    if (
                        (directory / "signing.key").exists()
                        or plan.minutes
                        or plan.send
                    ):
                        raise PermissionError
                    count = recover(state / "recovery", export=action == "export")
                    say(f"Orders and balances match. Open orders {count}.", "ok")
                else:
                    if action == "recipient":
                        command(["age", "-r", plan.recipient], b"validation")
                        _signer(directory, initialize=True)
                        say("Keep signing.pub separate from the backups.", "warn")
                    elif action == "schedule":
                        plan.due = int(time.time()) + 60 * plan.minutes
                    elif action == "destination" and target:
                        plan.sealed = _protect(target)
                    elif action == "enable":
                        _target(plan)
                    _save(directory, plan)
                    say("Backup settings saved. Check the schedule.", "ok")
        except InterruptedError:
            say("Cancelled. No changes saved.", "warn")
        except BlockingIOError:
            say("Another task is running. Check again later.", "warn")
        except Exception:  # noqa: BLE001 - keep backup and destination data private
            say(
                "Backup action unconfirmed. Check status, disk space and BACKUP.md before retrying.",
                "danger",
            )


def finish_restore(host: Host, revision: int) -> None:
    """فقط پایگاه بازیابی‌شدهٔ همان میزبان، با خدمات خاموش و فروش متوقف."""
    from . import backup_archive as archive
    from .credentials import read

    host.require_owner()
    if type(revision) is not int or revision < 1:
        raise ValueError
    confirmed = hidden(
        "Type MATCHED only after checking the source, newer transactions and used approvals."
    )
    if confirmed != "MATCHED":
        raise InterruptedError
    with change(
        host.state,
        "restore_stopped",
        "End quarantine here only. Confirm owner approval, backup, source shutdown and replay checks. Sales stay stopped.",
    ):
        verified = host.state / "recovery" / "verified"
        plan = _load(host.state / "backups")
        values = read(host.root / ".env")[1]
        if (
            plan.minutes
            or plan.send
            or plan.sealed
            or (host.state / "pending").exists()
            or values.get("SHOP_PRODUCTION_ALLOWED", "false") != "false"
            or verified.is_symlink()
            or verified.stat().st_mode & 0o077
            or verified.stat().st_uid != os.geteuid()
        ):
            raise PermissionError
        processes = host.processes()
        if processes.get("postgres") != ("running", "healthy") or any(
            service != "postgres" and phase not in ("created", "exited")
            for service, (phase, _) in processes.items()
        ):
            raise PermissionError
        prefix = [*host.compose, "exec", "-T", "-u", "postgres", "postgres"]
        if (
            archive._query(prefix, archive._CHECK) != archive._SCHEMA
            or not archive._query(prefix, archive._RECONCILE).isdecimal()
            or (verified / "ledger.sha256").read_text()
            != archive._financial_digest(prefix)
            or (verified / "issued.sha256").read_text().strip()
            != archive._query(prefix, archive._ISSUED)
        ):
            raise ValueError
        # تعهد واقعی ناتمام ممکن است در فاصلهٔ تهیه نسخه تا توقف مبدأ تغییر کرده باشد.
        result = archive._query(
            prefix,
            f"""
            UPDATE shop.sales_control SET quarantine=false, revision=revision+1
            WHERE singleton AND mode='stopped' AND quarantine AND revision={revision}
              AND manager_id IS NULL AND audience='{{}}'
              AND NOT EXISTS (SELECT FROM shop.orders WHERE NOT sandbox AND state IN ('reserved','unknown'))
              AND NOT EXISTS (SELECT FROM shop.deposits WHERE NOT sandbox AND state IN ('open','sending','review','unknown'))
            RETURNING mode
        """,
        )
        if result != "stopped":
            raise PermissionError
        say("Recovery ended. Sales are stopped. No services started.", "ok")
