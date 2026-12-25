"""اجرای عمومی و مدیریت در فرایندهای مستقل. بدون کد تست یا فرستنده."""

import argparse
import getpass
import json
import os
import re
import secrets
from pathlib import Path

import uvicorn
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from . import archive, live
from .storage import initialize

DATA = Path("/state")
PRIVATE = Path("/private")
DIST = Path("/srv/site/dist")


def provision(folder: Path, name: str, size: int) -> bytes:
    path = folder / name
    if not path.exists():
        archive.write_once(path, secrets.token_bytes(size))
    return archive.private(path)


def configure_destination(folder: Path) -> None:
    """ورودی محرمانهٔ مالک. این مسیر دسترسی به سفارش و مجوز فعال‌سازی نمی‌دهد."""
    if not os.isatty(0) or not os.isatty(2):
        raise SystemExit("فقط از پایانهٔ خصوصی استفاده کنید.")
    number = (
        getpass.getpass("شماره کارت مقصد واقعی و تأییدشده: ")
        .translate(str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789"))
        .replace(" ", "")
        .replace("-", "")
    )
    name = " ".join(getpass.getpass("نام و نام خانوادگی صاحب کارت: ").split())
    if (
        not re.fullmatch("[0-9]{16}", number)
        or len(set(number)) == 1
        or sum(sum(map(int, str(int(n) * (2 - i % 2)))) for i, n in enumerate(number))
        % 10
    ):
        raise SystemExit("شماره معتبر نیست.")
    if (
        not 3 <= len(name) <= 100
        or len(name.split()) < 2
        or not all(c.isalpha() or c in " \u200c-" for c in name)
    ):
        raise SystemExit("نام و نام خانوادگی را کامل وارد کنید.")
    key = provision(folder, "destination-key", 32)
    nonce = secrets.token_bytes(12)
    version = secrets.token_hex(16)
    raw = json.dumps({"number": number, "holder": name}).encode()
    encrypted = AESGCM(key).encrypt(nonce, raw, version.encode())
    archive.write_once(folder / ("destination-" + version), nonce + encrypted)
    temporary = folder / ("pending-" + version)
    archive.write_once(temporary, version.encode())
    temporary.replace(folder / "destination-current")
    print("نسخه مقصد در تنظیمات خصوصی ثبت شد. پرداخت همچنان غیرفعال است.")


def configure_contact(folder: Path) -> None:
    if not os.isatty(0) or not os.isatty(2):
        raise SystemExit("فقط از پایانهٔ خصوصی استفاده کنید.")
    contact = getpass.getpass("شماره مجاز برای نمایش عمومی در صفحه تماس: ").strip()
    if not re.fullmatch(r"(?:0|\+98)[1-9][0-9]{9}", contact):
        raise SystemExit("شماره معتبر نیست.")
    temp = folder / ("contact-" + secrets.token_hex(8))
    archive.write_once(temp, contact.encode())
    temp.replace(folder / "phone")


def main() -> None:
    os.umask(0o077)
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "service", choices=["initialize", "web", "console", "contact", "destination"]
    )
    mode = parser.parse_args().service
    path = DATA / "store.sqlite"
    if mode == "initialize":
        if path.exists() and not (DATA / "identity").exists():
            raise SystemExit("کلید پایگاه موجود پیدا نشد.")
        initialize(path, provision(DATA, "identity", 32), live.now())
        for role in ("owner", "reviewer"):
            if not (PRIVATE / role).exists():
                archive.write_once(PRIVATE / role, secrets.token_urlsafe(40).encode())
        return
    if mode == "destination":
        configure_destination(PRIVATE)
        return
    if mode == "contact":
        configure_contact(DATA)
        return
    if not path.is_file():
        raise SystemExit("پایگاه سایت هنوز آماده نیست.")
    if mode == "console":
        access = {
            role: (PRIVATE / role).read_text().strip() for role in ("owner", "reviewer")
        }
        app = live.console(path, DIST, access)
    else:
        app = live.storefront(path, DIST, contact=DATA / "phone")
    uvicorn.run(
        app,
        host="0.0.0.0",
        port=8080,
        access_log=False,
        proxy_headers=False,
        limit_concurrency=24,
        timeout_keep_alive=5,
        server_header=False,
    )


if __name__ == "__main__":
    main()
