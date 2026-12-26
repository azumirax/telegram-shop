"""Official test-mode protocol with synthetic payments, no network or real credentials."""

import asyncio
import json
from typing import Any
from uuid import uuid4

import httpx
import pytest
from pydantic import SecretStr

from app.bezanbecard import Contract, parse, payload
from app.providers import GatewayConfig

_ORIGIN = "https://shop.invalid"
_GATE = GatewayConfig(
    merchant="acct_demo",
    callback_url=_ORIGIN + "/payments/bezanbecard/webhook",
    return_url=_ORIGIN + "/payments/bezanbecard/return",
)
_OP = uuid4()
_KEY = SecretStr("sk_test_synthetic")
_ID = "pay_example_01"
_PAYMENT: dict[str, Any] = {
    "object": "payment",
    "id": _ID,
    "reference": str(_OP),
    "livemode": False,
    "currency": "irr",
    "amount": 1_000_000,
    "expected_amount": 1_000_003,
    "amount_received": 0,
    "amount_remaining": 1_000_000,
    "amount_overpaid": 0,
    "amount_shortfall": 0,
    "status": "requires_payment",
    "expires_at": 1_850_000_000,
    "checkout_url": "https://bezanbecard.com/checkout/test-only",
}


def test_unit_conversion_and_identity() -> None:
    body = payload(_GATE, _ORIGIN, _OP, 100_000)
    assert json.loads(body) == {
        "reference": str(_OP),
        "amount": 1_000_000,
        "return_url": _GATE.return_url,
    }
    for amount in (1_000, 200_000_000):
        assert json.loads(payload(_GATE, _ORIGIN, _OP, amount))["amount"] == amount * 10
    payment = parse(_PAYMENT, _OP, 100_000)
    assert payment and payment.expected_amount == 1_000_003
    assert payment.checkout_url not in repr(payment)
    assert parse(_PAYMENT, uuid4(), 100_000) is None
    assert parse(_PAYMENT, _OP, 100_001) is None
    assert parse(_PAYMENT, _OP, 100_000, "pay_other") is None
    assert parse(_PAYMENT, _OP, 100_000, _ID) == payment
    for field in _PAYMENT:
        bad = dict(_PAYMENT)
        del bad[field]
        assert parse(bad, _OP, 100_000) is None, field


@pytest.mark.parametrize("amount", [False, -1, 0, 999, 200_000_001, 1.0, 1_000.0])
def test_amount_validation(amount: int) -> None:
    with pytest.raises(ValueError):
        payload(_GATE, _ORIGIN, _OP, amount)


@pytest.mark.parametrize(
    "changes",
    [
        {"return_url": "https://foreign.invalid/payments/bezanbecard/return"},
        {"callback_url": _ORIGIN + "/other"},
        {"return_url": _ORIGIN + "/shop"},
        {"callback_url": ""},
        {"environment": "live"},
    ],
)
def test_no_unapproved_destination(changes: dict[str, str]) -> None:
    with pytest.raises(ValueError):
        payload(_GATE.model_copy(update=changes), _ORIGIN, _OP, 100_000)


@pytest.mark.parametrize(
    "invalid",
    [
        {"object": "account"},
        {"reference": str(uuid4())},
        {"id": "pay_../account"},
        {"id": "order_invalid"},
        {"livemode": True},
        {"livemode": 0},
        {"currency": "toman"},
        {"amount": 1_000_000.0},
        {"amount_remaining": True},
        {"amount_received": -1},
        {"amount_shortfall": 3.25},
        {"amount_overpaid": "0"},
        {"expected_amount": 0},
        {"status": "paid"},
        {"status": ["succeeded"]},
        {"expires_at": False},
        {"checkout_url": "https://external.invalid/checkout/123"},
        {"checkout_url": "https://bezanbecard.com@external.invalid/checkout/123"},
        {"checkout_url": "https://bezanbecard.com.external.invalid/checkout/123"},
        {"checkout_url": "http://bezanbecard.com/checkout/123"},
        {"checkout_url": "https://bezanbecard.com:4000/checkout/123"},
        {"checkout_url": "https://bezanbecard.com/checkout/test\n"},
    ],
)
def test_wrong_payment_rejected(invalid: dict[str, object]) -> None:
    assert parse({**_PAYMENT, **invalid}, _OP, 100_000) is None


@pytest.mark.parametrize("status", ["succeeded", "canceled", "expired"])
def test_null_unique_amount_requires_bound_sandbox_payment(status: str) -> None:
    terminal = {**_PAYMENT, "status": status, "expected_amount": None}
    if status == "succeeded":
        terminal.update(amount_received=1_000_003, amount_remaining=0)
    assert parse(terminal, _OP, 100_000, _ID) is None
    assert parse(terminal, _OP, 100_000, previous_expected=1_000_003) is None
    assert (
        parse(terminal, _OP, 100_000, "pay_other", previous_expected=1_000_003) is None
    )
    payment = parse(terminal, _OP, 100_000, _ID, previous_expected=1_000_003)
    assert payment and payment.expected_amount == 1_000_003
    assert terminal["expected_amount"] is None
    assert (
        parse(
            {**terminal, "livemode": True},
            _OP,
            100_000,
            _ID,
            previous_expected=1_000_003,
            environment="production",
        )
        is None
    )
    del terminal["expected_amount"]
    assert parse(terminal, _OP, 100_000, _ID, previous_expected=1_000_003) is None


def test_active_payment_cannot_reuse_an_old_unique_amount() -> None:
    for status in (
        "requires_payment",
        "processing",
        "requires_review",
        "partially_paid",
    ):
        invalid = {**_PAYMENT, "status": status, "expected_amount": None}
        assert parse(invalid, _OP, 100_000, _ID, previous_expected=1_000_003) is None


def test_status_and_exact_unique_amount_do_not_get_rounded() -> None:
    for status in (
        "processing",
        "requires_review",
        "canceled",
        "expired",
        "succeeded",
        "partially_paid",
    ):
        data = {
            **_PAYMENT,
            "status": status,
            "expected_amount": 1_000_006,
            "amount_received": 100_002,
            "amount_remaining": 900_004,
        }
        p = parse(data, _OP, 100_000, _ID)
        assert p and p.status == status and p.amount_remaining == 900_004
        assert (
            p.amount_received == 100_002
            and p.amount == 1_000_000
            and p.expected_amount == 1_000_006
        )


@pytest.mark.parametrize(
    "secret", [_KEY, SecretStr("rk_test_synthetic")], ids=["secret", "restricted"]
)
def test_payment_wire_and_sandbox_deposits(secret: SecretStr) -> None:
    body = payload(_GATE, _ORIGIN, _OP, 100_000)
    op, exact, partial = uuid4(), uuid4(), uuid4()
    calls = []

    def handle(request: httpx.Request) -> httpx.Response:
        calls.append(request.method)
        assert request.url.scheme == "https" and request.url.host == "a.bezanbecard.com"
        assert request.headers["authorization"] == "Bearer " + secret.get_secret_value()
        assert request.headers["bezanbecard-version"] == "2026-10-01"
        assert request.headers["accept"] == "application/json"
        assert not request.url.query and "cookie" not in request.headers
        assert secret.get_secret_value() not in str(request.url)
        if request.method == "GET":
            assert request.url.path == "/v1/payments/" + _ID
            assert "idempotency-key" not in request.headers
        else:
            assert (
                request.method == "POST"
                and request.headers["content-type"] == "application/json"
            )
            key = request.headers["idempotency-key"]
            if request.url.path == "/v1/payments":
                assert request.content == body and key == str(op)
            else:
                assert request.url.path == "/v1/test_helpers/deposits"
                assert key in (str(exact), str(partial))
                assert json.loads(request.content) == (
                    {"payment": _ID}
                    if key == str(exact)
                    else {"payment": _ID, "amount": 100_005}
                )
                return httpx.Response(
                    200, json={"object": "deposit", "livemode": False}
                )
        return httpx.Response(201, json=_PAYMENT)

    async def scenario() -> None:
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handle),
            params={"bad": "query"},
            cookies={"token": "extra"},
            auth=("ignored", "unused"),
        ) as client:
            gateway = Contract(client)
            r = await gateway.create(secret, op, body)
            assert r.status == "ok" and parse(r.data, _OP, 100_000)
            assert (await gateway.create(secret, op, body)) == r
            assert (await gateway.test_deposit(secret, _ID, exact)).status == "ok"
            assert (
                await gateway.test_deposit(secret, _ID, partial, 100_005)
            ).status == "ok"
            assert _PAYMENT["checkout_url"] not in repr(r)
        assert calls == ["POST", "POST", "GET", "POST", "GET", "POST"]

    asyncio.run(scenario())


def test_bad_credentials_and_payment_id_never_reach_transport() -> None:
    def fail(request: httpx.Request) -> httpx.Response:
        raise AssertionError("Unexpected network request")

    async def scenario() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(fail)) as client:
            gateway = Contract(client)
            for token in (
                "",
                "sk_test_",
                "rk_test_",
                "rk_test_" + "a" * 1017,
                "rk_live_example",
                "rk_test_space here",
                "rk_test_x\n",
                "sk_test_x\r\n",
                "pk_test_fake",
                "sk_live_fake",
                "other",
            ):
                secret = SecretStr(token)
                assert (await gateway.get(secret, _ID)).status == "validation_error"
                assert (
                    await gateway.create(secret, _OP, b"{}")
                ).status == "validation_error"
                assert (
                    await gateway.test_deposit(secret, _ID, _OP)
                ).status == "validation_error"
            for value in (
                "../",
                "pay_bad?x=y",
                "pay_%2F",
                "pay_",
                "pay_a/b",
                "pay_a\n",
            ):
                assert (await gateway.get(_KEY, value)).status == "validation_error"
            for amount in (0, -1, True):
                assert (
                    await gateway.test_deposit(_KEY, _ID, _OP, amount)
                ).status == "validation_error"
            assert (await gateway.create(_KEY, _OP, b"")).status == "validation_error"

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "changes",
    [
        {"id": "pay_other"},
        {"livemode": True},
        {"livemode": None},
        {"status": "succeeded"},
        {"status": "expired"},
        {"object": "account"},
        {"currency": "toman"},
    ],
)
def test_helper_does_not_send_to_unverified_or_final_payment(
    changes: dict[str, object],
) -> None:
    def inspect(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        return httpx.Response(200, json={**_PAYMENT, **changes})

    async def scenario() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(inspect)) as client:
            result = await Contract(client).test_deposit(_KEY, _ID, uuid4())
            assert result.status == "invalid_response" and not result.data

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("http_status", "expected"),
    [
        (401, "unauthenticated"),
        (403, "forbidden"),
        (404, "not_found"),
        (408, "unknown"),
        (409, "unknown"),
        (429, "rate_limited"),
        (503, "unknown"),
        (302, "unknown"),
        (400, "validation_error"),
        (200, "invalid_response"),
    ],
)
def test_no_error_proves_payment(http_status: int, expected: str) -> None:
    called = 0

    def handle(request: httpx.Request) -> httpx.Response:
        nonlocal called
        called += 1
        assert request.url.host == "a.bezanbecard.com"
        return httpx.Response(
            http_status,
            json={
                "error": {
                    "code": "unexpected",
                    "message": "private",
                    "request_id": "req_example",
                }
            },
            headers={"Location": "https://external.invalid", "Retry-After": "17"},
        )

    async def scenario() -> None:
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handle), follow_redirects=True
        ) as client:
            result = await Contract(client).get(_KEY, _ID)
            assert (
                result.status == expected
                and result.data == {}
                and "private" not in repr(result)
            )
            assert result.retry_after == (17 if http_status == 429 else 0)
            assert result.request_id == ("" if http_status == 200 else "req_example")

    asyncio.run(scenario())
    assert called == 1


def test_only_original_sandbox_create_can_report_no_destination() -> None:
    error = {
        "type": "invalid_request_error",
        "code": "card_none_available",
        "message": "private",
        "request_id": "req_example",
    }
    response = {"error": error}

    def handle(request: httpx.Request) -> httpx.Response:
        return httpx.Response(409, json=response, headers={"Request-Id": "req_example"})

    async def scenario() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            gateway = Contract(client)
            result = await gateway.create(_KEY, _OP, b"{}")
            assert result.status == "card_none_available"
            assert not result.data and result.request_id == "req_example"
            assert (await gateway.search(_KEY, _OP)).status == "unknown"
            assert (await gateway.get(_KEY, _ID)).status == "unknown"
            live = Contract(client, "production")
            token = SecretStr("sk_fixture_production")
            assert (await live.create(token, _OP, b"{}")).status == "unknown"

    asyncio.run(scenario())


def test_ambiguous_conflict_keeps_reservation_pending() -> None:
    error = {
        "type": "invalid_request_error",
        "code": "card_none_available",
        "message": "private",
        "request_id": "req_test",
    }
    body = {"error": error}
    responses = [
        httpx.Response(409, json=body, headers={"Idempotent-Replayed": "true"}),
        httpx.Response(409, json=body, headers={"Request-Id": "req_other"}),
        httpx.Response(409, json={**body, "id": _ID}),
        httpx.Response(409, text='{"error":{},' + json.dumps(body)[1:]),
        httpx.Response(503, json=body),
        *(
            httpx.Response(409, json={"error": {**error, **change}})
            for change in (
                {"type": "idempotency_error"},
                {"code": "idempotency_key_in_use"},
                {"code": "payment_already_changed"},
                {"request_id": ""},
                {"message": None},
            )
        ),
    ]

    async def scenario() -> None:
        transport = httpx.MockTransport(lambda _: responses.pop())
        async with httpx.AsyncClient(transport=transport) as client:
            for _ in range(len(responses)):
                result = await Contract(client).create(_KEY, uuid4(), b"{}")
                assert result.status == "unknown" and not result.data

    asyncio.run(scenario())


def test_unknown_result_or_reused_key_never_retried() -> None:
    outcomes = iter(
        [
            httpx.ReadTimeout("private"),
            httpx.Response(200, text="invalid"),
            httpx.Response(200, text='{"id":"a","id":"b"}'),
            httpx.Response(
                400,
                json={
                    "error": {
                        "code": "idempotency_key_reused",
                        "request_id": "bad value",
                    }
                },
            ),
            httpx.Response(429, headers={"Retry-After": "unparseable"}),
        ]
    )

    def handle(request: httpx.Request) -> httpx.Response:
        item = next(outcomes)
        if isinstance(item, Exception):
            raise item
        assert isinstance(item, httpx.Response)
        return item

    async def scenario() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            gateway = Contract(client)
            for status in (
                "unknown",
                "invalid_response",
                "invalid_response",
                "idempotency_key_reused",
                "rate_limited",
            ):
                r = await gateway.create(_KEY, _OP, b"{}")
                assert r.status == status and not r.data and not r.request_id
                if status == "rate_limited":
                    assert r.retry_after == 60

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("page", "status"),
    [
        ({"data": [], "has_more": False}, "ok"),
        ({"data": [], "has_more": True}, "invalid_response"),
        ({"data": [_PAYMENT], "has_more": False}, "ambiguous"),
        (
            {"data": [{**_PAYMENT, "id": "pay_duplicate"}], "has_more": False},
            "ambiguous",
        ),
        (
            {"data": [{**_PAYMENT, "livemode": True}], "has_more": False},
            "invalid_response",
        ),
        (
            {
                "data": [{**_PAYMENT, "reference": "other", "id": "pay_another"}],
                "has_more": False,
            },
            "ok",
        ),
        ({"data": [{}], "has_more": False}, "invalid_response"),
        ({"data": []}, "invalid_response"),
        (None, "unknown"),
    ],
)
def test_search_waits_for_last_page_and_rejects_duplicates(
    page: dict[str, Any] | None, status: str
) -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        p = request.url.params
        assert p["reference"] == str(_OP) and p["limit"] == "100"
        assert request.url.path == "/v1/payments" and request.method == "GET"
        if "starting_after" not in p:
            return httpx.Response(200, json={"data": [_PAYMENT], "has_more": True})
        assert p["starting_after"] == _ID
        return (
            httpx.Response(200, json=page) if page is not None else httpx.Response(503)
        )

    async def scenario() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            r = await Contract(client).search(_KEY, _OP)
            assert r.status == status and r.data == (_PAYMENT if status == "ok" else {})

    asyncio.run(scenario())


def test_empty_or_nonmatching_search_is_not_settlement() -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"data": [_PAYMENT], "has_more": False})

    async def scenario() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            r = await Contract(client).search(_KEY, uuid4())
            assert r.status == "not_found" and not r.data

    asyncio.run(scenario())


def test_production_requires_explicit_mode_and_no_test_helpers() -> None:
    config = _GATE.model_copy(update={"environment": "production"})
    body = payload(config, _ORIGIN, _OP, 100_000)
    result = {**_PAYMENT, "livemode": True}
    assert parse(result, _OP, 100_000) is None
    assert parse(_PAYMENT, _OP, 100_000, environment="production") is None
    assert parse(result, _OP, 100_000, environment="production")
    requests = []
    token = SecretStr("sk_fixture_production")

    def handle(request: httpx.Request) -> httpx.Response:
        assert request.headers["authorization"] == "Bearer " + token.get_secret_value()
        assert request.url.host == "a.bezanbecard.com"
        requests.append(request.url.path)
        if request.url.params:
            return httpx.Response(200, json={"data": [result], "has_more": False})
        return httpx.Response(200, json=_PAYMENT if request.method == "GET" else result)

    async def run() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            c = Contract(client, "production")
            for wrong in (
                _KEY,
                SecretStr("rk_test_example"),
                SecretStr("pk_synthetic"),
                SecretStr("rk_synthetic"),
            ):
                assert (await c.create(wrong, _OP, body)).status == "validation_error"
                assert (await c.get(wrong, _ID)).status == "validation_error"
            assert (await c.test_deposit(token, _ID, _OP)).status == "validation_error"
            assert (await c.test_deposit(_KEY, _ID, _OP)).status == "validation_error"
            assert not requests
            assert (await c.create(token, _OP, body)).status == "ok"
            assert (await c.get(token, _ID)).status == "invalid_response"
            assert (await c.search(token, _OP)).data == result
            assert (
                await c.for_environment("sandbox").search(token, _OP)
            ).status == "validation_error"
            assert len(requests) == 3

    asyncio.run(run())


def test_restricted_key_never_escalates_or_retries_a_missing_scope() -> None:
    restricted = SecretStr("rk_test_limited")
    paths = []

    def respond(request: httpx.Request) -> httpx.Response:
        assert (
            request.headers["authorization"]
            == "Bearer " + restricted.get_secret_value()
        )
        paths.append(request.url.path)
        if request.url.path.endswith(_ID):
            return httpx.Response(200, json=_PAYMENT)
        return httpx.Response(
            403, json={"error": {"message": "private", "code": "insufficient_scope"}}
        )

    async def scenario() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            gateway = Contract(client)
            for result in (
                await gateway.account(restricted),
                await gateway.create(restricted, _OP, b"{}"),
                await gateway.test_deposit(restricted, _ID, uuid4()),
            ):
                assert result.status == "forbidden" and not result.data
                assert "private" not in repr(result)
        assert paths == [
            "/v1/account",
            "/v1/payments",
            "/v1/payments/" + _ID,
            "/v1/test_helpers/deposits",
        ]

    asyncio.run(scenario())
