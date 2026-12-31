"""آزمون مجزای مخزن بازبینی روی PostgreSQL خالی با پاسخ ساختگی و بدون شبکه بیرونی."""

import asyncio
import json
import secrets
import time
from collections.abc import Mapping
from dataclasses import replace
from unittest.mock import Mock
from uuid import uuid4

from pydantic import SecretStr
from sqlalchemy import text

from app.config import Settings
from app.fragment_intents import Intents
from app.fragment_review import ReviewOrders, ReviewResult, _payment
from app.fragment_source import Invoice, Product
from app.fragment_source.client import Payer
from app.fragment_source.connection import Connection, Unavailable
from app.fragment_source.inspection import FeeEstimate
from app.fragment_source.service import Service
from app.fragment_source.session import Identity, ServerSession
from app.private_data import PrivateData
from app.shop import Shop

OWNER = 7970020
ACCOUNT = Identity(7970021, Payer("0:" + "ac" * 32, "af" * 32, "YQ=="))
DEST = "0:" + "fa" * 32


async def exercise(shop: Shop) -> None:
    async with shop.engine.begin() as db:
        if await db.scalar(
            text("""
            SELECT EXISTS(SELECT FROM shop.customers)
                OR EXISTS(SELECT FROM shop.fragment_policy)
                OR EXISTS(SELECT FROM shop.fragment_audit)
        """)
        ):
            raise PermissionError
        await db.execute(
            text("INSERT INTO shop.customers(user_id) VALUES (:owner)"),
            {"owner": OWNER},
        )

    key = SecretStr(secrets.token_hex(32))
    refs: list[str] = []

    async def call(
        page: str, method: str, fields: Mapping[str, str | int]
    ) -> tuple[int, bytes]:
        payload: dict[str, object]
        if method.startswith("search"):
            payload = {
                "found": {
                    "recipient": "demo",
                    "telegram_id": ACCOUNT.telegram_id,
                    "myself": True,
                }
            }
        elif method.startswith("init"):
            refs.append(uuid4().hex)
            if (
                fields.get("months") == 12
                and len(refs) == 4
                or (fields.get("months") == 6 and len(refs) > 4)
            ):
                raise OSError
            payload = {"amount": "0.000001", "req_id": refs[-1]}
        elif method.startswith("get"):
            assert fields["id"] == refs[-1]
            payload = {
                "req_id": refs[-1],
                "transaction": {
                    "network": "-239",
                    "from": ACCOUNT.payer.address,
                    "validUntil": int(time.time()) + 120,
                    "messages": [
                        {"address": DEST, "amount": "1000", "payload": "AQ=="}
                    ],
                },
            }
        elif "id" in fields:
            assert fields["id"] in refs
            payload = {"mode": "new", "need_update": True, "id": fields["id"]}
        else:
            payload = {"ok": True}
        return 200, json.dumps(payload).encode()

    def start(identity: Identity = ACCOUNT) -> ReviewOrders:
        session = Mock(spec=ServerSession)
        session.identity = identity
        session.payer = identity.payer
        session.connection = Connection(
            timeout=5, spacing=0.001, rate_floor=1, on_stop=lambda state: None
        )
        session.connection.authorize(expires_at=int(time.time()) + 120)
        session.call = call
        intents = Intents(shop, PrivateData(key), OWNER)
        return ReviewOrders(Service(session, intents), intents, identity)

    async def estimate(invoice: Invoice, digest: bytes) -> FeeEstimate:
        now = int(time.time())
        assert invoice.req_id in refs and invoice.fee_nanoton == 0
        return FeeEstimate(digest, 25, now, now + 30)

    async def run(orders: ReviewOrders, product: Product) -> ReviewResult:
        return await orders.review(
            product,
            price=1000,
            fee_limit=50,
            total_limit=1050,
            allowed_destinations=(DEST,),
            estimator=lambda quote: estimate,
        )

    items = [Product("stars", "demo_self", 50)]
    items.extend(Product("premium", "demo_self", months) for months in (3, 6, 12))
    orders = start()
    try:
        await orders.saved_products()
    except Unavailable as missing:
        assert missing.reason == "changed"
    else:
        raise AssertionError
    assert await orders.lookup(items[0]) == "new"
    pair = await asyncio.gather(run(orders, items[0]), run(orders, items[0]))
    statuses = [result.status for result in pair]
    assert statuses.count("reviewed") == 1
    # در فاصله ثبت قصد و دریافت مرجع هنوز استعلام بیرونی مجاز نیست.
    assert set(statuses) & {"pending", "unidentified"}
    for item in items[1:3]:
        result = await run(orders, item)
        assert result.summary()["estimated_total_nanoton"] == 1025
        assert result.trial_toman is None
    try:
        await run(orders, items[3])
    except Unavailable as exc:
        assert exc.reason == "offline"
    else:
        raise AssertionError

    restored = start()
    assert await restored.saved_products() == tuple(items)
    for item in items:
        expected = "unidentified" if item == items[3] else "pending"
        assert (await run(restored, item)).status == expected
    try:
        await start(replace(ACCOUNT, telegram_id=OWNER)).lookup(items[0])
    except Unavailable as mismatch:
        assert mismatch.reason == "changed"
    else:
        raise AssertionError
    assert len(refs) == 4
    async with shop.engine.connect() as db:
        row = (
            await db.execute(
                text("""
            SELECT (SELECT count(*) FROM shop.fragment_intents WHERE phase='requested'),
                   (SELECT count(*) FROM shop.fragment_intents WHERE phase='identified'),
                   (SELECT count(*) FROM shop.fragment_audit WHERE reason='review_identity'),
                   (SELECT count(*) FROM shop.orders)
        """)
            )
        ).one()
        assert tuple(row) == (4, 3, 1, 0)
    print(
        "چهار قصد، سه مرجع، یک پاسخ گم‌شده و صفر سفارش مالی. بازیابی و رد حساب دیگر تایید شد."
    )

    def second(identity: Identity = ACCOUNT) -> ReviewOrders:
        return replace(start(identity), second_round=True)

    other_wallet = replace(ACCOUNT.payer, address="0:" + "bd" * 32)
    for candidate in (
        second(),
        start(replace(ACCOUNT, telegram_id=OWNER)),
        start(replace(ACCOUNT, payer=other_wallet)),
    ):
        try:
            await candidate.saved_products()
        except Unavailable as blocked:
            assert blocked.reason == "changed"
        else:
            raise AssertionError
    for identity, product, reason in (
        (ACCOUNT, items[3], "unknown"),
        (ACCOUNT, replace(items[0], target="other_demo"), "changed"),
        (replace(ACCOUNT, telegram_id=OWNER), items[0], "changed"),
        (replace(ACCOUNT, payer=other_wallet), items[0], "changed"),
    ):
        try:
            await run(second(identity), product)
        except Unavailable as exc:
            assert exc.reason == reason
        else:
            raise AssertionError
    assert len(refs) == 4
    # رسیدن دیرهنگام همان مرجع ساختگی را فقط در این پایگاه موقت بازسازی می‌کنیم.
    await restored.intents.remember(_payment(items[3]), refs[3])
    for item in items:
        assert await second().lookup(item) == "new"
    pair = await asyncio.gather(run(second(), items[0]), run(second(), items[0]))
    statuses = [result.status for result in pair]
    assert statuses.count("reviewed") == 1
    assert set(statuses) & {"pending", "unidentified"}
    assert (await run(second(), items[1])).status == "reviewed"
    try:
        await run(second(), items[2])
    except Unavailable as exc:
        assert exc.reason == "offline"
    else:
        raise AssertionError
    assert (await run(second(), items[3])).status == "reviewed"
    assert (
        await second().saved_products()
        == await start().saved_products()
        == tuple(items)
    )
    for index, item in enumerate(items):
        expected = "unidentified" if index == 2 else "pending"
        assert await second().lookup(item) == expected
        assert (await run(second(), item)).status == expected
        assert await start().lookup(item) == "pending"
        assert await restored.intents.prior(_payment(item), item) == refs[index]
        saved = await restored.intents.prior(_payment(item, second_round=True), item)
        assert saved == (None if index == 2 else refs[index + 4])
    assert len(refs) == 8
    async with shop.engine.connect() as db:
        row = (
            await db.execute(
                text("""
            SELECT count(DISTINCT payment_id), count(*) FILTER (WHERE phase='requested'),
                   count(DISTINCT reference),
                   (SELECT count(*) FROM shop.fragment_audit WHERE reason='review_identity'),
                   (SELECT count(*) FROM shop.orders)
            FROM shop.fragment_intents
            """)
            )
        ).one()
        assert tuple(row) == (8, 8, 7, 1, 0)
    print("دو دور مستقل، هشت قصد، هفت مرجع، یک پاسخ نامعلوم، یک هویت و صفر سفارش مالی.")

    def premium(identity: Identity = ACCOUNT) -> ReviewOrders:
        return replace(start(identity), premium_once=True)

    try:
        await premium().saved_products()
    except Unavailable as unresolved:
        assert unresolved.reason == "unknown"
    else:
        raise AssertionError
    await restored.intents.remember(_payment(items[2], second_round=True), refs[6])
    for candidate, item in (
        (premium(replace(ACCOUNT, telegram_id=OWNER)), items[1]),
        (premium(replace(ACCOUNT, payer=other_wallet)), items[1]),
        (premium(), replace(items[1], target="other_demo")),
        (premium(), items[2]),
    ):
        try:
            await run(candidate, item)
        except Unavailable as rejected:
            assert rejected.reason == "changed"
        else:
            raise AssertionError
    assert len(refs) == 8
    assert await premium().saved_products() == (items[1],)
    pair = await asyncio.gather(run(premium(), items[1]), run(premium(), items[1]))
    statuses = [result.status for result in pair]
    assert statuses.count("reviewed") == 1
    assert set(statuses) & {"pending", "unidentified"}
    assert (await run(premium(), items[1])).status == "pending"
    assert len(refs) == 9
    for index, item in enumerate(items):
        assert await restored.intents.prior(_payment(item), item) == refs[index]
        assert (
            await restored.intents.prior(_payment(item, second_round=True), item)
            == refs[index + 4]
        )
    async with shop.engine.connect() as db:
        row = (
            await db.execute(
                text("""
            SELECT count(*), count(DISTINCT payment_id), count(DISTINCT reference),
                   (SELECT count(*) FROM shop.orders), (SELECT count(*) FROM shop.fragment_sales)
            FROM shop.fragment_intents
        """)
            )
        ).one()
        assert tuple(row) == (18, 9, 9, 0, 0)
    print("سه‌ماهه تک‌باره، رقابت، بازیابی و حفظ هر هشت مرجع قبلی تایید شد.")


async def main() -> None:
    settings = Settings()
    if settings.environment != "test":
        raise PermissionError
    engine = settings.engine()
    try:
        await exercise(Shop(engine, OWNER, None, "مالک", "همکار", trial_owner_id=OWNER))
    finally:
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
