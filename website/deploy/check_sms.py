"""استعلام دستی قالب وب در پایانهٔ خصوصی لینوکس، بدون ارسال یا تغییر تنظیمات."""

import getpass
import http.client
import json
import re
import signal
import ssl
import sys
import warnings
from types import FrameType
from typing import Any

_TEXT = "کد تایید استارینو: #CODE#"
_MAX_BYTES = 1024 * 1024
type Fields = dict[str, Any]


def _fields(pairs: list[tuple[str, object]]) -> Fields:
    fields = {name.lower(): value for name, value in pairs}
    if len(fields) != len(pairs):
        raise ValueError
    return fields


def _deadline(signum: int, frame: FrameType | None) -> None:
    raise TimeoutError


def _page(key: str, number: int) -> Fields:
    # اتصال مستقیم با کنترل نام میزبان و اعتبار گواهی، بدون دنبال کردن تغییرمسیر.
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.load_default_certs()
    connection = http.client.HTTPSConnection("api.sms.ir", timeout=5, context=context)
    try:
        connection.request(
            "GET",
            f"/v1/templates?PageNumber={number}&PageSize=100",
            headers={
                "X-API-KEY": key,
                "Accept": "application/json",
                "Content-Type": "application/json",
            },
        )
        response = connection.getresponse()
        if response.status in (401, 403):
            raise PermissionError
        if response.status == 429:
            raise RateLimited
        if response.status != 200:
            raise http.client.HTTPException
        expected = response.length
        if expected is not None and not 0 < expected <= _MAX_BYTES:
            raise ValueError
        raw = response.read(_MAX_BYTES + 1)
        if len(raw) > _MAX_BYTES or (expected is not None and len(raw) != expected):
            raise ValueError
        data = json.loads(raw, object_pairs_hook=_fields)
        if (
            not isinstance(data, dict)
            or type(data.get("status")) is not int
            or data["status"] != 1
        ):
            raise ValueError
        return data
    finally:
        connection.close()


class RateLimited(Exception):
    pass


def _code(params: object) -> bool:
    if isinstance(params, str):
        params = params.split(",")
    if not isinstance(params, list) or len(params) != 1:
        return False
    name = params[0]
    if isinstance(name, dict):
        name = name.get("name")
    return isinstance(name, str) and name.strip() in ("CODE", "#CODE#")


def _review(row: Fields) -> list[str]:
    issues: list[str] = []
    status = row.get("status")
    if type(status) is not int or status not in (1, 2, 3):
        issues.append("وضعیت تأیید قالب مشخص نیست.")
    elif status == 1:
        issues.append("قالب در صف بررسی است. درخواست تکراری ثبت نکنید.")
    elif status == 3:
        issues.append("قالب رد شده است. علت را در پنل پیامک بررسی کنید.")
    if type(row.get("type")) is not int or row["type"] != 1:
        issues.append("نوع قالب برای کد یک‌بارمصرف تأیید نشد.")
    bodies = [row[k] for k in ("body", "text", "templatetext") if k in row]
    if not bodies:
        issues.append(
            "متن در پاسخ موجود نیست. متن دقیق قالب را در پنل پیامک تطبیق دهید."
        )
    elif any(body != _TEXT for body in bodies):
        issues.append("متن قالب با متن مصوب یکسان نیست.")
    # در نبود فهرست پارامترها، متن دقیق مصوب خودش یک پارامتر CODE دارد.
    params = [row[k] for k in ("parameters", "parameternames") if k in row]
    if any(not _code(item) for item in params) or (not params and _TEXT not in bodies):
        issues.append("پارامتر یکتای CODE تأیید نشد.")
    sites = [
        row[k]
        for k in (
            "website",
            "websiteurl",
            "websiteaddress",
            "site",
            "siteurl",
            "siteaddress",
            "url",
        )
        if k in row
    ]
    if not sites:
        issues.append(
            "فیلد جداگانهٔ نشانی سایت در پاسخ نیست. آن را در پنل همان قالب بررسی کنید."
        )
    elif any(
        url not in ("https://starino.top", "https://starino.top/") for url in sites
    ):
        issues.append("نشانی جداگانهٔ سایت با دامنهٔ مصوب تطبیق ندارد.")
    if type(status) is int and status == 2 and issues:
        issues.insert(
            0, "سرویس‌دهنده قالب را تأیید کرده است. تطبیق کامل هنوز انجام نشده است."
        )
    return issues


def _check(key: str, selected: int) -> list[str]:
    seen: set[int] = set()
    result = [
        "شناسهٔ منتخب پیدا نشد. پیش از هر درخواست تازه، صف بررسی را در پنل پیامک ببینید."
    ]
    for page in range(1, 101):
        root = _page(key, page)
        data = root.get("data")
        meta = data if isinstance(data, dict) else root
        items = (
            data if isinstance(data, list) else meta.get("templates", meta.get("items"))
        )
        if not isinstance(items, list) or len(items) > 100:
            raise ValueError
        for row in items:
            if not isinstance(row, dict):
                raise TypeError
            identifier = row.get("id", row.get("templateid"))
            if (
                type(identifier) is not int
                or not 0 < identifier < 2**31
                or ("templateid" in row and row["templateid"] != identifier)
                or identifier in seen
            ):
                raise ValueError
            seen.add(identifier)
            if identifier == selected:
                result = _review(row)
        total = meta.get("totalcount", root.get("totalcount"))
        pages = meta.get("totalpages", meta.get("pagecount", root.get("totalpages")))
        if total is not None and (type(total) is not int or total < len(seen)):
            raise ValueError
        if pages is not None and (type(pages) is not int or pages < page):
            raise ValueError
        if (
            total is not None
            and pages is not None
            and (total == len(seen)) != (page == pages)
        ):
            raise ValueError
        if total == len(seen) or page == pages:
            return result
        if total is None and pages is None and len(items) < 100:
            return result
        if not items:
            raise ValueError
    raise ValueError


def main() -> int:
    if len(sys.argv) != 1 or not all(
        s.isatty() for s in (sys.stdin, sys.stdout, sys.stderr)
    ):
        print("فقط از پایانهٔ خصوصی و بدون آرگومان استفاده کنید.")
        return 2
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", getpass.GetPassWarning)
            key = getpass.getpass("کلید خصوصی پیامک وب را وارد کنید ")
            template = getpass.getpass("شناسهٔ قالب منتخب وب را وارد کنید ")
        if (
            not re.fullmatch(r"[!-~]{1,1024}", key)
            or not re.fullmatch(r"[1-9][0-9]{0,9}", template)
            or int(template) >= 2**31
        ):
            print("قالب ورودی کلید یا شناسه معتبر نیست.")
            return 2
        previous = signal.signal(signal.SIGALRM, _deadline)
        try:
            signal.alarm(10)
            issues = _check(key, int(template))
        finally:
            signal.alarm(0)
            signal.signal(signal.SIGALRM, previous)
    except (getpass.GetPassWarning, EOFError, KeyboardInterrupt):
        print("ورود امن کامل نشد یا بررسی لغو شد.")
    except PermissionError:
        print("دسترسی به فهرست قالب‌ها برقرار نشد. مجوز کلید وب را بررسی کنید.")
    except RateLimited:
        print("سقف استعلام پر شده است. پس از رفع محدودیت بررسی کنید.")
    except (OSError, http.client.HTTPException):
        print("ارتباط امن و کامل با سرویس پیامک برقرار نشد.")
    except (TypeError, ValueError, RecursionError):
        print("پاسخ فهرست قالب‌ها ناقص یا نامعتبر است.")
    else:
        if issues:
            print(*issues, sep="\n")
            return 1
        print(
            "قالب منتخب تأیید شده و نوع، متن، پارامتر و نشانی سایت مطابق‌اند. پیامکی ارسال نشد و ورود فعال نشد."
        )
        return 0
    print("وضعیت نامشخص است. درخواست تکراری ثبت نکنید.")
    return 2


if __name__ == "__main__":
    sys.exit(main())
