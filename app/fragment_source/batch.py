"""آماده‌سازی گروهی استارز و پرمیوم طبق methods/batches.py نسخه ۱۴٫۷٫۰، بدون ارسال."""

import re
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Literal
from uuid import UUID

from app.fragment_source import MAX_MESSAGES, Batch, Invoice, Product, combine_prepared
from app.fragment_source.client import UnsignedClient
from app.fragment_source.connection import Reason, Unavailable


@dataclass(frozen=True, slots=True, repr=False)
class BatchItem:
    payment: UUID
    product: Product
    recipient: str


@dataclass(frozen=True, slots=True, repr=False)
class PreparedBatch:
    """شناسه‌ها به ترتیب فاکتورها هستند. هیچ شناسه پرداختی در این لایه ساخته نمی‌شود."""

    payments: tuple[UUID, ...]
    transaction: Batch


class BatchStopped(Unavailable):
    """فقط شناسه‌های نیازمند بررسی. ممکن است ثبت قصد آخرین مورد کامل نشده باشد."""

    def __init__(self, reason: Reason, attempted: tuple[UUID, ...]):
        super().__init__(reason)
        self.attempted = attempted


def _validate(payment: UUID, product: Product) -> None:
    if (
        not isinstance(payment, UUID)
        or not payment.int
        or not isinstance(product, Product)
        or product.kind not in ("stars", "premium")
    ):
        raise Unavailable("changed")


async def prepare_batch_once(
    client: UnsignedClient,
    items: Sequence[BatchItem],
    *,
    clock: Callable[[], float] = time.time,
) -> PreparedBatch:
    """با اولین خطا متوقف می‌شود. از گروه ناقص فاکتور، گروه کوچک‌تر یا درخواست جایگزین نمی‌سازد."""
    plan = tuple(items)
    if not 1 <= len(plan) <= MAX_MESSAGES:
        raise Unavailable("changed")
    for item in plan:
        if (
            not isinstance(item, BatchItem)
            or not isinstance(item.recipient, str)
            or not re.fullmatch(r"[!-~]{1,512}", item.recipient)
        ):
            raise Unavailable("recipient")
        _validate(item.payment, item.product)
    payments = tuple(item.payment for item in plan)
    if len(set(payments)) != len(plan):
        raise Unavailable("changed")

    invoices: list[Invoice] = []
    for index, item in enumerate(plan, 1):
        try:
            invoice = await client.prepare_once(
                item.payment, item.product, recipient=item.recipient
            )
        except Unavailable as exc:
            raise BatchStopped(exc.reason, payments[:index]) from None
        invoices.append(invoice)
        try:
            combined = combine_prepared(invoices, now=int(clock()))
        except ValueError:
            raise BatchStopped("changed", payments[:index]) from None
        # هر فاکتور باقیمانده دست‌کم یک پیام نیاز دارد.
        if len(combined.messages) + len(plan) - index > MAX_MESSAGES:
            raise BatchStopped("changed", payments[:index])
    return PreparedBatch(payments, combined)


@dataclass(frozen=True, slots=True)
class PageStatus:
    state: Literal["unidentified", "pending", "page_done", "unknown"]
    reason: Reason | None = None


async def lookup_batch(
    client: UnsignedClient, payments: Mapping[UUID, Product]
) -> dict[UUID, PageStatus]:
    """فقط سابقه همان پرداخت‌ها را می‌خواند. پایان صفحه حتی برای کل گروه مجوز تسویه نیست."""
    plan = tuple(payments.items())
    if not 1 <= len(plan) <= MAX_MESSAGES:
        raise Unavailable("changed")
    for payment, product in plan:
        _validate(payment, product)
    results: dict[UUID, PageStatus] = {}
    for payment, product in plan:
        try:
            results[payment] = PageStatus(await client.lookup(payment, product))
        except Unavailable as exc:
            results[payment] = PageStatus("unknown", exc.reason)
        except PermissionError:
            raise
        except Exception:  # noqa: BLE001 - خطای مخزن و مرجع درخواست محرمانه‌اند
            results[payment] = PageStatus("unknown", "response")
    return results
