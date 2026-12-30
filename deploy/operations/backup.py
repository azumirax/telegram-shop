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
from deploy.operations.host import Host, verify_project
from deploy.operations.secure import atomic, audit, change, hidden, locked

_FILE = "schedule.json"
_ACTIONS = {
    "1": ("recipient", "تنظیم کلید عمومی مستقل. زمان‌بندی و ارسال خاموش خواهد شد."),
    "2": ("create", "ساخت نسخهٔ رمز‌شدهٔ محلی و اعمال نگهداری."),
    "3": ("schedule", "تغییر تناوب نسخهٔ محلی و خاموش کردن ارسال دوره‌ای."),
    "4": ("cancel", "توقف زمان‌بندی و ارسال بدون حذف نسخه‌ها."),
    "5": ("retention", "تغییر تعداد نسخه‌های محلی. حذف قدیمی‌ها پس از ساخت موفق بعدی."),
    "6": ("destination", "ثبت یا تعویض ربات و مقصد خصوصی. ارسال دوره‌ای خاموش می‌شود."),
    "7": ("enable", "ارسال رمز‌شده به مقصد ثبت‌شده در هر نوبت بعدی زمان‌بندی."),
    "8": (
        "disable",
        "توقف ارسال و حذف پیکربندی مقصد و توکن محلی. توکن را نزد ربات هم باطل کنید.",
    ),
    "9": ("send", "ساخت نسخهٔ تازه و ارسال به مقصد خصوصی ثبت‌شده. ارسال خارجی است."),
    "11": (
        "rehearse",
        "آزمون بازسازی در کانتینر جدا بدون راه‌اندازی ربات یا نگهداری خروجی.",
    ),
    "12": (
        "export",
        "بازسازی در قرنطینه. خروجی خصوصی روی دیسک حفاظت‌شده باقی خواهد ماند.",
    ),
}
_RESULTS = {
    "off": "خاموش",
    "started": "در حال اجرا یا وقفه",
    "local": "محلی معتبر",
    "failed": "ناموفق",
    "accepted": "پذیرش همهٔ بخش‌ها توسط تلگرام",
    "uncertain": "تأیید کامل نشد، پیش از تکرار بررسی شود",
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
        else "—"
    )


def status(state: Path) -> str:
    try:
        plan = _load(state / "backups")
        return (
            f"پشتیبان هر {plan.minutes} دقیقه (۰ خاموش) | نگهداری {plan.keep} نسخه"
            f" | آخرین اجرا {_when(plan.last)}، {_RESULTS[plan.result]} | بعدی {_when(plan.due)}\n"
            f"کلید مستقل {'ثبت شده' if plan.recipient else 'ندارد'} | "
            f"مقصد {'ثبت شده' if plan.sealed else 'ندارد'} | "
            f"ارسال دوره‌ای {'روشن' if plan.send else 'خاموش'} | "
            f"آخرین تلاش {_when(plan.sent)}، {_RESULTS[plan.delivery]}"
        )
    except Exception:  # noqa: BLE001 - پیام پایانه فاقد دادهٔ خصوصی بماند
        return "خواندن وضعیت پشتیبان ناموفق بود. تنظیمات خصوصی را بررسی کنید."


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
        raise RuntimeError("پشتیبان دوره‌ای تأیید نشد") from None
    audit(state, "backup_timer", "ok")


def _destination() -> str:
    kind = input(
        "نوع مقصد ۱ کاربر خصوصی، ۲ ربات خصوصی با اجازهٔ ارتباط در هر دو ربات. "
    ).strip()
    if kind not in ("1", "2"):
        raise ValueError
    target = Destination(
        token=hidden("توکن ربات مستقل ارسال"),
        sender=int(hidden("شناسهٔ عددی ربات فرستنده")),
        chat=int(hidden("شناسهٔ عددی مقصد خصوصی مجاز")),
        recipient_bot=hidden("نام کاربری ربات مقصد بدون @") if kind == "2" else "",
    )
    if (kind == "2" and not target.recipient_bot) or target.sender == target.chat:
        raise ValueError
    if target.token.partition(":")[0] != str(target.sender):
        raise ValueError
    return _protect(target)


def _configure(plan: Schedule, directory: Path, option: str) -> None:
    match option:
        case "1":
            recipient = hidden("کلید عمومی age از مسیر مستقل")
            if not recipient or recipient != hidden("تکرار کلید عمومی age"):
                raise ValueError
            plan.recipient = recipient
            command(["age", "-r", recipient], b"validation")
            _signer(directory, initialize=True)
            plan.send, plan.minutes, plan.due = False, 0, 0
            print("signing.pub را مستقل از نسخه برای احراز اصالت نگه دارید.")
        case "3":
            unit = input("۱ دقیقه، ۲ ساعت ").strip()
            minutes = int(input("تناوب عدد صحیح مثبت ")) * {"1": 1, "2": 60}[unit]
            if minutes <= 0 or not plan.recipient:
                raise ValueError
            plan.minutes, plan.due, plan.send = (
                minutes,
                int(time.time()) + 60 * minutes,
                False,
            )
        case "4":
            plan.send, plan.minutes, plan.due = False, 0, 0
        case "5":
            plan.keep = int(input("تعداد نسخه‌های محلی از ۱ تا ۱۰۰۰۰ "))
        case "6":
            plan.sealed, plan.send = _destination(), False
        case "7":
            if not (plan.minutes and plan.sealed and plan.recipient):
                raise ValueError
            _target(plan)
            plan.send = True
        case "8":
            plan.sealed, plan.send = "", False
        case _:
            raise ValueError
    _save(directory, plan)


def menu(root: Path, project: str, compose: list[str], state: Path) -> None:
    while True:
        before = _load(state / "backups")
        print(status(state))
        print(
            "۱ کلید عمومی  ۲ پشتیبان محلی  ۳ زمان‌بندی یا تغییر  ۴ توقف زمان‌بندی  ۵ نگهداری\n"
            "۶ ربات و مقصد  ۷ ارسال دوره‌ای  ۸ لغو و حذف مقصد  ۹ ساخت و ارسال دستی\n"
            "۱۰ اعتبارسنجی آخرین نسخه  ۱۱ تمرین روی میزبان جدا  ۱۲ بازیابی در قرنطینه  ۰ بازگشت\n"
            "راهنما و پیش‌نیازهای میزبان تازه در deploy/operations/BACKUP.md"
        )
        option = input("> ").strip()
        if option == "0":
            return
        try:
            if option == "10":
                with locked(state):
                    directory = _directory(state)
                    with _existing(directory)[-1].open("rb") as bundle:
                        verify(bundle, (directory / "signing.pub").read_bytes())
                    audit(state, "backup_verify", "ok")
                    print("اصالت و تمامیت معتبر است. بازیابی را جداگانه بیازمایید.")
                continue
            if option not in _ACTIONS:
                continue
            action, summary = _ACTIONS[option]
            with change(state, "backup_" + action, summary):
                directory = _directory(state)
                plan = _load(directory)
                if plan != before:
                    print("تنظیم یا وضعیت پشتیبان عوض شده است. دوباره بررسی کنید.")
                    raise InterruptedError
                if option in ("2", "9"):
                    if not plan.recipient or (option == "9" and not plan.sealed):
                        raise ValueError
                    _run(root, project, compose, directory, plan, option == "9")
                elif option in ("11", "12"):
                    if (
                        (directory / "signing.key").exists()
                        or plan.minutes
                        or plan.send
                    ):
                        raise PermissionError
                    count = recover(state / "recovery", export=option == "12")
                    print(f"دفترها و سفارش‌ها تطبیق یافتند. تعداد سفارش‌های باز {count}")
                else:
                    _configure(plan, directory, option)
        except InterruptedError:
            print("لغو شد.")
        except BlockingIOError:
            print("عملیات دیگری در جریان است.")
        except Exception:  # noqa: BLE001 - پیام پایانه فاقد دادهٔ خصوصی بماند
            print(
                "عملیات تأیید نشد. پیش‌نیازها، فضای آزاد، آخرین وضعیت و راهنمای بازیابی را بررسی کنید."
            )


def finish_restore(host: Host, revision: int) -> None:
    """فقط پایگاه بازیابی‌شدهٔ همان میزبان، با خدمات خاموش و فروش متوقف."""
    from . import backup_archive as archive
    from .credentials import read

    host.require_owner()
    if type(revision) is not int or revision < 1:
        raise ValueError
    confirmed = hidden(
        "پس از تطبیق مستقل مبدأ، تراکنش‌های جدیدتر و نشان‌های مصرف، «تطبیق شد» را وارد کنید."
    )
    if confirmed != "تطبیق شد":
        raise InterruptedError
    with change(
        host.state,
        "restore_stopped",
        "با اجازه مالک و پس از گرفتن پشتیبان، توقف مبدأ و بررسی بازپخش، تنها قرنطینه این مقصد رفع شود. فروش متوقف می‌ماند.",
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
        print("فروش متوقف است. هیچ سرویسی شروع نشد.")
