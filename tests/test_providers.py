import asyncio
from collections.abc import Callable

import httpx
import pytest
from pydantic import SecretStr, ValidationError

from app.provider_api import ProviderChange
from app.providers import GatewayConfig
from app.sms_ir import SmsClient, SmsPolicy, Template


def _templates(
    handle: Callable[[httpx.Request], httpx.Response],
) -> tuple[str, list[Template]]:
    async def run() -> tuple[str, list[Template]]:
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handle), follow_redirects=True
        ) as client:
            return await SmsClient(SecretStr("test-only"), client).templates(
                SmsPolicy(template_id=2)
            )

    return asyncio.run(run())


def test_template_discovery_paginates_without_sending_or_exposing_content() -> None:
    pages = []

    def handle(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        assert request.url.host == "api.sms.ir" and request.url.path == "/v1/templates"
        assert (
            request.headers["Accept"]
            == request.headers["Content-Type"]
            == "application/json"
        )
        assert request.headers["X-API-KEY"] == "test-only" and "test-only" not in str(
            request.url
        )
        assert request.url.params["PageSize"] == "100"
        page = int(request.url.params["PageNumber"])
        pages.append(page)
        return httpx.Response(
            200,
            json={
                "Status": 1,
                "Data": {
                    "TotalCount": 2,
                    "Items": [
                        {
                            "TemplateId": page,
                            "Status": 2,
                            "Type": page - 1,
                            "Text": "private #CODE#",
                        }
                    ],
                },
            },
        )

    assert _templates(handle) == ("ok", [Template(id=2, parameters=("CODE",))])
    assert pages == [1, 2]


@pytest.mark.parametrize(
    ("kind", "status", "param", "expected"),
    [
        (1, 1, "CODE", "template_pending"),
        (1, 3, "CODE", "template_rejected"),
        (2, 2, "CODE", "template_invalid"),
        (True, 2, "CODE", "template_invalid"),
        (1, 2, "Code", "template_invalid"),
        (1, 2, "#CODE#", "ok"),
        (1, 2, "a b", "template_invalid"),
    ],
)
def test_template_validation(kind: int, status: int, param: str, expected: str) -> None:
    def handle(_: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "status": 1,
                "data": [
                    {
                        "id": 2,
                        "status": status,
                        "type": kind,
                        "parameters": [{"name": param}],
                    }
                ],
            },
        )

    result, templates = _templates(handle)
    assert result == expected
    if type(kind) is not int or status != 2 or kind != 1:
        assert not templates


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        (400, "validation_error"),
        (401, "unauthenticated"),
        (403, "forbidden"),
        (429, "rate_limited"),
        (500, "unknown"),
        (200, "invalid_response"),
        (307, "unknown"),
    ],
)
def test_check_never_redirects_or_returns_server_text(
    status: int, expected: str
) -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "api.sms.ir"
        return httpx.Response(
            status, headers={"location": "https://other.invalid"}, text="private"
        )

    assert _templates(handle) == (expected, [])


def test_incomplete_templates_cannot_pass() -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.params["PageNumber"] == "1":
            return httpx.Response(
                200,
                json={
                    "status": 1,
                    "totalCount": 2,
                    "data": [
                        {
                            "templateId": 2,
                            "status": 2,
                            "type": 1,
                            "parameters": ["CODE"],
                        }
                    ],
                },
            )
        raise httpx.ReadTimeout("private")

    assert _templates(handle) == ("unknown", [])


@pytest.mark.parametrize(
    "url",
    [
        "http://shop.invalid/cb",
        "https://shop.invalid.example/cb",
        "https://name@shop.invalid/cb",
        "https://shop.invalid/cb?t=test",
        "https://shop.invalid/cb#x",
        "https://shop.invalid/%2f",
        "https://shop.invalid/../cb",
        "https://shop.invalid//cb",
    ],
)
def test_payment_urls_are_confined_to_panel(url: str) -> None:
    with pytest.raises(ValueError):
        GatewayConfig(callback_url=url).validate_origin("https://shop.invalid")


def test_no_web_credentials_or_unknown_fields() -> None:
    fields = {
        "revision": 0,
        "confirmed": True,
        "reason": "test",
        "enabled": False,
        "sms": {},
    }
    assert ProviderChange.model_validate(fields).confirmed
    for key in ("api_key", "return_secret", "webhook_secret"):
        for value in ("", None, "secret-key"):
            with pytest.raises(ValidationError) as caught:
                ProviderChange.model_validate({**fields, key: value})
            assert "secret-key" not in str(caught.value)
    invalid_values: list[dict[str, object]] = [
        {"confirmed": False},
        {"enabled": "true"},
        {"revision": True},
        {"domain": "x"},
    ]
    for invalid in invalid_values:
        with pytest.raises(ValidationError):
            ProviderChange.model_validate({**fields, **invalid})


def test_probe_without_change_needs_no_reason() -> None:
    from app.provider_api import TestRequest as Check

    assert Check.model_validate({"confirmed": True, "revision": 1}).reason == ""
    with pytest.raises(ValidationError):
        ProviderChange.model_validate(
            {"confirmed": True, "enabled": False, "revision": 1, "gateway": {}}
        )
    with pytest.raises(ValidationError):
        GatewayConfig.model_validate({"environment": "live"})


@pytest.mark.parametrize(
    "livemode, status",
    [(False, "invalid_response"), (True, "ok"), (None, "invalid_response")],
)
def test_production_account_checked_by_mode(livemode: bool | None, status: str) -> None:
    from app.providers import check_account

    async def run() -> None:
        def handle(req: httpx.Request) -> httpx.Response:
            assert req.method == "GET" and req.url.path == "/v1/account"
            return httpx.Response(
                200,
                json={
                    "object": "account",
                    "id": "acct_real",
                    "status": "active",
                    "livemode": livemode,
                    "capabilities": {"api": True},
                },
            )

        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as c:
            result = await check_account(
                c,
                SecretStr("sk_fixture_production"),
                GatewayConfig(environment="production"),
            )
            assert result[0] == status
            assert result[1] == ("acct_real" if status == "ok" else "")

    asyncio.run(run())


@pytest.mark.parametrize("livemode", [False, True, 0, None])
def test_restricted_key_requires_sandbox_account(livemode: bool | int | None) -> None:
    from app.providers import check_account

    async def run() -> None:
        def handle(req: httpx.Request) -> httpx.Response:
            assert req.method == "GET" and req.url.path == "/v1/account"
            return httpx.Response(
                200,
                json={
                    "object": "account",
                    "id": "acct_sandbox",
                    "status": "active",
                    "livemode": livemode,
                    "capabilities": {"api": True},
                },
            )

        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as c:
            result = await check_account(
                c, SecretStr("rk_test_example"), GatewayConfig()
            )
            assert result == (
                ("ok", "acct_sandbox", 0)
                if livemode is False
                else ("invalid_response", "", 0)
            )

    asyncio.run(run())


@pytest.mark.parametrize("result", [None, "template_rejected", "forbidden"])
def test_failed_recheck_blocks_new_sms(result: str | None) -> None:
    from unittest.mock import AsyncMock, Mock, patch

    from app.phone import PhoneResult
    from app.providers import PanelSms, sms_enabled
    from app.rules import Policy, Rules

    async def run() -> None:
        row = {
            "enabled": True,
            "key_id": 1,
            "last_test_result": result,
            "throttled": False,
        }
        policy = SmsPolicy(template_id=2)
        db = AsyncMock()
        with (
            patch(
                "app.providers.load_policy", return_value=Policy(1, Rules(sms=policy))
            ),
            patch("app.providers._load", return_value=row),
            patch("app.providers.decrypt_key") as decrypt,
        ):
            sender = PanelSms(
                AsyncMock(), SecretStr("12" * 32), AsyncMock(spec=httpx.AsyncClient)
            )
            assert await sender.prepare(db, policy) == PhoneResult.DISABLED
            decrypt.assert_not_called()
            db.execute.return_value = Mock()
            db.execute.return_value.mappings.return_value.one.return_value = row
            assert not await sms_enabled(db)

    asyncio.run(run())


def test_readiness_checks_production_profile_and_actual_top_up_routes() -> None:
    from unittest.mock import AsyncMock, patch

    from app.cards import EMPTY
    from app.config import Settings
    from app.providers import endpoints
    from app.rules import Method, Rules
    from app.sales_admin import _funding

    async def run() -> None:
        settings = Settings.model_validate(
            {
                "environment": "test",
                "db_password": "x" * 32,
                "redis_password": "y" * 32,
                "phone_ready": "true",
                "panel_origin": "https://shop.invalid",
            }
        )
        rules = Rules(
            sms=SmsPolicy(template_id=2),
            methods=(Method.CARD, Method.GATEWAY),
            minimum=1_000,
            maximum=200_000,
        )
        active = {
            "enabled": True,
            "key_id": 1,
            "last_test_result": "ok",
            "throttled": False,
        }
        sandbox = {
            **active,
            "gateway": {"environment": "sandbox", "merchant": "acct_test"},
        }
        standby = {
            **active,
            "enabled": False,
            "gateway": {"environment": "production"},
            "key_id": None,
            "return_id": None,
            "webhook_id": None,
            "last_test_result": None,
        }
        with (
            patch(
                "app.sales_admin._load", side_effect=[active, sandbox, standby]
            ) as load,
            patch("app.sales_admin.destination", return_value=EMPTY),
        ):
            flagged = await _funding(AsyncMock(), settings, rules)
            assert load.await_args and load.await_args.kwargs["standby"]
            assert flagged["phone"] == [] and flagged["card"] == ["card"]
            assert flagged["deposit"] == ["method"]
            assert set(flagged["gateway"]) == {
                "disabled",
                "environment",
                "return_key",
                "webhook",
                "test",
                "api_key",
                "merchant",
                "https",
            }
            assert "acct_" not in str(flagged)

        config = endpoints(
            GatewayConfig(environment="production", merchant="acct_demo"),
            settings.panel_origin,
        )
        live = {
            **active,
            "gateway": config.model_dump(),
            "return_id": 2,
            "webhook_id": 3,
        }
        only_gateway = rules.model_copy(update={"methods": (Method.GATEWAY,)})
        with patch("app.sales_admin._load", side_effect=[active, live] * 3):
            ready = await _funding(AsyncMock(), settings, only_gateway)
            assert ready["gateway"] == ready["deposit"] == []
            assert ready["card"] == ["disabled"]
            stale = settings.model_copy(update={"panel_origin": "https://new.invalid"})
            assert (await _funding(AsyncMock(), stale, only_gateway))["gateway"] == [
                "https"
            ]
            small = only_gateway.model_copy(
                update={"phone_limit": 100, "full_limit": 500}
            )
            assert (await _funding(AsyncMock(), settings, small))["gateway"] == [
                "limits"
            ]

    asyncio.run(run())
