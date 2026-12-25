"""آزمون سرویس‌ها فقط با پایگاه موقت و مسیر شبکه ساختگی."""

import asyncio
import hmac
import json
import time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock, patch
from uuid import UUID, uuid4

import httpx
from aiogram import Bot
from aiogram.types import Message
from fastapi import FastAPI
from pydantic import SecretStr
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from app.bezanbecard import Contract
from app.customers import Customers
from app.gateway import BezanCard
from app.payment_api import router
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
    callback_url=_ORIGIN + "/payments/bezanbecard/webhook",
    return_url=_ORIGIN + "/payments/bezanbecard/return",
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
        assert check["connected"] and check["template_count"] == 1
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
    async with engine.begin() as db:
        previous = await load_policy(db)
        await db.execute(
            text("""
            INSERT INTO shop.customers(user_id,phone_digest,phone_encrypted,phone_suffix,verified_at)
            VALUES (:id,:digest,:encrypted,'1234',now())
        """),
            {"id": _OWNER, "digest": b"A" * 32, "encrypted": b"B" * 48},
        )
    rules = previous.rules.model_copy(
        update={"minimum": 1000, "maximum": 500000, "methods": ()}
    )
    await change_policy(shop, _OWNER, previous.revision, rules, "test")
    rds, wh = "rds_synthetic", "whsec_synthetic"

    async def save(
        rev: int, enabled: bool = False, token: str = "", r: str = "", w: str = ""
    ) -> dict[str, Any]:
        return await service.save(
            _OWNER,
            "gateway",
            rev,
            "test",
            enabled=enabled,
            api_key=SecretStr(token),
            sms=None,
            gateway=_GATE,
            return_secret=SecretStr(r),
            webhook_secret=SecretStr(w),
        )

    for wrong in ("sk_live_synthetic", "pk_test_synthetic", "rk_test_invalid"):
        with _fails(ValueError):
            await save(3, token=wrong)
    with _fails(ValueError):
        await save(3, r=wh, w=rds)
    result = await save(3, r=rds, w=wh)
    assert (
        not result["can_enable"]
        and result["return_configured"]
        and result["webhook_configured"]
    )
    assert rds not in str(result) and wh not in str(result)
    creates: list[str] = []
    data: dict[str, dict[str, Any]] = {}
    resolvable, dup, original = uuid4(), uuid4(), uuid4()

    def pid(k: UUID) -> str:
        return "pay_" + k.hex

    fail_query = False

    def fake(req: httpx.Request) -> httpx.Response:
        assert req.headers["Authorization"] == "Bearer " + old_key
        if req.url.path == "/v1/account":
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
        if req.method == "POST":
            body = json.loads(req.content)
            key = UUID(body["reference"])
            assert req.url.path == "/v1/payments" and body["amount"] == 500_000
            assert req.headers["Idempotency-Key"] not in creates
            creates.append(req.headers["Idempotency-Key"])
            item = {
                "object": "payment",
                "reference": str(key),
                "id": pid(key if key != dup else original),
                "livemode": False,
                "currency": "irr",
                "amount": 500000,
                "expected_amount": 500003,
                "amount_remaining": 500003,
                "amount_received": 0,
                "amount_overpaid": 0,
                "amount_shortfall": 0,
                "status": "requires_payment",
                "expires_at": int(time.time()) + 3600,
                "checkout_url": "https://bezanbecard.com/checkout/example",
            }
            data[pid(key)] = item
            if key == resolvable:
                raise httpx.ReadTimeout("timeout")
            return httpx.Response(201, json=item)
        if req.url.path == "/v1/payments":
            assert req.url.params["reference"] == str(resolvable)
            return httpx.Response(
                200, json={"data": [data[pid(resolvable)]], "has_more": False}
            )
        if fail_query:
            raise httpx.ReadTimeout("synthetic")
        return httpx.Response(200, json=data[req.url.path.split("/")[-1]])

    async def due(k: UUID) -> None:
        async with engine.begin() as db:
            await db.execute(
                text(
                    "UPDATE shop.payments SET next_check=now(),retry_at=NULL WHERE operation=:k"
                ),
                {"k": k},
            )

    async with httpx.AsyncClient(transport=httpx.MockTransport(fake)) as client:
        tested = await service.check(_OWNER, "gateway", 4, "test", client)
        assert tested["can_enable"] and tested["connected"]
        assert (await save(5, True))["enabled"]
        gw = BezanCard(engine, _DATA, _ORIGIN, Contract(client))
        async with users.action(_USER) as a:
            assert not await gw.enabled(a)
            with _fails(PermissionError):
                await gw.reserve(a, uuid4(), 50000)
        late, over, short, expired, partial, wrong_amount, old = [
            uuid4() for _ in range(7)
        ]
        keys = [
            original,
            dup,
            late,
            over,
            short,
            expired,
            partial,
            wrong_amount,
            resolvable,
            old,
        ]
        for k in keys:
            async with users.action(_OWNER) as a:
                assert await gw.enabled(a)
                record = await gw.reserve(a, k, 50000)
                assert record.sandbox and record == await gw.reserve(a, k, 50000)
                assert (await statement(a)).reserved == 0
                assert (await statement(a, sandbox=True)).reserved > 0
            await asyncio.gather(*(gw.dispatch(k) for _ in range(3)))
        assert len(creates) == len(keys)
        async with users.action(_OWNER) as a:
            payment = await gw.payment(a, original)
            assert (
                payment
                and payment.url
                and payment.amount_rial == 500003
                and payment.credit_toman == 50000
            )
        async with users.action(_USER) as a:
            with _fails(PermissionError):
                await gw.payment(a, original)
        fail_query = True
        await due(old)
        assert await gw.reconcile(old) == State.UNKNOWN
        async with users.action(_OWNER) as a:
            unknown = await gw.payment(a, old)
            assert unknown and not unknown.url and unknown.status == "unknown"
        fail_query = False
        await _callbacks(engine, original, wh)
        for k in keys:
            data[pid(k)].update(
                status="succeeded", amount_received=500003, amount_remaining=0
            )
        data[pid(late)]["expires_at"] = int(time.time()) - 5
        data[pid(over)].update(amount_overpaid=1, amount_received=500004)
        data[pid(short)].update(amount_shortfall=1000, amount_received=499003)
        data[pid(expired)].update(
            status="expired", amount_received=0, amount_remaining=500003
        )
        data[pid(partial)].update(
            status="partially_paid", amount_received=10000, amount_remaining=490003
        )
        data[pid(wrong_amount)]["amount"] = 499999
        for k, label in [
            (dup, "duplicate_transfer"),
            (late, "late"),
            (over, "overpaid"),
            (short, "mismatch"),
            (expired, "expired"),
            (partial, "partially_paid"),
            (wrong_amount, "mismatch"),
        ]:
            await due(k)
            assert await gw.reconcile(k) == (
                State.EXPIRED if k == expired else State.UNKNOWN
            )
            async with users.action(_OWNER) as a:
                payment = await gw.payment(a, k)
                assert payment and payment.status == label
                assert not payment.url
        data[pid(expired)].update(
            status="succeeded", amount_received=500003, amount_remaining=0
        )
        await due(expired)
        assert await gw.reconcile(expired) == State.EXPIRED
        async with users.action(_OWNER) as a:
            payment = await gw.payment(a, expired)
            assert payment and payment.status == "late"
        rotated = await save(
            6, token="sk_test_rotated", r="rds_rotated", w="whsec_rotated"
        )
        assert not rotated["enabled"] and not rotated["can_enable"]
        async with users.action(_OWNER) as a:
            assert Method.GATEWAY not in a.policy.rules.methods
            payment = await gw.payment(a, original)
            assert payment and not payment.url
        for k in (original, resolvable, old):
            await due(k)
            await asyncio.gather(*(gw.reconcile(k) for _ in range(4)))
            assert await gw.dispatch(k) == State.SETTLED
        assert len(creates) == len(keys)
        async with users.action(_OWNER) as a:
            real, test = await statement(a), await statement(a, sandbox=True)
            assert real.matches and real.balance == real.reserved == 0
            assert test.matches and test.balance == 150000 and test.reserved == 300000
            rows = (
                await a.db.execute(
                    text(
                        "SELECT checkout,request FROM shop.payments WHERE operation=:id"
                    ),
                    {"id": original},
                )
            ).one()
            assert b"https" not in rows.checkout and b"reference" not in rows.request
            current = await load_policy(a.db)
        await change_policy(shop, _OWNER, current.revision, previous.rules, "restore")


async def _callbacks(engine: AsyncEngine, key: UUID, secret: str) -> None:
    app = FastAPI()
    app.include_router(router)
    app.state.engine = engine
    app.state.data_key = _DATA
    pid = "pay_" + key.hex
    hook = "/payments/bezanbecard/webhook"
    body = json.dumps(
        {"id": "evt_1", "type": "payment.succeeded", "data": {"object": {"id": pid}}}
    ).encode()

    def headers(raw: bytes) -> dict[str, str]:
        t = str(int(time.time()))
        sig = hmac.digest(secret.encode(), t.encode() + b"." + raw, "sha256").hex()
        return {"Bezanbecard-Signature": f"t={t},v1={sig}"}

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url=_ORIGIN
    ) as client:
        sig = hmac.digest(b"rds_synthetic", f"{pid}.succeeded".encode(), "sha256").hex()
        url = f"/payments/bezanbecard/return?payment={pid}&status=succeeded&signature={sig}"
        for invalid in (
            url + "&status=succeeded",
            url + "&payment=" + pid,
            url + "&signature=" + sig,
            url + "1",
        ):
            rejected = await client.get(invalid)
            assert rejected.status_code == 400 and "معتبر نیست" in rejected.text
            assert sig not in rejected.text and pid not in rejected.text
        accepted = await client.get(url)
        assert accepted.status_code == 200 and "در ربات ببینید" in accepted.text
        assert all(
            value not in accepted.text for value in (pid, sig, "succeeded", "<script")
        )
        assert (
            await client.post(hook, content=body + b" ", headers=headers(body))
        ).status_code == 400
        duplicate = b'{"id":"evt_a","id":"evt_b","type":"payment.created","data":{}}'
        assert (
            await client.post(hook, content=duplicate, headers=headers(duplicate))
        ).status_code == 400
        responses = await asyncio.gather(
            *(client.post(hook, content=body, headers=headers(body)) for _ in range(3))
        )
        assert all(r.status_code == 200 for r in responses)
        async with engine.connect() as db:
            assert (
                await db.scalar(text("SELECT count(*) FROM shop.payment_events")) == 1
            )
            assert not await db.scalar(
                text("SELECT count(*) FROM shop.journal WHERE sandbox")
            )
