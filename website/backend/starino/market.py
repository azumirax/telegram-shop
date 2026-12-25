"""به‌روزرسانی نرخ با ساعت و کارخواه تزریقی، بدون اتصال موقع راه‌اندازی."""

import sqlite3
from collections.abc import Callable
from contextlib import AbstractContextManager

import httpx

from .pricing import claim_refresh, finish_refresh

URL = "https://swapwallet.app/api/v1/market/prices"


def _read(response: httpx.Response) -> object:
    if response.status_code != 200:
        return None
    payload = response.json(parse_float=str)
    if not isinstance(payload, dict) or payload.get("status") != "OK":
        return None
    result = payload.get("result")
    return result.get("USDT/IRT") if isinstance(result, dict) else None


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
    except (httpx.HTTPError, OSError, ValueError, RecursionError):
        rate = None
    with connect() as db:
        return finish_refresh(db, claim, rate, clock())
