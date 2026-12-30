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
    gateway_secret = "rk_test_synthetic_gateway"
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
        return await service._save(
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
                await service._save(
                    _OWNER,
                    "gateway",
                    1,
                    "live",
                    enabled=False,
                    api_key=SecretStr(same),
                    sms=None,
                    gateway=_GATE.model_copy(update={"environment": "live"}),
                )
        saved = await service._save(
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
            await service._save(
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
        return await service._save(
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

    for wrong in (
        "sk_live_synthetic",
        "pk_test_synthetic",
        "rk_live_invalid",
        "rk_test_",
    ):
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
                "amount_remaining": 500000,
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
        await _conflicts(engine, users)
        gw = BezanCard(engine, _DATA, _ORIGIN, Contract(client), owner_id=_OWNER)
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
                assert (await statement(a, sandbox=False)).reserved == 0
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
        for k in (original, old, late, over, short, expired, wrong_amount):
            data[pid(k)]["expected_amount"] = None
        data[pid(late)]["expires_at"] = int(time.time()) - 5
        data[pid(over)].update(amount_overpaid=1, amount_received=500004)
        data[pid(short)].update(amount_shortfall=1000, amount_received=499003)
        data[pid(expired)].update(
            status="expired", amount_received=0, amount_remaining=500000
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
            real, test = (
                await statement(a, sandbox=False),
                await statement(a, sandbox=True),
            )
            assert real.matches and real.balance == real.reserved == 0
            # Six unsettled payments plus the ambiguous 409 from _conflicts.
            assert test.matches and test.balance == 150000 and test.reserved == 350000
            rows = (
                await a.db.execute(
                    text(
                        "SELECT checkout,request FROM shop.payments WHERE operation=:id"
                    ),
                    {"id": original},
                )
            ).one()
            assert b"https" not in rows.checkout and b"reference" not in rows.request
        async with engine.begin() as db:
            await db.execute(
                text("UPDATE shop.sales_control SET mode='public',revision=revision+1")
            )
        await _production(
            Shop(engine, _OWNER, _MANAGER, "مالک", "مدیر", production_allowed=True),
            service,
            original,
        )
        async with engine.begin() as db:
            await db.execute(
                text("UPDATE shop.sales_control SET mode='test',revision=revision+1")
            )
        async with engine.connect() as db:
            current = await load_policy(db)
        if current.rules != previous.rules:
            await change_policy(
                shop, _OWNER, current.revision, previous.rules, "restore"
            )


async def _conflicts(engine: AsyncEngine, users: Customers) -> None:
    refused, pending = uuid4(), uuid4()
    sent: list[UUID] = []

    def fake(req: httpx.Request) -> httpx.Response:
        assert req.url.path == "/v1/payments"
        if req.method == "GET":
            assert req.url.params["reference"] == str(pending)
            return httpx.Response(200, json={"data": [], "has_more": False})
        key = UUID(json.loads(req.content)["reference"])
        sent.append(key)
        return httpx.Response(
            409,
            json={
                "error": {
                    "type": "invalid_request_error"
                    if key == refused
                    else "idempotency_error",
                    "code": "card_none_available"
                    if key == refused
                    else "idempotency_key_in_use",
                    "message": "synthetic",
                    "request_id": "req_fixture",
                }
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(fake)) as client:
        gw = BezanCard(engine, _DATA, _ORIGIN, Contract(client), owner_id=_OWNER)
        for key, expected in [(refused, State.REJECTED), (pending, State.UNKNOWN)]:
            async with users.action(_OWNER) as a:
                await gw.reserve(a, key, 50000)
                assert (await statement(a, sandbox=True)).reserved == 50000
            await asyncio.gather(gw.dispatch(key), gw.dispatch(key))
            assert await gw.dispatch(key) == expected
        async with engine.begin() as db:
            await db.execute(
                text(
                    "UPDATE shop.payments SET retry_at=NULL WHERE operation IN (:refused,:pending)"
                ),
                {"refused": refused, "pending": pending},
            )
        assert await gw.reconcile(refused) == State.REJECTED
        assert await gw.reconcile(pending) == State.UNKNOWN
        assert sent == [refused, pending]
        async with users.action(_OWNER) as a:
            row = (
                await a.db.execute(
                    text("""
                SELECT p.next_check,p.checks,c.result,c.request_id,
                    (SELECT count(*) FROM shop.deposit_events WHERE deposit_id=p.operation AND state='rejected') AS rejections
                FROM shop.payments p JOIN shop.payment_checks c ON c.operation=p.operation
                WHERE p.operation=:id
            """),
                    {"id": refused},
                )
            ).one()
            assert row.next_check is None and row.checks == row.rejections == 1
            assert (
                row.result == "card_none_available" and row.request_id == "req_fixture"
            )
            for key in (refused, pending):
                payment = await gw.payment(a, key)
                assert payment and not payment.url
            real, test = (
                await statement(a, sandbox=False),
                await statement(a, sandbox=True),
            )
            assert real.matches and real.reserved == real.balance == 0
            assert test.matches and test.reserved == 50000 and test.balance == 0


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


async def _production(shop: Shop, service: Providers, sandbox_reference: UUID) -> None:
    """Temporary database only. No DNS, provider, customer or merchant is real."""
    from dataclasses import replace

    engine = shop.engine
    second = 96002
    async with engine.begin() as db:
        await db.execute(
            text("""
            INSERT INTO shop.customers(user_id,phone_digest,phone_encrypted,phone_suffix,verified_at)
            VALUES (:id,:digest,:encrypted,'4321',now())"""),
            {"id": second, "digest": uuid4().bytes * 2, "encrypted": b"F" * 48},
        )
    users = Customers(shop, AsyncMock(spec=Bot))
    api = Providers(
        shop, _DATA, phone_ready=True, panel_origin=_ORIGIN, production_allowed=True
    )
    prod = GatewayConfig(environment="production")
    token = "sk_fixture_prod"
    ret, web = "rds_live_fixture", "whsec_live_fixture"
    ids = {uuid4(): "pay_" + sandbox_reference.hex, uuid4(): "pay_second"}
    first, other = ids
    payments: dict[str, dict[str, Any]] = {}
    desired_mode = True

    def handle(req: httpx.Request) -> httpx.Response:
        assert req.headers["Authorization"] == "Bearer " + token
        if req.url.path == "/v1/account":
            return httpx.Response(
                200,
                json={
                    "id": "acct_prod",
                    "object": "account",
                    "status": "active",
                    "livemode": desired_mode,
                    "capabilities": {"api": True},
                },
            )
        if req.method == "POST":
            assert req.url.path == "/v1/payments"
            body = json.loads(req.content)
            ref = UUID(body["reference"])
            assert ref in ids and ids[ref] not in payments
            row = {
                "id": ids[ref],
                "reference": str(ref),
                "object": "payment",
                "currency": "irr",
                "amount": body["amount"],
                "expected_amount": body["amount"] + 10,
                "status": "requires_payment",
                "amount_received": 0,
                "amount_remaining": body["amount"] + 10,
                "amount_shortfall": 0,
                "amount_overpaid": 0,
                "livemode": True,
                "expires_at": int(time.time()) + 3600,
                "checkout_url": "https://bezanbecard.com/example",
            }
            payments[ids[ref]] = row
            if ref == other:
                raise httpx.ReadTimeout("not known")
            return httpx.Response(201, json=row)
        if req.url.path == "/v1/payments":
            assert req.url.params["reference"] == str(other)
            return httpx.Response(
                200, json={"data": [payments[ids[other]]], "has_more": False}
            )
        return httpx.Response(200, json=payments[req.url.path.split("/")[-1]])

    async def save(
        revision: int,
        cfg: GatewayConfig,
        *,
        key: str = "",
        r: str = "",
        w: str = "",
        enable: bool = False,
        svc: Providers = api,
    ) -> dict[str, Any]:
        return await svc._save(
            _OWNER,
            "gateway",
            revision,
            "fixture",
            enabled=enable,
            api_key=SecretStr(key),
            gateway=cfg,
            sms=None,
            return_secret=SecretStr(r),
            webhook_secret=SecretStr(w),
        )

    def sandbox_check(req: httpx.Request) -> httpx.Response:
        assert req.method == "GET" and req.url.path == "/v1/account"
        assert req.headers["Authorization"] == "Bearer sk_test_rotated"
        return httpx.Response(
            200,
            json={
                "id": "acct_demo",
                "object": "account",
                "status": "active",
                "livemode": False,
                "capabilities": {"api": True},
            },
        )

    before = await api.state(_OWNER, "gateway")
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(sandbox_check)
    ) as sandbox_client:
        tested = await api.check(
            _OWNER, "gateway", before["revision"], "", sandbox_client
        )
    assert tested["connected"] and tested["can_enable"]
    assert (await save(tested["revision"], _GATE, enable=True))["enabled"]
    draft = await api.state(_OWNER, "gateway", "production")
    rev = draft["revision"]
    assert draft["selected_environment"] == "sandbox" and not draft["configured"]
    assert (
        draft["gateway"].environment == "production" and not draft["webhook_configured"]
    )
    with _fails(ValueError):
        await save(rev, prod, key="sk_test_wrong")
    with _fails(ValueError):
        await save(rev, prod, key=token, r="rds_synthetic", w=web)
    with _fails(ValueError):
        await save(rev, prod, key=token, r=ret, w=web, enable=True)
    chosen = await save(rev, prod, key=token, r=ret, w=web)
    assert (
        not chosen["enabled"]
        and not chosen["connected"]
        and chosen["selected_environment"] == "production"
    )
    with _fails(ConflictError):
        await save(rev, _GATE)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        desired_mode = False
        wrong = await api.check(_OWNER, "gateway", chosen["revision"], "", client)
        assert not wrong["can_enable"] and not wrong["connected"]
        desired_mode = True
        checked = await api.check(_OWNER, "gateway", wrong["revision"], "", client)
        assert (
            checked["can_enable"]
            and checked["gateway"].merchant == "acct_prod"
            and not payments
        )
        assert not (await service.state(_OWNER, "gateway"))["can_enable"]
        with _fails(ValueError):
            await save(
                checked["revision"], checked["gateway"], enable=True, svc=service
            )
        enabled = await save(checked["revision"], checked["gateway"], enable=True)
        assert enabled["enabled"]
        gw = BezanCard(
            engine,
            _DATA,
            _ORIGIN,
            Contract(client),
            owner_id=_OWNER,
            production_allowed=True,
        )
        locked = BezanCard(engine, _DATA, _ORIGIN, Contract(client), owner_id=_OWNER)
        for user, k in [(_USER, first), (second, other)]:
            async with users.action(user) as a:
                assert not await locked.enabled(a)
                assert await gw.mode(a) == "production"
                assert (
                    await gw.mode(
                        replace(
                            a, profile=replace(a.profile, verified_at=None, trial=True)
                        )
                    )
                    is None
                )
                with _fails(ConflictError):
                    await gw.reserve(a, k, 3000, expected_mode="sandbox")
                deposit = await gw.reserve(a, k, 3000, expected_mode="production")
                assert not deposit.sandbox and deposit.user_id == user
            assert await gw.dispatch(k) == State.UNKNOWN
        assert len(payments) == 2
        with _fails(PermissionError):
            await locked.reconcile(first)
        async with users.action(second) as a:
            with _fails(PermissionError):
                await gw.payment(a, first)
        async with users.action(_USER) as a:
            with _fails(PermissionError):
                await gw.payment(a, other)
            assert (await statement(a)).reserved == 3000
        await _production_events(engine, ids[first], ret, web)
        # Capture a different credential in the active config. Recovery must
        # continue through the original version after switching back.
        swapped = await save(
            enabled["revision"],
            checked["gateway"],
            key="sk_fixture_prod_rotated",
            r="rds_rotated_production",
            w="whsec_rotated_production",
        )
        assert not swapped["enabled"] and not swapped["connected"]
        restored = await save(swapped["revision"], _GATE)
        assert (
            restored["configured"]
            and restored["config_revision"] == tested["config_revision"]
            and restored["last_test_at"] == tested["last_test_at"]
            and restored["can_enable"]
            and not restored["history"][0]["key_changed"]
            and restored["return_configured"]
            and not restored["enabled"]
        )
        assert (
            token not in str(restored)
            and web not in str(restored)
            and ret not in str(restored)
        )
        for item in payments.values():
            item.update(
                status="succeeded",
                amount_received=item["expected_amount"],
                amount_remaining=0,
            )
        for k in ids:
            async with engine.begin() as db:
                await db.execute(
                    text("UPDATE shop.payments SET retry_at=NULL WHERE operation=:id"),
                    {"id": k},
                )
            await asyncio.gather(gw.reconcile(k), gw.reconcile(k))
            assert await gw.dispatch(k) == State.SETTLED
        for uid in (_USER, second, _OWNER):
            async with users.action(uid) as a:
                real = await statement(a)
                assert (
                    real.matches
                    and real.reserved == 0
                    and real.balance == (0 if uid == _OWNER else 3000)
                )
                assert (await statement(a, sandbox=True)).balance == (
                    150000 if uid == _OWNER else 0
                )
        async with engine.connect() as db:
            assert (
                await db.scalar(
                    text(
                        "SELECT count(*) FROM shop.journal j JOIN shop.payments p ON p.operation=j.deposit_id WHERE p.environment='production' AND NOT j.sandbox"
                    )
                )
                == 2
            )


async def _production_events(engine: AsyncEngine, pid: str, ret: str, web: str) -> None:
    app = FastAPI()
    app.include_router(router)
    app.state.engine = engine
    app.state.data_key = _DATA
    path = "/payments/bezanbecard/webhook"
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url=_ORIGIN
    ) as client:

        async def post(secret: str, live: bool) -> int:
            body = json.dumps(
                {
                    "id": "evt_1",
                    "type": "payment.succeeded",
                    "livemode": live,
                    "data": {"object": {"id": pid}},
                }
            ).encode()
            t = str(int(time.time()))
            sig = hmac.digest(secret.encode(), t.encode() + b"." + body, "sha256").hex()
            return (
                await client.post(
                    path,
                    content=body,
                    headers={"Bezanbecard-Signature": f"t={t},v1={sig}"},
                )
            ).status_code

        assert await post("whsec_synthetic", True) == 400
        assert await post(web, False) == 400
        assert tuple(await asyncio.gather(post(web, True), post(web, True))) == (
            200,
            200,
        )
        signature = hmac.digest(
            ret.encode(), f"{pid}.succeeded".encode(), "sha256"
        ).hex()
        assert (
            await client.get(
                f"/payments/bezanbecard/return?payment={pid}&status=succeeded&signature={signature}"
            )
        ).status_code == 200
    async with engine.connect() as db:
        assert (
            await db.scalar(
                text("SELECT count(*) FROM shop.payment_events WHERE payment_id=:pid"),
                {"pid": pid},
            )
            == 2
        )
        assert (
            await db.scalar(
                text(
                    "SELECT count(*) FROM shop.journal j JOIN shop.payments p ON j.deposit_id=p.operation WHERE p.environment='production'"
                )
            )
            == 0
        )
