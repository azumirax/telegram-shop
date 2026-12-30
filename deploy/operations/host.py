"""Fixed local deployment and bounded Compose actions for the private terminal."""

import json
import os
import re
import select
import shutil
import subprocess
import termios
import time
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from . import retained
from .display import MODES, PHASES, Snapshot, say
from .secure import actor, private_terminal

SERVICES = {
    "bot": "Bot",
    "api": "Panel API",
    "panel-proxy": "Panel proxy",
    "redis": "Cache",
    "postgres": "Database",
    "market-broker": "Market broker",
    "market-authority": "Market authority",
}
NEEDS = {
    "market-authority": ("postgres",),
    "market-broker": ("postgres", "market-authority"),
    "api": ("postgres", "redis"),
    "bot": ("api", "postgres", "redis"),
    "panel-proxy": ("api",),
}
CHECKS = {"healthy": "Healthy", "unhealthy": "Unhealthy", "starting": "Starting"}
ACTIONS = {"start": "Start", "stop": "Stop", "restart": "Restart"}
WINDOWS = {"5m": "5 minutes", "1h": "1 hour", "24h": "24 hours"}
LEVELS = {"all": "All", "warning": "Warnings and errors", "error": "Errors"}
UNITS = {
    "starino-market-runtime.service": "Customer session storage",
    "starino-customer-device.service": "Customer signer",
    "starino-customer-device.socket": "Customer signer socket",
    "starino-backup.timer": "Backup timer",
    "starino-fragment.service": "Fragment session monitor",
}
DOCKER = "/usr/bin/docker"
STATE = Path("/var/lib/starino-ops")
INPUT = Path("/etc/starino-ops/install.json")


class Unavailable(Exception):
    """No subprocess output should escape the terminal boundary."""


def run(
    root: Path, args: list[str], *, data: bytes = b"", timeout: float = 25
) -> bytes:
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
    if (
        result.returncode
        and args[-1] == "app.ops_private"
        and result.stdout.strip() == b'{"ok":false,"error":"conflict"}'
    ):
        raise Unavailable("changed")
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


def verify_project(root: Path, project: str, *, timeout: float = 25) -> None:
    if not re.fullmatch("[a-z0-9][a-z0-9_-]{0,62}", project):
        raise ValueError
    rows = run(root, retained.processes(project), timeout=timeout)
    if not rows:
        raise Unavailable
    others = []
    for line in rows.splitlines():
        parts = line.split(b"\t")
        if len(parts) != 3:
            raise Unavailable
        if parts[2] != bytes(root):
            others.append(line)
    if others:
        if project != retained.PROJECT:
            raise Unavailable
        try:
            protect(INPUT, private=True)
            config = json.loads(INPUT.read_bytes())
            kept = config["retained"]
            if (
                config["project"] != project
                or config["root"] != str(root)
                or retained.fingerprints(b"\n".join(others), Path(kept["base"]))
                != kept["services"]
            ):
                raise Unavailable
        except (KeyError, ValueError, OSError, TypeError):
            raise Unavailable from None


@dataclass(frozen=True)
class Host:
    root: Path
    state: Path
    project: str
    owner: bool
    https: bool
    device: bool
    market: bool = False
    retained_env: str = ""
    retained_device: Path | None = None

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
        env, directory = "", None
        if kept := config.get("retained"):
            if config["project"] != retained.PROJECT or os.path.lexists(root / ".env"):
                raise PermissionError
            base = Path(kept["base"])
            env = retained.environment(
                base,
                config["owner"],
                kept["env"],
                kept["commit"],
                market=config["market"],
            )
            directory = retained.device(base)
        return cls(
            root,
            STATE,
            config["project"],
            owner,
            config["https"],
            config["device"],
            config["market"],
            env,
            directory,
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
    def settings_file(self) -> Path:
        if self.retained_env:
            if not self.market:
                raise PermissionError
            path = INPUT.with_name("market.env")
            protect(path, private=True)
            retained.market_settings(path)
            return path
        return self.root / ".env"

    @property
    def compose(self) -> list[str]:
        prefix = [DOCKER, "compose", "-p", self.project, "-f", "compose.yaml"]
        if self.https:
            prefix += ["-f", "deploy/https.yaml"]
        if self.device:
            prefix += ["-f", "deploy/device.yaml"]
        if self.retained_env:
            prefix += ["--env-file", self.retained_env, "-f", "deploy/retained.yaml"]
        if self.market:
            if self.retained_env:
                prefix += ["--env-file", str(self.settings_file)]
                # Separate system approval. Neither market.env nor the menu can
                # promote a staging process. New containers must pass Settings too.
                approval = INPUT.with_name("production.env")
                if os.path.lexists(approval):
                    protect(approval, private=True)
                    if approval.read_bytes() != (
                        b"SHOP_ENVIRONMENT=production\nSHOP_PRODUCTION_ALLOWED=true\n"
                    ):
                        raise PermissionError
                    prefix += ["--env-file", str(approval)]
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

    def command(self, *args: str, data: bytes = b"", timeout: float = 25) -> bytes:
        self.verify_project()
        return run(self.root, [*self.compose, *args], data=data, timeout=timeout)

    def snapshot(self) -> Snapshot:
        """Small local reads only. Never start a container or call the market here."""
        bot = ""
        try:
            verify_project(self.root, self.project, timeout=0.5)
            raw = run(
                self.root,
                [*self.compose, "ps", "--all", "--format", "json"],
                timeout=0.7,
            )
            processes = self._parse_processes(raw)
            phase = processes.get("bot", ("", ""))[0]
            bot = phase if phase in PHASES else ""
            if processes.get("postgres") == ("running", "healthy"):
                result = run(
                    self.root,
                    [
                        *self.compose,
                        "exec",
                        "-T",
                        "-u",
                        "postgres",
                        "postgres",
                        "psql",
                        "-XqAt",
                        "-U",
                        "shop",
                        "-d",
                        "shop",
                        "-v",
                        "ON_ERROR_STOP=1",
                    ],
                    data=b"""BEGIN READ ONLY;
                        SET LOCAL statement_timeout='300ms';
                        SELECT mode, (SELECT count(*) FROM shop.orders WHERE state='reserved'),
                        (SELECT count(*) FROM shop.orders WHERE state='unknown')
                        FROM shop.sales_control WHERE singleton;
                        COMMIT;""",
                    timeout=0.8,
                )
                mode, waiting, pending = result.decode("ascii").strip().split("|")
                if mode in MODES and waiting.isdecimal() and pending.isdecimal():
                    return Snapshot(bot, mode, int(waiting), int(pending))
        except (Unavailable, ValueError, KeyError, TypeError, AttributeError):
            pass
        return Snapshot(bot)

    def processes(self) -> dict[str, tuple[str, str]]:
        return self._parse_processes(self.command("ps", "--all", "--format", "json"))

    def _parse_processes(self, raw: bytes) -> dict[str, tuple[str, str]]:
        items = {}
        for line in raw.splitlines():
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
        # A second interpreter in the live API's 320 MiB cgroup can kill it.
        # Use the existing short-lived command path on bounded deployments.
        active = (
            not (self.market or self.retained_env)
            and self.processes().get("api", ("", ""))[0] == "running"
        )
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
            timeout=100 if module == "sales_admin" else 50,
        )
        result = json.loads(raw)
        if not isinstance(result, dict) or (
            result.get("ok") is not True
            and not (
                module == "sales_admin"
                and result.get("ok") is False
                and (result.get("reasons") or result.get("products"))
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
        directory = self.retained_device or self.root.parent / "shop-phase5-device"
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
            "--no-TTY=false",
            "-v",
            f"{directory}:/run/shop-device-admin:rw",
            "api",
            "python",
            "-m",
            "app.owner_console",
            action,
        ]
        # Keep the real TTY and getpass in the owner tool. Forward only the
        # expected prompt (emitted after getpass hides input) and known result.
        from app.owner_console import PROMPTS, RESULTS

        deadline = time.monotonic() + 150
        prompt = PROMPTS.get(action)
        allowed = ("active", "inactive") if action == "status" else (action,)
        previous_tty = termios.tcgetattr(0)
        with subprocess.Popen(
            args, cwd=self.root, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL
        ) as child:
            try:
                if child.stdout is None:
                    raise Unavailable
                buf = b""
                seen = ""
                while True:
                    remaining = deadline - time.monotonic()
                    if (
                        remaining <= 0
                        or not select.select([child.stdout], [], [], remaining)[0]
                    ):
                        raise Unavailable
                    chunk = os.read(child.stdout.fileno(), 4096)
                    if not chunk:
                        break
                    buf += chunk
                    if len(buf) > 8192:
                        raise Unavailable
                    while b"\n" in buf:
                        raw, buf = buf.split(b"\n", 1)
                        line = raw.rstrip(b"\r")
                        if prompt and line == prompt.encode():
                            say(prompt, "warn", raw_tty=True)
                            prompt = None
                        for key in allowed:
                            if line == RESULTS[key].encode():
                                seen = key
                if (
                    child.wait(timeout=max(0, deadline - time.monotonic()))
                    or not seen
                    or prompt
                ):
                    raise Unavailable
            finally:
                if child.poll() is None:
                    child.kill()
                # Restore echo and input handling even if the Docker client timed out.
                termios.tcsetattr(0, termios.TCSAFLUSH, previous_tty)
        say(RESULTS[seen], "ok")

    def market_inspect(self) -> dict[str, Any]:
        self.require_owner()
        if not self.market:
            raise PermissionError
        raw = self.command(
            "exec",
            "-T",
            "market-broker",
            "python",
            "-E",
            "-s",
            "-B",
            "-m",
            "deploy.fragment_live",
            "inspect",
            timeout=110,
        )
        result = json.loads(raw)
        if not isinstance(result, dict):
            raise Unavailable
        return result

    def session(self, action: str) -> None:
        self.require_owner()
        if (
            not self.market
            or not private_terminal()
            or action
            not in (
                "login",
                "refresh",
                "check",
                "revoke",
                "inspect-user",
            )
        ):
            raise PermissionError
        self.verify_project()
        # The dedicated console handles hidden input and the local login QR.
        # No shell, credentials, user-provided arguments or captured transcript.
        previous = termios.tcgetattr(0)
        try:
            result = subprocess.run(
                [
                    *self.compose,
                    "exec",
                    "market-broker",
                    "python",
                    "-E",
                    "-s",
                    "-B",
                    "-m",
                    "deploy.fragment_live",
                    action,
                ],
                cwd=self.root,
                timeout=900,
                check=False,
                stderr=subprocess.DEVNULL,
            )
            if result.returncode:
                raise Unavailable("session")
        except (OSError, subprocess.SubprocessError):
            raise Unavailable("session") from None
        finally:
            termios.tcsetattr(0, termios.TCSAFLUSH, previous)

    def signer(self, action: str) -> None:
        self.require_owner()
        if not self.market or action not in ACTIONS:
            raise PermissionError
        if self.processes().get("market-authority", ("", ""))[0] not in (
            "",
            "created",
            "exited",
        ):
            raise Unavailable("dependents")
        unit = "starino-customer-device."

        def system(*args: str) -> None:
            run(self.root, ["/usr/bin/systemctl", *args], timeout=40)

        if action == "stop":
            system("disable", "--now", unit + "socket")
            system("stop", unit + "service")
            if Path("/run/starino-device/sign.sock").exists():
                raise Unavailable
            return
        if action == "start":
            system("enable", "--now", unit + "socket")
        system(action, unit + "service")
        for suffix in ("socket", "service"):
            system("is-active", "--quiet", unit + suffix)

    def operate(self, service: str, action: str, *, recreate: bool = False) -> None:
        self.require_owner()
        if service not in self.services or action not in ACTIONS:
            raise ValueError
        if (
            action != "stop"
            and (service in ("api", "bot") or service in retained.MARKET)
            and (self.state / "pending").exists()
        ):
            raise Unavailable("settings")
        before = self.processes()
        if service in ("postgres", "redis") and any(
            name.startswith("market-") and phase == "running"
            for name, (phase, _) in before.items()
        ):
            raise Unavailable("market")
        if action == "start" and before.get(service, ("", ""))[0] not in (
            "",
            "created",
            "exited",
        ):
            raise Unavailable("already")
        if action != "start" and before.get(service, ("", ""))[0] != "running":
            raise Unavailable("inactive")
        if action != "stop" and any(
            before.get(dep) != ("running", "healthy") for dep in NEEDS.get(service, ())
        ):
            raise Unavailable("dependencies")
        if action != "start" and any(
            service in deps
            and before.get(child, ("", ""))[0] not in ("", "exited", "created")
            for child, deps in NEEDS.items()
        ):
            raise Unavailable("dependents")
        if service in retained.MARKET and action != "stop":
            for unit in (
                "starino-market-runtime.service",
                "starino-customer-device.socket",
            ):
                run(self.root, ["/usr/bin/systemctl", "is-active", "--quiet", unit])
        if (service == "bot" or service in retained.MARKET) and action != "start":
            state = self.rpc("sales_admin", {"action": "control"})
            if state.get("mode") != "stopped" and not (
                service in retained.MARKET and state.get("mode") == "test"
            ):
                raise Unavailable("stop_sales")
            if service in retained.MARKET and (
                state.get("queued") or state.get("pending")
            ):
                raise Unavailable("pending")
        if recreate or (service in retained.MARKET and action == "start"):
            if self.retained_env and service == "panel-proxy":
                raise PermissionError
            if action != "start" or service not in (
                "api",
                "bot",
                "panel-proxy",
                *retained.MARKET,
            ):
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
        ("bot_stopped", "Bot stopped. Check Status."),
        ("telegram request failed", "Telegram result unknown. Check the order."),
        ("bot store unavailable", "Check the database and cache."),
        ("deposit status unavailable", "Deposit unknown. Check the original payment."),
        ("bot update failed", "Message failed. Check bot health."),
        ("timeout", "Timed out. Check service health."),
        ("connection refused", "Connection refused. Check dependencies."),
        ("authentication failed", "Sign-in failed. Check access."),
        ("no space left", "Disk full. Free up space."),
        ("out of memory", "Low memory. Check server load."),
    ):
        if pattern in body:
            return "Error - " + label
    if re.search(r"\b(error|exception|failed|critical|fatal|traceback|panic)\b", body):
        return "Error - Check service health."
    if level != "error" and re.search(r"\b(warning|warn|unavailable|pending)\b", body):
        return "Warning - Check queue and services."
    return "Info - Service event." if level == "all" else ""


def overview(host: Host) -> None:
    say("Status  " + datetime.now(UTC).strftime("%Y-%m-%d %H:%M UTC"), "section")
    free = shutil.disk_usage(host.root).free // (2**20)
    memory = re.search(rb"MemAvailable:\s+(\d+) kB", Path("/proc/meminfo").read_bytes())
    available = str(int(memory[1]) // 1024) if memory else "Unknown"
    say(f"Free disk {free} MiB   Free RAM {available} MiB")
    say(f"1-minute load {os.getloadavg()[0]:.2f}")
    try:
        revision = run(host.root, ["/usr/bin/git", "rev-parse", "HEAD"]).strip()
        if not re.fullmatch(b"[0-9a-f]{40}", revision):
            raise Unavailable
        say("Code version " + revision.decode()[:12])
    except Unavailable:
        say("Code version unknown.", "warn")
    for unit, title in UNITS.items():
        if (
            unit.startswith(("starino-market-", "starino-customer-"))
            and not host.market
        ):
            continue
        if host.retained_env and unit == "starino-backup.timer":
            unit = "starino-shop-backup.timer"
        try:
            run(
                host.root,
                ["/usr/bin/systemctl", "is-active", "--quiet", unit],
                timeout=5,
            )
            say(title + " - Active", "ok")
        except Unavailable:
            say(title + " - Not confirmed", "warn")
    say("For the signer and supply, use Sales & orders > Check readiness.")
    try:
        processes = host.processes()
        for svc in host.services:
            phase, health = processes.get(svc, ("", ""))
            image = (
                host.command("images", "-q", svc).strip().removeprefix(b"sha256:")
                if phase
                else b""
            )
            tag = (
                image[:12].decode()
                if re.fullmatch(b"[a-f0-9]{12,64}", image)
                else "Unknown"
            )
            state = PHASES.get(phase, "Unknown")
            check = CHECKS.get(health, "Health unknown")
            tone = (
                "danger"
                if phase == "dead" or health == "unhealthy"
                else "ok"
                if phase == "running"
                else "warn"
            )
            say(f"{SERVICES[svc]} - {state} / {check} / image {tag}", tone)
        for svc in host.services:
            if svc in retained.MARKET:
                continue
            errors = list(host.events(svc, "24h", "error"))
            if errors:
                say("Last known error " + errors[-1], "danger")
    except (Unavailable, KeyError, ValueError):
        say("Status incomplete. Check Docker and the installed project.", "warn")
