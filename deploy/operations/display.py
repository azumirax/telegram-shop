"""Terminal layout shared by the interactive console and its offline example."""

import os
import sys
import textwrap
from collections.abc import Collection
from dataclasses import dataclass

COLORS = {
    "key": "1;38;5;30",
    "title": "1",
    "section": "1;38;5;135",
    "hint": "38;5;244",
    "ok": "1;38;5;29",
    "warn": "1;38;5;136",
    "danger": "1;38;5;160",
}

MODES = {
    "stopped": "Stopped",
    "test": "Test only",
    "limited": "Real - limited",
    "public": "Real - public",
}
PHASES = {
    "running": "Running",
    "exited": "Stopped",
    "restarting": "Restarting",
    "paused": "Paused",
    "dead": "Failed",
    "created": "Created",
}
HOME = {
    "1": ("Status", "Check bot and server", "Check health"),
    "2": ("Bot & services", "Start, stop or restart", "Start or stop"),
    "3": ("Sales & orders", "Set sales mode and check orders", "Mode and queue"),
    "4": ("Logs", "View errors and live logs", "See errors"),
    "5": ("Settings", "Manage keys and access", "Keys and access"),
    "6": ("Backups", "Save, schedule or restore", "Save or restore"),
    "7": ("History", "See who changed what", "See changes"),
    "8": ("Help", "Fix common problems", "Fix problems"),
}
OWNER_ONLY = {"2", "5", "6"}
BOT = {
    "1": ("Start bot", "Use the installed image and current settings", "Use settings"),
    "2": ("Stop bot", "Finish current work and stop", "Finish work"),
    "3": ("Restart bot", "Stop and start with the same settings", "Keep settings"),
    "4": (
        "Other services",
        "Manage the API, proxy, cache and database",
        "See services",
    ),
}
PROMPT = "Choose an option > "


@dataclass(frozen=True)
class Snapshot:
    bot: str = ""
    sales: str = ""
    queued: int | None = None
    pending: int | None = None


@dataclass(frozen=True)
class Screen:
    width: int
    color: bool

    def paint(self, value: str, tone: str) -> str:
        if not self.color:
            return value
        return f"\033[{COLORS[tone]}m{value}\033[0m"

    def group(self, title: str) -> str:
        return (
            self.paint(title, "section")
            + " "
            + self.paint("-" * (self.width - len(title) - 1), "hint")
        )

    def heading(self, title: str, owner: bool) -> str:
        role = "OWNER" if owner else "OBSERVER"
        return self.paint(title, "title") + self.paint(
            role.rjust(self.width - len(title)), "section"
        )

    def key(self, number: str) -> str:
        return self.paint(f"[{number}]", "key")

    def row(
        self, number: str, title: str, hint: str, short: str, *, danger: bool = False
    ) -> str:
        left = (
            self.key(number) + " " + self.paint(title, "danger" if danger else "title")
        )
        detail = hint if self.width >= 20 + len(hint) else short
        if self.width < 20 + len(detail):
            return left + "\n    " + self.paint(detail, "hint")
        return left + " " * (16 - len(title)) + self.paint(detail, "hint")

    def summary(self, data: Snapshot) -> str:
        bot = PHASES.get(data.bot, "Unknown")
        sales = MODES.get(data.sales, "Unknown")
        known = all(
            type(n) is int and 0 <= n < 2**63 for n in (data.queued, data.pending)
        )
        queue = f"{data.queued} waiting" if known else "Unknown"
        if known and data.pending:
            queue += f", {data.pending} to check"
        values = [
            (
                "Bot",
                bot,
                "ok" if bot == "Running" else "danger" if bot == "Failed" else "warn",
            ),
            (
                "Sales",
                sales,
                "warn" if data.sales in ("test", "", "stopped") else "danger",
            ),
            ("Queue", queue, "warn" if data.pending or not known else "title"),
        ]
        lines, used = [""], 0
        for name, label, tone in values:
            parts = textwrap.wrap(label, width=self.width - len(name) - 1)
            size = len(name) + 1 + len(label)
            if used and used + size + 4 > self.width:
                lines.append("")
                used = 0
            if used:
                lines[-1] += "    "
                used += 4
            lines[-1] += self.paint(name, "hint") + " " + self.paint(parts[0], tone)
            used += size
            lines.extend(self.paint(part, tone) for part in parts[1:])
        return "\n".join(lines)

    def home(self, owner: bool, data: Snapshot) -> str:
        lines = [self.heading("STARINO / Server menu", owner), self.summary(data)]
        for key, labels in HOME.items():
            if not owner and key in OWNER_ONLY:
                continue
            if key in ("1", "5") or (key == "7" and not owner):
                lines += ["", self.group("OPERATIONS" if key == "1" else "MANAGEMENT")]
            if key == "3" and not owner:
                labels = (labels[0], "Check sales and orders", "View queue")
            lines.append(self.row(key, *labels))
        lines += ["", self.key("R") + " Refresh    " + self.key("0") + " Exit"]
        return "\n".join(lines)

    def services(self, data: Snapshot) -> str:
        lines = [
            self.heading("STARINO / Bot & services", True),
            self.summary(data),
            "",
            self.group("BOT CONTROLS"),
        ]
        for key, labels in BOT.items():
            if key == "4":
                lines += ["", self.group("DEPENDENCIES")]
            lines.append(self.row(key, *labels, danger=key in ("2", "3")))
        lines += [
            "",
            self.paint(
                textwrap.fill(
                    "Stop sales before stopping or restarting the bot.", self.width
                ),
                "warn",
            ),
            self.key("0") + " Back",
        ]
        return "\n".join(lines)


def screen() -> Screen:
    try:
        width = os.get_terminal_size(sys.stdout.fileno()).columns
    except (OSError, AttributeError):
        width = 80
    color = (
        sys.stdout.isatty()
        and "NO_COLOR" not in os.environ
        and os.getenv("TERM") != "dumb"
    )
    # Leave the last cell free on terminals that wrap at the right edge.
    return Screen(min(80, max(34, width)) - 1, color)


def say(message: str, tone: str = "", *, raw_tty: bool = False) -> None:
    view = screen()
    wrapped = "\n".join(
        textwrap.fill(line, view.width) for line in message.splitlines()
    )
    # Docker can put its controlling TTY in raw mode during hidden input.
    if raw_tty:
        wrapped = wrapped.replace("\n", "\r\n")
    print(
        view.paint(wrapped, tone) if tone else wrapped,
        end="\r\n" if raw_tty else "\n",
        flush=True,
    )


def select(options: Collection[str], *, refresh: bool = False) -> str:
    while True:
        choice = input(PROMPT).strip()
        if choice == "0" or choice in options:
            return choice
        if refresh and choice in ("R", "r"):
            return "R"
        say("Choose a key shown above.", "warn")


def choose(title: str, choices: dict[str, str]) -> str:
    view = screen()
    say(title, "section")
    sensitive = {
        "limited",
        "public",
        "restore",
        "stop",
        "restart",
        "revoke",
        "send",
        "enable",
        "disable",
        "export",
    }
    for number, (action, label) in enumerate(choices.items(), 1):
        key = str(number)
        wrapped = textwrap.fill(label, width=view.width - len(key) - 3)
        tone = "danger" if action in sensitive else "title"
        print(view.key(key), view.paint(wrapped.replace("\n", "\n    "), tone))
    print(view.key("0"), "Back")
    names = list(choices)
    choice = select([str(n) for n in range(1, len(names) + 1)])
    if choice == "0":
        raise InterruptedError
    return names[int(choice) - 1]
