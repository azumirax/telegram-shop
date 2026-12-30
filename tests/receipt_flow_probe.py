"""Isolated PostgreSQL/Redis. Exercise both entry points with only Telegram simulated."""

import asyncio
from base64 import b64decode
from datetime import UTC, datetime
from itertools import count
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

from aiogram import Bot
from aiogram.types import CallbackQuery, Chat, Message, PhotoSize, Update, User
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr
from redis.asyncio import Redis
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from app.access import Permission
from app.auth import Account, Auth
from app.bot import Worker
from app.bot.dialog import Dialog
from app.bot.payment_views import money
from app.config import Settings
from app.main import app
from app.notifications import process
from app.passwords import hash_password
from app.private_data import PrivateData
from app.receipt_delivery import process_receipt, sync_one
from app.shop import Shop

_OWNER, _REVIEWER, _BUYER = 81001, 81002, 81003
_ORIGIN = "https://shop.example"
_KEY = SecretStr("23" * 32)  # Same disposable card history as card_probe.
_AMOUNT = 50_000
_CARD = "/api/rules?section=card"
# Two distinct, decodable 1x1 JPEGs. No personal images or bank receipts.
_PREFIX = (
    "/9j/4AAQSkZJRgABAQAAAQABAAD/2wBDAAgGBgcGBQgHBwcJCQgKDBQNDAsLDBkSEw8UHRofHh0a"
    "HBwgJC4nICIsIxwcKDcpLDAxNDQ0Hyc5PTgyPC4zNDL/wAALCAABAAEBAREA/8QAFAABAAAAAAAA"
)
_WHITE = b64decode(
    _PREFIX + "AAAAAAAAAAAAB//EABQQAQAAAAAAAAAAAAAAAAAAAAD/2gAIAQEAAD8Af3//2Q=="
)
_BLACK = b64decode(
    _PREFIX + "AAAAAAAAAAAACP/EABQQAQAAAAAAAAAAAAAAAAAAAAD/2gAIAQEAAD8AP7//2Q=="
)


class Telegram:
    """Replay only callbacks actually offered to the corresponding actor."""

    def __init__(self, shop: Shop, cache: Redis):
        self.worker = Worker(shop, cache, _ORIGIN, data_key=_KEY)
        self.bot = AsyncMock(spec=Bot)
        self.bot.id = uuid4().int % 10**12
        self.ids = count(1000)
        self.copies: dict[int, int] = {}
        self.controls: dict[int, dict[str, str]] = {}
        self.pages: dict[int, str] = {}
        self.bot.send_message.side_effect = self.sent
        self.bot.send_rich_message.side_effect = self.sent
        self.bot.send_photo.side_effect = self.sent
        self.bot.edit_message_caption.side_effect = self.edited
        self.bot.edit_message_text.side_effect = self.page
        self.bot.edit_message_reply_markup.side_effect = self.page

    def sent(self, *args: Any, **kw: Any) -> SimpleNamespace:
        mid = next(self.ids)
        if "photo" in kw:
            assert kw["protect_content"] is True
            self.copies[kw["chat_id"]] = mid
            self.edited(message_id=mid, reply_markup=kw["reply_markup"])
        else:
            self.page(*args, message_id=mid, **kw)
        return SimpleNamespace(message_id=mid)

    def page(self, *args: Any, message_id: int, **kw: Any) -> None:
        self.pages[message_id] = str((args, kw))

    def edited(self, *, message_id: int, reply_markup: Any, **kw: Any) -> None:
        self.controls[message_id] = {
            b.callback_data.split(":")[-1]: b.callback_data
            for row in (reply_markup.inline_keyboard if reply_markup else [])
            for b in row
        }

    async def dialog(self, actor: int) -> Dialog:
        data = await self.worker.cache.get(f"tg:{self.bot.id}:chat:{actor}")
        assert data
        return Dialog.model_validate_json(data)

    @staticmethod
    def user(actor: int) -> User:
        return User(id=actor, first_name="آزمایش", is_bot=False)

    async def say(self, actor: int, *items: str | bytes) -> None:
        for item in items:
            mid = next(self.ids)
            photo = None
            if isinstance(item, bytes):
                file_id = f"test_{mid}"
                photo = [
                    PhotoSize(
                        file_id=file_id, file_unique_id=file_id, width=1, height=1
                    )
                ]
                self.bot.get_file.return_value = SimpleNamespace(
                    file_unique_id=file_id,
                    file_size=len(item),
                    file_path="photos/sample.jpg",
                )
                self.bot.download_file.side_effect = (
                    lambda path, destination, timeout, body=item: destination.write(
                        body
                    )
                )
            msg = Message(
                chat=Chat(id=actor, type="private"),
                date=datetime.now(UTC),
                message_id=mid,
                from_user=self.user(actor),
                text=item if isinstance(item, str) else None,
                photo=photo,
            )
            await self.worker.handle(msg, self.bot, Update(update_id=mid, message=msg))

    async def click(
        self, actor: int, action: str, *, photo: bool = False, twice: bool = False
    ) -> None:
        if photo:
            mid = self.copies[actor]
            data = self.controls[mid][action]
        else:
            d = await self.dialog(actor)
            assert action in d.issued, (d.page, action, d.issued)
            mid, data = d.active, f"{d.nonce}:{action}"
            assert data in self.pages[mid]

        async def tap() -> None:
            serial = next(self.ids)
            cb = CallbackQuery(
                id=str(serial),
                chat_instance="test",
                from_user=self.user(actor),
                data=data,
                message=Message(
                    message_id=mid,
                    date=datetime.now(UTC),
                    chat=Chat(id=actor, type="private"),
                ),
            )
            await self.worker.handle(
                cb, self.bot, Update(update_id=serial, callback_query=cb)
            )

        if twice:
            await asyncio.gather(tap(), tap())
        else:
            await tap()

    async def queue(self, actor: int, key: UUID) -> None:
        app_state = (await self.worker.shop.snapshot()).appearance
        await self.say(actor, app_state.buttons["manage"].label)
        if actor == _REVIEWER:
            assert "manual_credit" not in (await self.dialog(actor)).issued
        await self.click(actor, "receipt_queue")
        action = "q." + key.hex
        while action not in (await self.dialog(actor)).issued:
            await self.click(actor, "f_next")
        await self.click(actor, action)

    async def invoice(self) -> UUID:
        app_state = (await self.worker.shop.snapshot()).appearance
        await self.say(_BUYER, app_state.buttons["topup"].label)
        await self.click(_BUYER, "card")
        await self.say(_BUYER, str(_AMOUNT))
        await self.click(_BUYER, "get_card")
        d = await self.dialog(_BUYER)
        assert d.deposit and "unpaid" in d.issued
        return d.deposit

    async def manual(self, transfer: str) -> UUID:
        app_state = (await self.worker.shop.snapshot()).appearance
        await self.say(_OWNER, app_state.buttons["manage"].label)
        await self.click(_OWNER, "manual_credit")
        await self.say(_OWNER, str(_BUYER), "10000", transfer, "synthetic statement")
        key = (await self.dialog(_OWNER)).finance_id
        assert key
        await self.click(_OWNER, "f_match", twice=True)
        return key


async def login(client: AsyncClient, name: str, password: str) -> None:
    client.headers["origin"] = _ORIGIN
    resp = await client.post(
        "/api/login", json={"username": name, "password": password}
    )
    assert resp.status_code == 200
    client.headers["x-csrf-token"] = resp.json()["csrf"]


async def exercise(engine: AsyncEngine) -> None:
    config = Settings()
    assert config.environment == "test" and not config.production_allowed
    async with engine.begin() as db:
        await db.execute(
            text("UPDATE shop.sales_control SET mode='public',revision=revision+1")
        )
    shop = Shop(
        engine, _OWNER, _REVIEWER, "مالک", "بررسی‌کننده", production_allowed=True
    )
    password = uuid4().hex
    digest = hash_password(password)
    accounts = (
        Account(_OWNER, "owner", digest),
        Account(_REVIEWER, "reviewer", digest),
    )
    async with engine.begin() as db:
        await db.execute(
            text("""
            INSERT INTO shop.customers(user_id,phone_digest,phone_encrypted,phone_suffix,verified_at)
            VALUES (:uid,:digest,:encrypted,'1003',clock_timestamp())
        """),
            {
                "uid": _BUYER,
                "digest": _BUYER.to_bytes(32),
                "encrypted": PrivateData(_KEY).encrypt(
                    "09000001003", purpose="phone", user_id=_BUYER
                ),
            },
        )
    transport = ASGITransport(app=app)
    async with (
        Redis(
            host="redis", password=config.redis_password.get_secret_value(), db=12
        ) as cache,
        AsyncClient(transport=transport, base_url=_ORIGIN) as owner,
        AsyncClient(transport=transport, base_url=_ORIGIN) as reviewer,
    ):
        app.state.shop, app.state.data_key, app.state.bot_url = shop, _KEY, ""
        app.state.auth = Auth(cache, accounts, _ORIGIN)
        await login(owner, "owner", password)
        await login(reviewer, "reviewer", password)
        tg = Telegram(shop, cache)
        while await process(shop, tg.bot):
            pass
        tg.bot.reset_mock()
        await flow(tg, owner, reviewer)

    async with engine.begin() as db:
        await db.execute(
            text("UPDATE shop.sales_control SET mode='test',revision=revision+1")
        )


async def flow(tg: Telegram, owner: AsyncClient, reviewer: AsyncClient) -> None:
    bot, shop = tg.bot, tg.worker.shop
    app_state = (await shop.snapshot()).appearance

    async def card(number: str, holder: str, enabled: bool = True) -> None:
        prior = (await owner.get(_CARD)).json()
        data = {
            "revision": prior["revision"],
            "rules_revision": prior["rules_revision"],
            "number": number,
            "holder": holder,
            "enabled": enabled,
            "minimum": 1_000,
            "maximum": 100_000,
            "reason": "test",
        }
        assert (await reviewer.post(_CARD, json=data)).status_code == 403
        saved = await owner.post(_CARD, json=data)
        assert saved.status_code == 200 and saved.json()["enabled"] is enabled
        if number:
            assert number not in saved.text and holder not in saved.text
            assert saved.json()["masked_number"].endswith(number[-4:])

    async def alerts(active: bool) -> None:
        policy = (await owner.get("/api/rules")).json()
        rules = policy["rules"]
        assert (rules["minimum"], rules["maximum"]) == (1_000, 100_000)
        if "manual" not in rules["methods"]:
            rules["methods"].append("manual")
        rules["notify_reviewers"] = active
        response = await owner.post(
            "/api/rules", json={**policy, "reason": "test", "confirmed": True}
        )
        assert response.status_code == 200

    async def evidence(key: UUID, picture: bytes) -> None:
        result = await reviewer.get(f"/api/deposits/{key}/receipt")
        assert result.status_code == 200 and result.content == picture
        assert result.headers["cache-control"] == "no-store"
        assert result.headers["content-type"] == "image/jpeg"

    async def check(key: UUID, status: str, issue: bool = False) -> None:
        response = await owner.get("/api/deposits", params={"q": str(key)})
        (row,) = response.json()["items"]
        assert row["state"] == status and row["issue"] is issue and row["has_receipt"]
        while await sync_one(shop, bot):
            pass

    async def notice(key: UUID, detail: str) -> None:
        assert await process(shop, bot)
        uid, page = bot.send_rich_message.await_args.args
        assert uid == _BUYER and str(key) in str(page) and detail in str(page)
        assert not await process(shop, bot)

    await card("4242" * 4, "کارت نخست")
    await alerts(False)
    ref = await tg.invoice()
    await card("4111" + "1111" * 3, "کارت دوم")
    await tg.say(_BUYER, app_state.buttons["account"].label)
    await tg.click(_BUYER, "history")
    await tg.click(_BUYER, "h." + ref.hex)
    page = str(bot.edit_message_text.await_args.kwargs["rich_message"])
    assert "کارت نخست" in page and "کارت دوم" not in page
    await card("", "", False)
    await tg.say(_BUYER, _WHITE)
    await check(ref, "review")
    assert not await process_receipt(shop, bot, _KEY) and not tg.copies
    assert (await reviewer.get(f"/api/deposits/{ref}/receipt")).status_code == 403
    await shop.change_grants(
        _OWNER,
        (await shop.snapshot()).revision,
        frozenset({Permission.REVIEW_RECEIPT}),
        "test",
    )
    await evidence(ref, _WHITE)
    assert (await reviewer.get(_CARD)).status_code == 403
    assert (
        await reviewer.get("/api/credit-info", params={"user_id": _BUYER})
    ).status_code == 403

    # No alert: the reviewer still opens the queue, flags the amount, then the owner resolves.
    await tg.queue(_REVIEWER, ref)
    assert bot.send_photo.await_args.kwargs["photo"].data == _WHITE
    await tg.click(_REVIEWER, "a", photo=True)
    await tg.say(_REVIEWER, "49000", "FLOW1000", "different amount")
    await tg.click(_REVIEWER, "f_confirm")
    await check(ref, "review", True)
    assert not tg.controls[tg.copies[_REVIEWER]]
    await tg.queue(_OWNER, ref)
    await tg.click(_OWNER, "x", photo=True)
    await tg.say(_OWNER, "matched synthetic bank statement")
    await tg.click(_OWNER, "f_confirm")
    await check(ref, "review")
    assert not await process(shop, bot)

    await tg.click(_REVIEWER, "a", photo=True)
    await tg.say(_REVIEWER, str(_AMOUNT), "FLOW1000", "matched")
    await tg.click(_REVIEWER, "f_match", twice=True)
    await check(ref, "settled")
    assert not any(tg.controls.values())
    await notice(ref, money(_AMOUNT, app_state))
    replay = {
        "id": str(ref),
        "user_id": _BUYER,
        "amount": _AMOUNT,
        "bank_amount": _AMOUNT,
        "revision": 3,
        "approve": True,
        "matched": True,
        "resolved": False,
        "confirmed": True,
        "transfer": "FLOW1000",
        "reason": "duplicate",
    }
    assert (await owner.post("/api/review", json=replay)).status_code == 409
    duplicate = await tg.manual("FLOW1000")
    assert not (await owner.get("/api/deposits", params={"q": str(duplicate)})).json()[
        "items"
    ]
    manual = await tg.manual("FLOW2000")
    await notice(manual, money(10_000, app_state))

    await card("", "", True)
    await alerts(True)
    other = await tg.invoice()
    await tg.say(_BUYER, _WHITE)
    assert (await owner.get(f"/api/deposits/{other}/receipt")).status_code == 404
    await tg.say(_BUYER, _BLACK)
    await evidence(other, _BLACK)
    bot.send_photo.reset_mock()
    while await process_receipt(shop, bot, _KEY):
        pass
    calls = bot.send_photo.await_args_list
    assert sorted(c.kwargs["chat_id"] for c in calls) == [_OWNER, _REVIEWER]
    for call in calls:
        assert call.kwargs["photo"].data == _BLACK
        assert all(
            value in call.kwargs["caption"]
            for value in (str(other), str(_BUYER), money(_AMOUNT, app_state))
        )
    await tg.click(_REVIEWER, "r", photo=True)
    await tg.say(_REVIEWER, "no matching transfer")
    await tg.click(_REVIEWER, "f_final_reject", twice=True)
    await check(other, "rejected")
    assert not any(tg.controls.values())
    await notice(other, "no matching transfer")
    await tg.click(_BUYER, "track")
    await tg.click(_BUYER, "f_claim", twice=True)
    await check(other, "rejected", True)
    assert tg.controls[tg.copies[_REVIEWER]] == {}
    assert set(tg.controls[tg.copies[_OWNER]]) == {"x"}
    await tg.click(_OWNER, "x", photo=True)
    await tg.say(_OWNER, "checked and no payment found")
    await tg.click(_OWNER, "f_confirm")
    await check(other, "rejected")
    await tg.click(_BUYER, "track")
    assert "f_claim" not in (await tg.dialog(_BUYER)).issued
    await evidence(other, _BLACK)
    result = (await owner.get("/api/reconciliation", params={"q": _BUYER})).json()
    (item,) = result["items"]
    assert item["matches"] and item["balance"] == _AMOUNT + 10_000
    rows = (await owner.get("/api/journal", params={"q": _BUYER})).json()["items"]
    assert len(rows) == 2 and {r["deposit_id"] for r in rows} == {str(ref), str(manual)}
    await shop.change_grants(
        _OWNER, (await shop.snapshot()).revision, frozenset(), "restore"
    )
    await card("", "", False)
