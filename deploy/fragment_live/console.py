"""فقط ترمینال محلی با سطح دسترسی کاربر سرویس. هیچ درگاه TCP باز نمی‌شود."""

import asyncio
import getpass
import json
import os
import shutil
from pathlib import Path

import qrcode

from app.fragment_source.connection import Unavailable
from deploy.fragment_live import PREMIUM_REVIEW

SOCKET = Path("/state/control.sock")
_MAX_ANSWER = 179


class Console:
    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        self.reader = reader
        self.writer = writer

    async def send(self, value: str, kind: str = "status") -> None:
        self.writer.write(json.dumps([kind, value]).encode() + b"\n")
        await self.writer.drain()

    async def ask(self, label: str) -> str:
        await self.send(label, "ask")
        async with asyncio.timeout(120):
            data = await self.reader.readline()
        if not data.endswith(b"\n") or len(data) > _MAX_ANSWER + 1:
            raise Unavailable("session")
        return data.decode().strip()

    async def qr(self, link: str) -> None:
        await self.send(link, "qr")
        if await self.reader.readline() != b"displayed\n":
            raise Unavailable("session")


def _display(link: str) -> None:
    code = qrcode.QRCode(border=4, error_correction=qrcode.constants.ERROR_CORRECT_L)
    code.add_data(link)
    code.make(fit=True)
    columns, lines = shutil.get_terminal_size()
    size = code.modules_count + 8
    if columns <= size or lines < size // 2 + 6:
        raise ValueError("terminal")
    print("\033[2J\033[H", end="")
    print(
        "فقط تایید ورود Fragment در تلگرام"
        if link.startswith("https://t.me/")
        else "فقط اتصال کیف و اثبات ورود برای fragment.com"
    )
    print("\033[30;107m", end="")
    code.print_ascii(invert=False)
    print("\033[0m", flush=True)


async def client(action: str) -> int:
    if not all(os.isatty(fd) for fd in (0, 1, 2)) or os.tcgetpgrp(0) != os.getpgrp():
        raise PermissionError
    reader, writer = await asyncio.open_unix_connection(SOCKET)
    try:
        writer.write(action.encode() + b"\n")
        await writer.drain()
        while line := await reader.readline():
            kind, value = json.loads(line)
            if action == PREMIUM_REVIEW and kind in ("ask", "qr"):
                return 1
            if kind == "ask":
                while True:
                    answer = (
                        await asyncio.to_thread(getpass.getpass, value + " > ")
                    ).encode()
                    if (
                        action not in ("review", "review2", "lookup", "lookup2")
                        or len(answer) <= _MAX_ANSWER
                    ):
                        break
                    print("Input too long. Please try again.", flush=True)
                writer.write(answer + b"\n")
                await writer.drain()
            elif kind == "qr":
                try:
                    _display(value)
                except ValueError:
                    print("پنجره ترمینال را به حداقل ۱۲۰ ستون و ۶۵ سطر برسانید.")
                    return 1
                writer.write(b"displayed\n")
                await writer.drain()
            else:
                print("\033[2J\033[H" if kind == "clear" else "", value, flush=True)
                if kind in ("ok", "failed"):
                    return int(kind == "failed")
        return 1
    finally:
        writer.close()
        await writer.wait_closed()
