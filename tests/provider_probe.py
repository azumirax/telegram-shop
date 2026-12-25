"""آزمون سرویس‌ها فقط با پایگاه موقت و مسیر شبکه ساختگی."""

import asyncio
import json
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock, patch
from uuid import UUID, uuid4

import httpx
from aiogram import Bot
from aiogram.types import Message
from pydantic import SecretStr
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from app.bezanbecard import Contract
from app.customers import Customers
from app.gateway import BezanCard
from app.phone import PhoneResult, PhoneVerification, SmsPolicy
from app.providers import GatewayConfig, PanelSms, Providers, sms_enabled
from app.rules import Method, change_policy, load_policy
from app.shop import ConflictError, Shop
from app.wallet import State, statement

_OWNER, _MANAGER, _USER = 23001, 23002, 96001
_DATA = SecretStr("cd" * 32)
_ORIGIN = "https://shop.invalid"
_GATE = GatewayConfig(
    merchant="acct_demo",
    callback_url=_ORIGIN + "/payment/callback",
    return_url=_ORIGIN + "/payment/return",
)


@contextmanager
def _fails(error: type[Exception]) -> Iterator[None]:
    try:
        yield
    except error:
        return
    raise AssertionError("Provider check unexpectedly succeeded")


async def exercise(engine: AsyncEngine) -> None:
    shop = Shop(engine, _OWNER, _MANAGER, "مالک", "مدیر")
    service = Providers(shop, _DATA, phone_ready=True, panel_origin=_ORIGIN)
    policy = SmsPolicy(template_id=88, ttl_seconds=150)
    initial = await service.state(_OWNER, "sms")
    assert initial["revision"] == 0 and not initial["configured"]
    assert not (await service.state(_OWNER, "gateway"))["available"]
    gateway_secret = "sk_test_synthetic_gateway"
    sms_secret = "synthetic-sms"
    codes: list[str] = []
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "a.bezanbecard.com":
            assert request.method == "GET" and request.url.path == "/v1/account"
            assert request.headers["Authorization"] == f"Bearer {gateway_secret}"
            assert request.headers["Bezanbecard-Version"] == "2026-10-01"
            calls.append("account")
            return httpx.Response(
                200,
                json={
                    "object": "account",
                    "id": "acct_demo",
                    "status": "active",
                    "livemode": False,
                    "capabilities": {"api": True},
                },
            )
        assert request.headers["X-API-KEY"] == sms_secret
        assert request.url.host == "api.sms.ir"
        calls.append(request.method)
        if request.method == "POST":
            codes.append(json.loads(request.content)["Parameters"][0]["Value"])
            return httpx.Response(200, json={"status": 1, "data": {"messageId": 9}})
        return httpx.Response(
            200,
            json={
                "status": 1,
                "data": [
                    {
                        "id": 88,
                        "type": 1,
                        "status": 2,
                        "text": "private-template #CODE#",
                    },
                ],
            },
        )

    async def sms(
        revision: int,
        enabled: bool = False,
        key: str = "",
        actor: int = _OWNER,
        settings: SmsPolicy = policy,
    ) -> dict[str, Any]:
        return await service.save(
            actor,
            "sms",
            revision,
            "test",
            enabled=enabled,
            api_key=SecretStr(key),
            sms=settings,
            gateway=None,
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        for actor in (_MANAGER, _USER):
            with _fails(PermissionError):
                await service.initialize(actor, "sms", SecretStr(sms_secret))
            with _fails(PermissionError):
                await service.state(actor, "sms")
            with _fails(PermissionError):
                await sms(0, key=sms_secret, actor=actor)
            with _fails(PermissionError):
                await service.check(actor, "sms", 0, "test", client)
        with _fails(ValueError):
            await sms(0, True, sms_secret)
        with (
            patch("app.providers._audit_change", side_effect=RuntimeError("rollback")),
            _fails(RuntimeError),
        ):
            await service.initialize(_OWNER, "sms", SecretStr(sms_secret))
        assert (await service.state(_OWNER, "sms")) == initial
        async with engine.connect() as db:
            assert await db.scalar(text("SELECT count(*) FROM shop.provider_keys")) == 0
        initializations = await asyncio.gather(
            *(
                service.initialize(_OWNER, "sms", SecretStr(sms_secret))
                for _ in range(3)
            ),
            return_exceptions=True,
        )
        assert initializations.count(None) == 1
        assert sum(isinstance(x, ConflictError) for x in initializations) == 2
        with _fails(ConflictError):
            await service.initialize(_OWNER, "sms", SecretStr("replacement"))
        first = await service.state(_OWNER, "sms")
        assert (
            first["configured"]
            and not first["enabled"]
            and first["revision"] == 1
            and len(first["history"]) == 1
            and first["history"][0]["key_changed"]
            and sms_secret not in str(first)
        )
        assert not calls
        check = await service.check(_OWNER, "sms", 1, "templates", client)
        assert check["suggestion"].id == 88 and not check["can_enable"]
        assert "private-template" not in str(check) and sms_secret not in str(check)
        await sms(2)
        pair = await asyncio.gather(
            *(service.check(_OWNER, "sms", 3, "test", client) for _ in range(2)),
            return_exceptions=True,
        )
        assert sum(isinstance(x, ConflictError) for x in pair) == 1
        assert next(x for x in pair if isinstance(x, dict))["can_enable"]
        assert calls == ["GET", "GET"]
        with _fails(ConflictError):
            await sms(3, True)
        assert (await sms(4, True))["enabled"]
        async with engine.begin() as db:
            assert await sms_enabled(db)
            assert (await load_policy(db)).rules.sms == policy
            await db.execute(
                text("INSERT INTO shop.customers(user_id) VALUES (:id)"), {"id": _USER}
            )
        sender = PanelSms(engine, _DATA, client)
        verifier = PhoneVerification(engine, SecretStr("mock" * 8), sender, _DATA)
        message = Message.model_validate(
            {
                "message_id": 1,
                "date": datetime.now(UTC),
                "from": {"id": _USER, "is_bot": False, "first_name": "A"},
                "chat": {"id": _USER, "type": "private"},
                "contact": {
                    "phone_number": "09" + "8" * 9,
                    "first_name": "A",
                    "user_id": _USER,
                },
            }
        )
        assert (
            await verifier.request(message, waiting_for_contact=True, policy=policy)
            is PhoneResult.SENT
        )
        assert 0 < (await verifier.wait_seconds(_USER, 1) or 0) <= 60
        assert await verifier.wait_seconds(_USER + 1, 1) is None
        assert (await service.state(_OWNER, "sms"))["last_operation_result"] == "sent"
        rotated = await sms(5, key="other-synthetic", settings=initial["sms"])
        assert not rotated["enabled"] and not rotated["can_enable"]
        async with engine.begin() as db:
            await db.execute(
                text("""
                UPDATE shop.phone_challenges SET resend_at=now()
                WHERE user_id=:id
            """),
                {"id": _USER},
            )
        assert (
            await verifier.request(
                message.model_copy(update={"message_id": 2}),
                waiting_for_contact=True,
                policy=policy,
            )
            is PhoneResult.DISABLED
        )
        assert len(codes) == 1
        assert await verifier.confirm(_USER, 1, codes[0]) is PhoneResult.VERIFIED
        await service.initialize(_OWNER, "gateway", SecretStr(gateway_secret))
        imported = await service.state(_OWNER, "gateway")
        assert imported["gateway"].environment == "sandbox" and not imported["enabled"]
        with _fails(ConflictError):
            await service.initialize(_OWNER, "gateway", SecretStr("replacement"))
        for same in ("", gateway_secret):
            with _fails(ValueError):
                await service.save(
                    _OWNER,
                    "gateway",
                    1,
                    "live",
                    enabled=False,
                    api_key=SecretStr(same),
                    sms=None,
                    gateway=_GATE.model_copy(update={"environment": "live"}),
                )
        saved = await service.save(
            _OWNER,
            "gateway",
            1,
            "gateway",
            enabled=False,
            api_key=SecretStr(""),
            gateway=_GATE,
            sms=None,
        )
        assert saved["configured"] and not saved["can_enable"]
        check = await service.check(_OWNER, "gateway", 2, "test", client)
        assert check["last_test_result"] == "ok" and not check["can_enable"]
        assert calls == ["GET", "GET", "POST", "account"]
        with _fails(ValueError):
            await service.save(
                _OWNER,
                "gateway",
                3,
                "test",
                enabled=True,
                api_key=SecretStr(""),
                gateway=_GATE,
                sms=None,
            )
    async with engine.connect() as db:
        history = await db.scalar(
            text("SELECT jsonb_agg(to_jsonb(c))::text FROM shop.provider_changes c")
        )
        assert sms_secret not in history and gateway_secret not in history
        assert (await load_policy(db)).rules.sms == initial["sms"]
        keys = await db.scalars(text("SELECT encrypted FROM shop.provider_keys"))
        assert all(
            gateway_secret.encode() not in k and b"other-synthetic" not in k
            for k in keys
        )
    await _orders(shop, service, gateway_secret)


async def _orders(shop: Shop, service: Providers, old_key: str) -> None:
    engine = shop.engine
    users = Customers(shop, AsyncMock(spec=Bot))
    creates: list[UUID] = []
    queries: list[UUID] = []
    statuses: dict[UUID, str] = {}
    refs: dict[UUID, str] = {}
    simulated_timeout = uuid4()

    def fake(request: httpx.Request) -> httpx.Response:
        # حتی پس از تغییر نسخه و کلید، تعهد قبلی با همان اتصال اولیه استعلام شود.
        assert request.headers["x-api-key"] == old_key
        if request.method == "POST":
            doc = json.loads(request.content)
            key = UUID(doc["merchant_order_id"])
            assert doc["amount"] == 500_000
            assert doc["callback_url"] == _GATE.callback_url
            assert UUID(request.headers["Idempotency-Key"])
            creates.append(key)
            if key == simulated_timeout:
                raise httpx.ReadTimeout("test")
        else:
            key = UUID(request.url.path.split("/")[-1])
            queries.append(key)
        return httpx.Response(
            200,
            json={
                "merchant_id": _GATE.merchant,
                "order_id": str(key),
                "merchant_order_id": str(key),
                "payment_token": key.hex,
                "payment_url": "https://bezanbecard.invalid/pay/" + key.hex,
                "base_amount": 500_000,
                "unique_amount": 500_003,
                "status": statuses.get(key, "pending"),
                "payment_reference": refs.get(key, "SAMPLE604"),
            },
        )

    gateway = BezanCard(engine, _DATA, _ORIGIN, Contract(httpx.MockTransport(fake)))

    async def due(key: UUID) -> None:
        async with engine.begin() as db:
            await db.execute(
                text("""
                UPDATE shop.gateway_orders SET next_check=now() WHERE operation=:op
            """),
                {"op": key},
            )

    async with engine.begin() as db:
        previous = await load_policy(db)
        # فعال‌سازی فقط در پایگاه دورریختنی با گیرنده ساختگی
        await db.execute(
            text("""
            UPDATE shop.providers SET enabled=true,last_test_result='ok' WHERE name='gateway'
        """)
        )
    rules = previous.rules.model_copy(
        update={
            "methods": (Method.GATEWAY,),
            "minimum": 1000,
            "maximum": 500000,
        }
    )
    changed = await change_policy(shop, _OWNER, previous.revision, rules, "test")
    first, late, duplicate = uuid4(), uuid4(), uuid4()
    for key in (first, late, duplicate, simulated_timeout):
        async with users.action(_USER) as action:
            original = await gateway.reserve(action, key, 50000)
            assert await gateway.reserve(action, key, 50000) == original
    await service.save(
        _OWNER,
        "gateway",
        3,
        "rotate",
        enabled=False,
        api_key=SecretStr("new-synthetic-key"),
        sms=None,
        gateway=_GATE.model_copy(update={"merchant": "new"}),
    )
    with _fails(PermissionError):
        async with users.action(_USER) as action:
            await gateway.reserve(action, uuid4(), 50000)
    await change_policy(shop, _OWNER, changed.revision, previous.rules, "restore")

    await asyncio.gather(*(gateway.dispatch(first) for _ in range(3)))
    assert creates == [first]
    async with users.action(_USER) as action:
        payment = await gateway.payment(action, first)
        assert (
            payment and payment.amount_rial == 500003 and payment.credit_toman == 50000
        )
    with _fails(PermissionError):
        async with users.action(_USER + 1) as action:
            await gateway.payment(action, first)
    await gateway.notify(first, "bad" * 8)
    assert not queries
    await gateway.notify(first, first.hex)
    assert queries == [first]
    async with users.action(_USER) as action:
        assert (await statement(action)).balance == 0
    statuses[first] = "paid"
    await due(first)
    await asyncio.gather(*(gateway.notify(first, first.hex) for _ in range(3)))
    assert queries == [first, first]
    assert await gateway.reconcile(first) == State.SETTLED

    assert await gateway.dispatch(late) == State.UNKNOWN
    statuses[late] = "expired"
    assert await gateway.reconcile(late) == State.UNKNOWN
    refs[late] = "SAMPLE605"
    statuses[late] = "paid"
    await due(late)
    assert await gateway.reconcile(late) == State.UNKNOWN

    assert await gateway.dispatch(duplicate) == State.UNKNOWN
    statuses[duplicate] = "paid"
    assert await gateway.reconcile(duplicate) == State.UNKNOWN

    assert await gateway.recover_one()
    assert await gateway.dispatch(simulated_timeout) == State.UNKNOWN
    assert creates.count(simulated_timeout) == 1
    assert not await gateway.recover_one()
    async with users.action(_USER) as action:
        wallet = await statement(action)
        assert (
            wallet.matches and wallet.balance == 50_000 and wallet.reserved == 150_000
        )
        assert (
            await action.db.scalar(
                text("SELECT count(*) FROM shop.journal WHERE deposit_id=:id"),
                {"id": first},
            )
            == 1
        )
        result = (
            await action.db.execute(
                text("""
            SELECT token,payment_url,request FROM shop.gateway_orders WHERE operation=:id
        """),
                {"id": first},
            )
        ).one()
        assert (
            first.hex.encode() not in result.token
            and first.hex.encode() not in result.payment_url
        )
        assert _GATE.callback_url.encode() not in result.request
