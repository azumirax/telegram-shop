"""Fixed local deployment and bounded Compose actions for the private terminal."""

import json
import os
import re
import shutil
import subprocess
import time
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .secure import actor, private_terminal

SERVICES = {
    "bot": "ربات و صف",
    "api": "برنامه پنل",
    "panel-proxy": "ورودی امن پنل",
    "redis": "کش",
    "postgres": "پایگاه",
    "market-broker": "کارگزار تامین",
    "market-authority": "مرجع مستقل تامین",
}
NEEDS = {
    "api": ("postgres", "redis"),
    "bot": ("api", "postgres", "redis"),
    "panel-proxy": ("api",),
}
PHASES = {
    "running": "در حال اجرا",
    "exited": "متوقف",
    "restarting": "در حال شروع دوباره",
    "paused": "معلق",
    "dead": "خراب",
    "created": "ایجاد شده",
}
CHECKS = {"healthy": "آماده", "unhealthy": "ناسالم", "starting": "در حال شروع"}
ACTIONS = {"start": "شروع", "stop": "توقف", "restart": "راه‌اندازی دوباره"}
WINDOWS = {"5m": "پنج دقیقه", "1h": "یک ساعت", "24h": "یک روز"}
LEVELS = {"all": "همه", "warning": "هشدار و خطا", "error": "خطا"}
UNITS = {
    "starino-customer-device.socket": "سوکت امضاکننده خرید مشتری",
    "starino-backup.timer": "زمان‌بند پشتیبان",
    "starino-fragment.service": "پایش نشست فرگمنت",
}
DOCKER = "/usr/bin/docker"
STATE = Path("/var/lib/starino-ops")
INPUT = Path("/etc/starino-ops/install.json")


class Unavailable(Exception):
    """No subprocess output should escape the terminal boundary."""


def run(root: Path, args: list[str], *, data: bytes = b"", timeout: int = 25) -> bytes:
    try:
        result = subprocess.run(
            args,
            cwd=root,
            input=data,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT if "logs" in args else subprocess.DEVNULL,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        raise Unavailable from None
    if result.returncode or len(result.stdout) > 2**22:
        raise Unavailable
    return result.stdout


def protect(path: Path, *, private: bool = False) -> None:
    if path.resolve(strict=True) != path:
        raise PermissionError
    for parent in (*path.parents, path):
        info = parent.stat()
        if info.st_uid != 0 or info.st_mode & (
            0o077 if private and parent == path else 0o022
        ):
            raise PermissionError


def verify_project(root: Path, project: str) -> None:
    if not re.fullmatch("[a-z0-9][a-z0-9_-]{0,62}", project):
        raise ValueError
    dirs = run(
        root,
        [
            DOCKER,
            "ps",
            "-a",
            "--filter",
            f"label=com.docker.compose.project={project}",
            "--format",
            '{{.Label "com.docker.compose.project.working_dir"}}',
        ],
    )
    if not dirs or any(path != bytes(root) for path in dirs.splitlines()):
        raise Unavailable


@dataclass(frozen=True)
class Host:
    root: Path
    state: Path
    project: str
    owner: bool
    https: bool
    device: bool
    market: bool = False

    @classmethod
    def installed(cls, *, timer: bool) -> "Host":
        if os.geteuid() or not (timer or private_terminal()):
            raise PermissionError
        protect(INPUT, private=True)
        protect(STATE, private=True)
        config = json.loads(INPUT.read_bytes())
        root = Path(config["root"])
        protect(root)
        if (root / ".env").exists() or (root / ".env").is_symlink():
            protect(root / ".env", private=True)
        if Path.cwd() != root or not re.fullmatch(
            "[a-z0-9][a-z0-9_-]{0,62}", config["project"]
        ):
            raise PermissionError
        uid = actor()
        owner = uid in (0, config["owner"])
        if not owner and (timer or uid != config["observer"]):
            raise PermissionError
        return cls(
            root,
            STATE,
            config["project"],
            owner,
            config["https"],
            config["device"],
            config["market"],
        )

    @property
    def services(self) -> tuple[str, ...]:
        return tuple(
            s
            for s in SERVICES
            if (self.https or s != "panel-proxy")
            and (self.market or not s.startswith("market-"))
        )

    @property
    def compose(self) -> list[str]:
        prefix = [DOCKER, "compose", "-p", self.project, "-f", "compose.yaml"]
        if self.https:
            prefix += ["-f", "deploy/https.yaml"]
        if self.device:
            prefix += ["-f", "deploy/device.yaml"]
        if self.market:
            prefix += [
                "-f",
                "compose.market.yaml",
                "-f",
                "deploy/fragment_live/market.yaml",
                "--profile",
                "market",
            ]
        return [*prefix, "--profile", "telegram"]

    def require_owner(self) -> None:
        if not self.owner:
            raise PermissionError

    def verify_project(self) -> None:
        verify_project(self.root, self.project)

    def command(self, *args: str, data: bytes = b"", timeout: int = 25) -> bytes:
        self.verify_project()
        return run(self.root, [*self.compose, *args], data=data, timeout=timeout)

    def processes(self) -> dict[str, tuple[str, str]]:
        items = {}
        for line in self.command("ps", "--all", "--format", "json").splitlines():
            item = json.loads(line)
            if (
                item.get("Service") not in self.services
                or item.get("Project") != self.project
            ):
                continue
            name = item["Service"]
            if name in items:
                raise Unavailable
            items[name] = item["State"], item.get("Health", "")
        return items

    def rpc(self, module: str, payload: dict[str, Any]) -> dict[str, Any]:
        if module not in ("ops_private", "sales_admin"):
            raise ValueError
        if module != "sales_admin" or payload not in (
            {"action": "status"},
            {"action": "control"},
        ):
            self.require_owner()
        # Pick ONE execution method before writing. Never retry a write after a timeout.
        active = self.processes().get("api", ("", ""))[0] == "running"
        args = (
            ("exec", "-T")
            if active
            else ("run", "--rm", "--no-deps", "--pull", "never", "-T")
        )
        raw = self.command(
            *args,
            "api",
            "python",
            "-m",
            "app." + module,
            data=json.dumps(payload).encode() + b"\n",
            timeout=50,
        )
        result = json.loads(raw)
        if not isinstance(result, dict) or (
            result.get("ok") is not True
            and not (
                module == "sales_admin"
                and result.get("ok") is False
                and result.get("reasons")
            )
        ):
            raise Unavailable
        return result

    def device_action(self, action: str) -> None:
        self.require_owner()
        if (
            not self.device
            or action not in {"status", "init", "activate", "revoke"}
            or not private_terminal()
        ):
            raise PermissionError
        self.verify_project()
        directory = self.root.parent / "shop-phase5-device"
        if (
            directory.resolve(strict=True) != directory
            or directory.stat().st_mode & 0o077
        ):
            raise PermissionError
        args = [
            *self.compose,
            "run",
            "--rm",
            "--no-deps",
            "--pull",
            "never",
            "--interactive",
            "-v",
            f"{directory}:/run/shop-device-admin:rw",
            "api",
            "python",
            "-m",
            "app.owner_console",
            action,
        ]
        # The existing owner console reads its own TTY, including the second revocation check.
        if subprocess.run(
            args, cwd=self.root, stderr=subprocess.DEVNULL, timeout=150, check=False
        ).returncode:
            raise Unavailable

    def operate(self, service: str, action: str, *, recreate: bool = False) -> None:
        self.require_owner()
        if (
            service not in self.services
            or service.startswith("market-")
            or action not in ACTIONS
        ):
            raise ValueError
        if (
            action != "stop"
            and service in ("api", "bot")
            and (self.state / "pending").exists()
        ):
            raise Unavailable
        before = self.processes()
        if service in ("postgres", "redis") and any(
            name.startswith("market-") and phase == "running"
            for name, (phase, _) in before.items()
        ):
            raise Unavailable
        if action == "start" and before.get(service, ("", ""))[0] not in (
            "",
            "created",
            "exited",
        ):
            raise Unavailable
        if action != "start" and before.get(service, ("", ""))[0] != "running":
            raise Unavailable
        if action != "stop" and any(
            before.get(dep) != ("running", "healthy") for dep in NEEDS.get(service, ())
        ):
            raise Unavailable
        if action != "start" and any(
            service in deps
            and before.get(child, ("", ""))[0] not in ("", "exited", "created")
            for child, deps in NEEDS.items()
        ):
            raise Unavailable
        if (
            service == "bot"
            and action != "start"
            and self.rpc("sales_admin", {"action": "control"}).get("mode") != "stopped"
        ):
            raise Unavailable
        if recreate:
            if action != "start" or service not in ("api", "bot", "panel-proxy"):
                raise ValueError
            args = [
                "up",
                "-d",
                "--no-deps",
                "--pull",
                "never",
                "--no-build",
                "--wait",
                "--wait-timeout",
                "90",
            ]
        elif action == "start":
            args = ["start"]
        elif action == "stop":
            args = ["stop", "--timeout", "90"]
        else:
            args = ["restart", "--no-deps", "--timeout", "90"]
        self.command(*args, service, timeout=110)
        for _ in range(30):
            phase, check = self.processes().get(service, ("", ""))
            if action == "stop":
                if phase == "exited":
                    return
            elif phase == "running" and (
                check == "healthy" or (not check and service in ("bot", "panel-proxy"))
            ):
                if service not in ("bot", "panel-proxy"):
                    return
                time.sleep(3)
                if self.processes().get(service, ("", ""))[0] == "running":
                    return
            time.sleep(2)
        raise Unavailable

    def events(
        self, service: str, window: str, level: str, *, follow: bool = False
    ) -> Iterator[str]:
        if service not in self.services or window not in WINDOWS or level not in LEVELS:
            raise ValueError
        last = ""
        while True:
            raw = self.command(
                "logs",
                "--no-color",
                "--no-log-prefix",
                "--timestamps",
                "--tail",
                "150",
                "--since",
                last or window,
                service,
            )
            previous = last
            for line in raw.decode(errors="replace").splitlines():
                stamp, _, body = line.partition(" ")
                if not re.fullmatch(
                    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,9})?Z",
                    stamp,
                ):
                    continue
                if stamp <= previous:
                    continue
                last = max(last, stamp)
                event = safe_event(body.lower(), level)
                if event:
                    yield f"{stamp[:19]}Z  {SERVICES[service]}  {event}"
            if not follow:
                return
            time.sleep(4)


# Classify rather than trying to redact arbitrary secrets, log arguments or terminal escapes.
def safe_event(body: str, level: str) -> str:
    for pattern, label in (
        ("bot_stopped", "پردازش ربات متوقف شد"),
        ("telegram request failed", "نتیجه ارسال تلگرام نامعلوم است"),
        ("bot store unavailable", "ارتباط با مخزن ربات قطع است"),
        ("deposit status unavailable", "وضعیت واریز در دسترس نیست"),
        ("bot update failed", "خطای پردازش پیام"),
        ("timeout", "پایان مهلت پاسخ"),
        ("connection refused", "اتصال رد شد"),
        ("authentication failed", "خطای احراز"),
        ("no space left", "فضای دیسک کافی نیست"),
        ("out of memory", "حافظه کافی نیست"),
    ):
        if pattern in body:
            return "خطا · " + label
    if re.search(r"\b(error|exception|failed|critical|fatal|traceback|panic)\b", body):
        return "خطا · بررسی وابستگی و سلامت لازم است"
    if level != "error" and re.search(r"\b(warning|warn|unavailable|pending)\b", body):
        return "هشدار · بررسی صف و وابستگی لازم است"
    return "اطلاع · رخداد سرویس" if level == "all" else ""


def overview(host: Host) -> None:
    print("زمان UTC", datetime.now(UTC).isoformat(timespec="seconds"))
    free = shutil.disk_usage(host.root).free // (2**20)
    memory = re.search(rb"MemAvailable:\s+(\d+) kB", Path("/proc/meminfo").read_bytes())
    print(
        "دیسک و حافظه آزاد (MiB)",
        free,
        int(memory[1]) // 1024 if memory else "نامعلوم",
        "بار یک دقیقه",
        round(os.getloadavg()[0], 2),
    )
    try:
        revision = run(host.root, ["/usr/bin/git", "rev-parse", "HEAD"]).strip()
        if not re.fullmatch(b"[0-9a-f]{40}", revision):
            raise Unavailable
        print("نسخه مخزن", revision.decode()[:12])
    except Unavailable:
        print("نسخه مخزن نامعلوم")
    for unit, title in UNITS.items():
        try:
            run(
                host.root,
                ["/usr/bin/systemctl", "is-active", "--quiet", unit],
                timeout=5,
            )
            print(title, "فعال")
        except Unavailable:
            print(title, "فعال بودن تایید نشد")
    print("وضعیت امضاکننده، نشست و تامین را در بررسی آمادگی فروش ببینید.")
    try:
        processes = host.processes()
        for svc in host.services:
            phase, health = processes.get(svc, ("", ""))
            image = (
                host.command("images", "-q", svc).strip().removeprefix(b"sha256:")
                if phase
                else b""
            )
            print(
                SERVICES[svc],
                "تصویر",
                image[:12].decode()
                if re.fullmatch(b"[a-f0-9]{12,64}", image)
                else "نامعلوم",
                PHASES.get(phase, "نامعلوم"),
                CHECKS.get(health, "سلامت نامعلوم"),
            )
        for svc in host.services:
            errors = list(host.events(svc, "24h", "error"))
            if errors:
                print("آخرین خطای قابل تشخیص", errors[-1])
    except (Unavailable, KeyError, ValueError):
        print(
            "بخشی از اطلاعات در دسترس نیست. Docker، پروژه انتخاب‌شده و تنظیمات را بررسی کنید."
        )
