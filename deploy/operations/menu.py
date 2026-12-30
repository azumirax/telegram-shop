"""Independent private host console. No arbitrary commands, paths, projects or shell."""

import json
import os
import re
import resource
from collections.abc import Callable
from typing import Any

from . import credentials
from .host import ACTIONS, LEVELS, SERVICES, WINDOWS, Host, Unavailable, overview
from .secure import audit, change, hidden, locked

MODES = {
    "stopped": "توقف فروش (آماده‌سازی تنظیمات واقعی در محیط مجاز)",
    "test": "آزمایشی",
    "limited": "حالت فروش واقعی با دامنه محدود",
    "public": "حالت فروش واقعی عمومی",
}
PROVIDERS = {
    "sms": "پیامک",
    "gateway": "درگاه پرداخت",
    "stars": "استارز آزمایشی",
    "premium": "پرمیوم آزمایشی",
    "gift": "هدیه آزمایشی",
    "boost": "بوست آزمایشی",
    "reaction": "واکنش آزمایشی",
}
KEYS = {
    "api_key": "کلید دسترسی",
    "return_secret": "راز بازگشت",
    "webhook_secret": "راز وب‌هوک",
}


def choose(title: str, choices: dict[str, str]) -> str:
    print("\n" + title)
    for number, label in enumerate(choices.values(), 1):
        print(number, label)
    print("0 بازگشت")
    value = input("> ").strip()
    if not value.isdecimal() or not 1 <= int(value) <= len(choices):
        raise InterruptedError
    return list(choices)[int(value) - 1]


def count(data: dict[str, Any], name: str) -> int:
    value = data[name]
    if type(value) is not int or value < 0:
        raise Unavailable
    return value


def show(data: dict[str, Any], *, readiness: bool = True) -> None:
    schema = str(data["schema"])
    if not re.fullmatch("[0-9]{4}", schema):
        schema = "نامعلوم"
    print(
        "طرح داده",
        schema,
        "نسخه سیاست",
        count(data, "revision"),
        "حالت",
        MODES[data["mode"]],
    )
    print(
        "مجوز آزمایش مدیر",
        "دارد" if data["grant_manager"] is True else "ندارد",
        "تعداد در دامنه محدود",
        count(data, "audience_count"),
    )
    print(
        "صف در انتظار", count(data, "queued"), "نتیجه نامعلوم", count(data, "pending")
    )
    if data["quarantine"]:
        print("قرنطینه بازیابی فعال است.")
    if readiness:
        print("آمادگی فروش واقعی", "تایید شد" if data["ready"] is True else "تایید نشد")
        for reason in data["reasons"]:
            if re.fullmatch("[آ-غف-یءأۀؤئکگچپژ ،‌ٔ]{1,120}", reason) and not any(
                c.isdigit() for c in reason
            ):
                print("•", reason)
            else:
                print("• علت نامشخص. وابستگی‌ها را بررسی کنید.")


def sales(host: Host) -> None:
    current = host.rpc("sales_admin", {"action": "control"})
    show(current, readiness=False)
    actions = {"status": "بررسی آمادگی و علت عدم دسترسی"}
    if host.owner and not current["quarantine"]:
        actions.update(MODES)
    elif host.owner:
        actions["restore"] = "پایان بازیابی روی مقصد تازه با حفظ توقف فروش"
    mode = choose("فروش و دسترسی", actions)
    if mode == "status":
        show(host.rpc("sales_admin", {"action": "status"}))
        return
    host.require_owner()
    if mode == "restore":
        from .backup import finish_restore

        finish_restore(host, count(current, "revision"))
        return
    audience: list[int] = []
    manager = False
    message = (
        "سفارش جدید با سیاست تازه بررسی می‌شود. پیگیری تعهد قبلی در دامنه خودش می‌ماند."
    )
    if mode == "test":
        manager = (
            choose(
                "مجوز مستقل مدیر تعیین‌شده",
                {"no": "لغو یا بدون مجوز", "yes": "اعطای مجوز آزمایش"},
            )
            == "yes"
        )
        message += " مجوز آزمایش مدیر " + ("فعال" if manager else "لغو") + " می‌شود."
    elif mode in ("limited", "public"):
        ready = host.rpc("sales_admin", {"action": "status"})
        show(ready)
        if ready["ready"] is not True or ready["revision"] != current["revision"]:
            raise Unavailable
        message += " پذیرش پول مشتری و تعهد واقعی فعال می‌شود."
        if mode == "limited":
            raw = hidden(
                "شناسه‌های مجاز را با فاصله وارد کنید. فهرست قبلی جایگزین می‌شود."
            )
            ids = raw.split()
            if not 1 <= len(ids) <= 100 or not all(
                x.isdecimal() and 0 < int(x) < 2**52 for x in ids
            ):
                raise ValueError
            audience = [int(x) for x in ids]
            if (
                len(set(audience)) != len(ids)
                or hidden("همان فهرست را برای تطبیق تکرار کنید.").split() != ids
            ):
                raise ValueError
            message += f" تنها {len(ids)} حساب تاییدشده مجازند."
    operation = "sales_" + mode + ("_grant" if manager else "")
    with change(host.state, operation, MODES[mode] + " · " + message):
        result = host.rpc(
            "sales_admin",
            {
                "action": "set",
                "mode": mode,
                "audience": audience,
                "grant_manager": manager,
                "confirmed": True,
                "revision": current["revision"],
            },
        )
        show(result, readiness=result.get("ok") is not True)
        if result.get("ok") is not True or result["mode"] != mode:
            raise Unavailable


def provider(host: Host) -> None:
    host.require_owner()
    name = choose("اتصال سرویس", PROVIDERS)
    field = "api_key"
    environment = None
    if name == "gateway":
        environment = choose(
            "محیط انتخاب‌شده در پنل", {"sandbox": "آزمایشی", "production": "عملیاتی"}
        )
        field = choose("اعتبارنامه", KEYS)
    target = {"service": name, "field": field, "environment": environment}
    status = host.rpc("ops_private", {"action": "status", **target})
    version = count(status, "revision")
    print(
        "نسخه",
        version,
        "ثبت شده" if status["configured"] else "ثبت نشده",
        "سرویس فعال" if status["enabled"] else "سرویس خاموش",
    )
    actions = {"replace": "ثبت یا تعویض"}
    if status["configured"]:
        actions["revoke"] = "لغو"
    action = choose("عملیات", actions)
    data: dict[str, Any] = {
        **target,
        "action": action,
        "confirmed": True,
        "revision": version,
    }
    if action == "replace":
        value = hidden("مقدار تازه را وارد کنید.")
        if not value or hidden("مقدار را تکرار کنید.") != value:
            raise ValueError
        data["value"] = value
    title = " · ".join(
        [actions[action], PROVIDERS[name], environment or "", KEYS[field]]
    )
    with change(
        host.state,
        "_".join([name, environment or "private", action, field]),
        title
        + " سرویس خاموش و اعتبار آزمون قبلی لغو می‌شود. پیگیری سفارش قبلی حفظ می‌شود.",
    ):
        new = host.rpc("ops_private", data)
        if (
            count(new, "revision") != version + 1
            or new["enabled"]
            or new["configured"] != (action == "replace")
        ):
            raise Unavailable
        print(
            "نسخه ثبت شد.",
            version + 1,
            "برای فعال‌سازی تنظیمات عادی و آزمون اتصال را در پنل بررسی کنید.",
        )


def environment(host: Host) -> None:
    host.require_owner()
    if (host.state / "pending").exists():
        with change(
            host.state,
            "resume_settings",
            "عملیات پیشین قطع شده است. وابستگی با نسخه موجود روی دیسک دوباره هماهنگ می‌شود.",
        ):
            credentials.resume(host)
        print("هماهنگی تنظیمات تایید شد.")
        return
    raw, values = credentials.read(host.root / ".env")
    names = {
        k: v
        for k, v in credentials.LABELS.items()
        if host.market or not k.startswith("MARKET_")
    }
    labels = {
        k: v + (" · ثبت شده" if values.get(k, "") not in ("", "0") else " · خالی")
        for k, v in names.items()
    }
    labels["restore"] = "بازگشت به تنظیم قبلی"
    key = choose("تنظیمات خصوصی · نسخه " + str(credentials.revision(host)), labels)
    value = ""
    if key == "restore":
        key = credentials.rollback_key(host)
        if key not in names:
            print("نسخه قابل بازگشت پیدا نشد.")
            return
        action = "restore"
        title = "بازگردانی یک نسخه"
    else:
        if key in credentials.BOOTSTRAP and values.get(key, "") not in ("", "0"):
            print(
                "تعویض نیاز به انتقال امن وابستگی‌ها دارد. تغییر مستقیم می‌تواند داده را غیرقابل خواندن کند."
            )
            return
        actions = {"replace": "ثبت یا تعویض"}
        if key in credentials.REVOCABLE and values.get(key):
            actions["revoke"] = "لغو محلی"
        action = choose(names[key], actions)
        title = actions[action]
        if action == "replace":
            if key.endswith("_HASH"):
                print("رمز ورود از ۱۴ تا ۱۲۸ نویسه. فقط هش ذخیره می‌شود.")
            elif key.endswith(("_PASSWORD", "_SECRET", "_KEY")):
                print(
                    "۶۴ رقم تصادفی هگز کوچک از منبع امن مستقل. نسخه بازیابی را جدا نگه دارید."
                )
            value = hidden("مقدار تازه را وارد کنید.")
            if not value or value != hidden("همان مقدار را تکرار کنید."):
                raise ValueError
    if key.startswith("MARKET_"):
        title += {
            "replace": " و فعال کردن ورود نقش محدود پایگاه",
            "revoke": " و بستن ورود نقش پایگاه",
            "restore": " و بازگردانی وضعیت ورود نقش پایگاه",
        }[action]
    with change(
        host.state,
        action + "_" + key.lower(),
        title
        + " · "
        + names[key]
        + " · برنامه‌های مصرف‌کننده باید متوقف باشند. اطلاعات قبلی ممکن است از اعتبار بیفتد.",
    ):
        credentials.save(
            host,
            raw,
            key,
            value,
            revoke=action == "revoke",
            restore=action == "restore",
        )
        print(
            "نسخه",
            credentials.revision(host),
            "ثبت شد. از بخش سرویس‌ها برنامه‌ها را به ترتیب شروع و بررسی کنید.",
        )


def device(host: Host) -> None:
    host.require_owner()
    options = {
        "status": "وضعیت",
        "init": "آماده‌سازی محل خالی",
        "activate": "ثبت دستگاه",
        "revoke": "لغو دستگاه و نشست‌ها",
    }
    action = choose("کنسول دستگاه مالک", options)
    if action == "status":
        host.device_action(action)
    else:
        with change(
            host.state,
            "device_" + action,
            options[action] + " · با کنسول دستگاه مالک ادامه می‌دهید.",
        ):
            host.device_action(action)


def settings(host: Host) -> None:
    host.require_owner()
    actions = {
        "provider": "کلیدهای سرویس، بازگشت و وب‌هوک",
        "env": "توکن، ورود، شناسه‌ها و زیرساخت",
        "vault": "راهنمای خزانه، نشست و کارگزار مستقل",
    }
    if host.device:
        actions["device"] = "دستگاه مالک"
    choice = choose("تنظیمات محرمانه", actions)
    if choice == "vault":
        print(
            "کنسول مستقل خزانه و نشست را با مجوز جداگانه در میزبان مربوط استفاده کنید.\n"
            "deploy/fragment_signer/KEY_VAULT.md · deploy/fragment_live/README.md · docs/FRAGMENT_MARKET.md\n"
            "این منو کیف، مجوز خرید پیشین یا امضاکننده را باز نمی‌کند."
        )
        return
    {"provider": provider, "env": environment, "device": device}[choice](host)


def service(host: Host) -> None:
    host.require_owner()
    name = choose(
        "سرویس‌های همین استقرار",
        {s: SERVICES[s] for s in host.services if not s.startswith("market-")},
    )
    action = choose(SERVICES[name], ACTIONS)
    refresh = action == "start" and name not in ("postgres", "redis")
    summary = SERVICES[name] + " · " + ACTIONS[action]
    if refresh:
        summary += " با تصویر نصب‌شده و آخرین تنظیمات میزبان"
    elif action != "start":
        summary += (
            " · وقفه سرویس تا خروج پردازشگر. پیش از توقف ربات فروش را متوقف کنید."
        )
    with change(host.state, action + "_" + name, summary):
        host.operate(name, action, recreate=refresh)
        print(
            "وضعیت فرایند تایید شد. سلامت کاربردی را از نمای کلی و گزارش‌ها بررسی کنید."
        )


def logs(host: Host) -> None:
    service = choose("گزارش‌ها", {s: SERVICES[s] for s in host.services})
    level = choose("شدت", LEVELS)
    window = choose("بازه", WINDOWS)
    follow = (
        choose("روش مشاهده", {"tail": "آخرین رخدادها", "live": "زنده تا Ctrl+C"})
        == "live"
    )
    print("زمان UTC · فقط دسته رخداد از ۱۵۰ سطر اخیر در هر بار خواندن")
    for event in host.events(service, window, level, follow=follow):
        print(event)


def history(host: Host) -> None:
    with (host.state / "events").open("rb") as stream:
        stream.seek(max(0, os.fstat(stream.fileno()).st_size - 65536))
        rows = stream.readlines()[-40:]
    print("زمان UTC، شناسه محلی مجری، عملیات، دلیل یا نتیجه")
    for raw in rows:
        row = json.loads(raw)
        if re.fullmatch("[0-9T:+-]{25}", row["at"]) and all(
            re.fullmatch("[a-z_-]{1,80}", row[k]) for k in ("action", "result")
        ):
            print(row["at"], count(row, "actor"), row["action"], row["result"])


def backup_menu(host: Host) -> None:
    host.require_owner()
    from .backup import menu

    menu(host.root, host.project, host.compose, host.state)


def dashboard(host: Host) -> None:
    from .backup import status

    overview(host)
    print(status(host.state))
    show(host.rpc("sales_admin", {"action": "status"}))


def help_page(host: Host) -> None:
    print("""راهنما · deploy/operations/README.md
۱ برای عیب‌یابی ابتدا سلامت، آخرین خطا و نسخه را بررسی کنید.
۲ پیش از نگهداری، فروش را متوقف کنید. یک نسخه پشتیبان سالم داشته باشید.
۳ ربات و ورودی وب، سپس API را متوقف کنید. پایگاه و کش آخرین اجزای توقف هستند.
۴ برای شروع ابتدا پایگاه و کش، سپس API، ورودی امن و ربات را بررسی کنید.
۵ برای بازیابی صف، سلامت وابستگی‌ها و اجرای یک ربات را بررسی کنید.
   سفارش نامعلوم را از همان مرجع در گزارش پنل پیگیری کنید. پرداخت و استرداد را تکرار نکنید.
۶ علت خطا را از رویدادهای پالایش‌شده و وضعیت فروش بررسی کنید. نتیجه نامشخص را تکرار نکنید.
تنظیمات عادی در پنل است. راهنمای پشتیبان و بازیابی مجزا در deploy/operations/BACKUP.md""")
    if host.market:
        print("کنترل مستقل سرویس‌های تامین در docs/FRAGMENT_MARKET.md")


def console(host: Host) -> None:
    routes: dict[str, tuple[str, Callable[[Host], None]]] = {
        "overview": ("نمای کلی و بررسی سلامت", dashboard),
        "sales": ("فروش، مجوز آزمایش، صف و آمادگی", sales),
        "logs": ("گزارش زنده و تاریخی", logs),
        "history": ("سابقه عملیات سرور", history),
        "help": ("راهنمای عملیات و بازیابی صف", help_page),
    }
    if host.owner:
        routes.update(
            services=("مدیریت سرویس‌ها", service),
            settings=("تنظیمات محرمانه", settings),
            backup=("پشتیبان و بازیابی", backup_menu),
        )
    audit(host.state, "terminal", "opened")
    while True:
        try:
            route = choose(
                "استارینو · پایانه خصوصی سرور", {key: v[0] for key, v in routes.items()}
            )
        except (InterruptedError, KeyboardInterrupt, EOFError):
            return
        try:
            routes[route][1](host)
        except InterruptedError:
            print("عملیات لغو شد.")
        except BlockingIOError:
            print("عملیات دیگری در جریان است. پس از پایان وضعیت را بازبینی کنید.")
        except (KeyboardInterrupt, EOFError):
            print("مشاهده یا عملیات قطع شد. نتیجه را بررسی کنید.")
        except PermissionError:
            print("مجوز این اقدام یا پیش‌نیاز امنیتی موجود نیست.")
        except Exception:  # noqa: BLE001 - no exception data on the private terminal
            print(
                "نتیجه تایید نشد. پیش‌نیاز، نسخه، اعتبار ورودی و سلامت وابستگی‌ها را بررسی کنید."
            )


def main(*, timer: bool = False) -> int:
    os.umask(0o077)
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    try:
        host = Host.installed(timer=timer)
        if timer:
            from .backup import tick

            with locked(host.state):
                tick(host.root, host.project, host.compose, host.state)
        else:
            console(host)
    except BlockingIOError:
        return 0 if timer else 1
    except (Exception, KeyboardInterrupt):  # noqa: BLE001 - never reveal launch failures
        print("پایانه در دسترس نیست. نصب، مالکیت پرونده‌ها و مجوز ورود را بررسی کنید.")
        return 1
    return 0
