"""دریافت نرخ عمومی در کارگر جدا، بیرون از تراکنش قیمت."""

import logging
import sqlite3
import threading
import time
from collections.abc import Callable
from contextlib import AbstractContextManager
from functools import partial
from pathlib import Path

import httpx

from .pricing import claim_refresh, finish_refresh, refresh_delay, settings
from .storage import transaction

URL = "https://swapwallet.app/api/v1/market/prices"
_MAX_BYTES = 1024 * 1024
_LOG = logging.getLogger(__name__)


def _fields(pairs: list[tuple[str, object]]) -> dict[str, object]:
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("پاسخ نرخ شامل فیلد تکراری است.")
    return fields


def _read(response: httpx.Response) -> object:
    if response.status_code != 200 or len(response.content) > _MAX_BYTES:
        return None
    payload = response.json(parse_float=str, object_pairs_hook=_fields)
    if not isinstance(payload, dict) or payload.get("status") != "OK":
        return None
    result = payload.get("result")
    return result.get("USDT/IRT") if isinstance(result, dict) else None


def _fetch(stop: threading.Event, url: str) -> httpx.Response:
    if url != URL or stop.is_set():
        raise ValueError("درخواست نرخ متوقف شد.")
    deadline = time.monotonic() + 10
    with httpx.stream(
        "GET",
        URL,
        headers={
            "Accept": "application/json",
            "Accept-Encoding": "identity",
            "Cache-Control": "no-cache",
        },
        timeout=httpx.Timeout(4, connect=4, write=2, pool=1),
        follow_redirects=False,
        verify=True,
    ) as response:
        if response.status_code != 200:
            raise ValueError("پاسخ موفق دریافت نشد.")
        # حد اندازه پیش از هرگونه بازکردن فشرده‌سازی اعمال می‌شود.
        if response.headers.get("content-encoding", "identity").lower() != "identity":
            raise ValueError("کدگذاری پاسخ نرخ مجاز نیست.")
        size = response.headers.get("content-length")
        if size is not None and not 0 < int(size) <= _MAX_BYTES:
            raise ValueError("اندازه پاسخ نرخ معتبر نیست.")
        body = bytearray()
        for chunk in response.iter_raw():
            if (
                stop.is_set()
                or time.monotonic() > deadline
                or len(body) + len(chunk) > _MAX_BYTES
            ):
                raise ValueError("دریافت نرخ ناتمام ماند.")
            body.extend(chunk)
        return httpx.Response(200, content=bytes(body))


def poll(
    connect: Callable[[], AbstractContextManager[sqlite3.Connection]],
    get: Callable[[str], httpx.Response],
    clock: Callable[[], int],
) -> bool:
    with connect() as db:
        claim = claim_refresh(db, clock())
    if claim is None:
        return False
    try:
        rate = _read(get(URL))
    except (httpx.HTTPError, httpx.InvalidURL, OSError, ValueError, RecursionError):
        rate = None
    with connect() as db:
        return finish_refresh(db, claim, rate, clock())


def _seconds() -> int:
    return int(time.time())


def worker(path: Path, stop: threading.Event) -> None:
    """هنگام تغییر تنظیمات، حداکثر پس از پنج ثانیه زمان‌بندی را بازخوانی کن."""
    while not stop.is_set():
        try:
            with transaction(path, write=False) as db:
                delay = refresh_delay(settings(db), _seconds())
            if delay == 0:
                poll(partial(transaction, path), partial(_fetch, stop), _seconds)
                delay = 1
        except sqlite3.OperationalError:
            _LOG.warning("دسترسی به پایگاه قیمت موقتاً ممکن نیست.")
            delay = 5
        stop.wait(5 if delay is None else min(delay, 5))
