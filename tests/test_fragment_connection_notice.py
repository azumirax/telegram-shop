"""آزمون هشدار خصوصی اتصال با صف ساختگی و بدون ارسال."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.access import AccessPolicy
from app.appearance import Appearance, Message, validate_message
from app.fragment_connection_notice import CONNECTION_KIND, ConnectionNotices
from app.fragment_source.connection import Connection, Readiness, Unavailable
from app.shop import Shop
from app.ton_notices import Notice, _claim, render

OWNER, MANAGER = 101, 202


def _shop() -> tuple[MagicMock, AsyncMock]:
    shop = MagicMock(spec=Shop)
    shop.trial_owner_id = shop.owner_id = OWNER
    shop.engine = MagicMock()
    shop.lock_policy.return_value = AccessPolicy(OWNER, MANAGER)
    db = AsyncMock()
    shop.engine.begin.return_value.__aenter__.return_value = db
    return shop, db


def test_retry_same_event_after_unknown_commit() -> None:
    async def scenario() -> None:
        shop, db = _shop()
        notices = ConnectionNotices(shop)
        now = 10
        connection = Connection(
            timeout=1, spacing=1, rate_floor=1, clock=lambda: now, on_stop=notices
        )
        notices(Readiness.READY)
        await notices.flush()
        connection.authorize(expires_at=11)
        now = 11
        assert connection.state == Readiness.EXPIRED
        notices(Readiness.EXPIRED)
        shop.engine.begin.assert_not_called()
        shop.engine.begin.return_value.__aexit__.side_effect = [
            OSError("private"),
            False,
            False,
        ]
        with pytest.raises(Unavailable, match="^alert_unavailable$"):
            await notices.flush()
        await asyncio.gather(notices.flush(), notices.flush())
        first, retry = db.execute.await_args_list
        assert "ON CONFLICT DO NOTHING" in str(first.args[0])
        values = first.args[1]
        assert (
            values
            == retry.args[1]
            == {
                "event": values["event"],
                "actor": OWNER,
                "kind": "fragment_connection",
                "ref": "expired",
                "delay": 0,
            }
        )
        assert connection.state == Readiness.EXPIRED
        await notices.flush()
        assert db.execute.await_count == 2
        connection.authorize(expires_at=12)
        now = 12
        assert connection.state == Readiness.EXPIRED
        await notices.flush()
        assert db.execute.await_args.args[1]["event"] != values["event"]

    asyncio.run(scenario())


def test_owner_only_on_enqueue_and_claim() -> None:
    shop, db = _shop()
    shop.trial_owner_id = shop.owner_id = MANAGER
    notices = ConnectionNotices(shop)
    notices(Readiness.AUTH_REQUIRED)
    with pytest.raises(Unavailable, match="alert_unavailable"):
        asyncio.run(notices.flush())
    with pytest.raises(PermissionError):
        asyncio.run(_claim(shop))
    db.execute.assert_not_awaited()


def test_staging_customer_session_expiry_uses_owner_without_trial_access() -> None:
    shop, db = _shop()
    shop.trial_owner_id = 0
    shop.production_allowed = False
    notices = ConnectionNotices(shop, customer=True)
    notices(Readiness.EXPIRED)
    asyncio.run(notices.flush())
    assert db.execute.await_args.args[1]["actor"] == OWNER
    assert db.execute.await_args.args[1]["ref"] == "expired"


def test_monitor_detects_idle_expiry_even_on_error() -> None:
    async def scenario() -> None:
        shop, db = _shop()
        notices = ConnectionNotices(shop)
        now = 10
        connection = Connection(
            timeout=1, spacing=1, rate_floor=1, clock=lambda: now, on_stop=notices
        )
        connection.authorize(expires_at=11)
        with pytest.raises(OSError):
            async with notices.monitor(connection):
                now = 11
                raise OSError
        assert db.execute.await_args.args[1]["ref"] == "expired"
        async with notices.monitor(connection):
            pass
        db.execute.assert_awaited_once()

    asyncio.run(scenario())


@pytest.mark.parametrize("reason", ["ready", "private"])
def test_skip_invalid_queue_entry(reason: str) -> None:
    shop, db = _shop()
    row = SimpleNamespace(event="alert", kind=CONNECTION_KIND, reference=reason)
    db.execute.return_value = MagicMock()
    db.execute.return_value.one_or_none.return_value = row
    assert asyncio.run(_claim(shop)) is None
    assert "state='skipped'" in str(db.execute.await_args.args[0])
    assert db.execute.await_args.args[1] == {"event": "alert"}


@pytest.mark.parametrize(
    ("state", "reason"),
    [
        (Readiness.AUTH_REQUIRED, "ورود دوباره"),
        (Readiness.EXPIRED, "اعتبار نشست تمام شده"),
        (Readiness.LIMITED, "محدود"),
        (Readiness.DISRUPTED, "قطع"),
        (Readiness.UNKNOWN, "مشخص نیست"),
    ],
)
def test_rich_owner_alert(state: Readiness, reason: str) -> None:
    shop, db = _shop()
    row = SimpleNamespace(event="private", kind=CONNECTION_KIND, reference=state.value)
    db.execute.return_value = MagicMock()
    db.execute.return_value.one_or_none.return_value = row
    notice = asyncio.run(_claim(shop))
    assert notice is not None
    assert db.execute.await_count == 2
    assert db.execute.await_args.args[1] == {"actor": OWNER}
    view = render(Appearance(), notice, "https://panel.example/")
    assert view.blocks and len(view.blocks) == 2 and not view.keys
    assert reason in view.plain
    assert view.plain.endswith("سفارش‌های قبلی را دوباره پرداخت نکنید.")
    if state == Readiness.EXPIRED:
        assert view.plain == (
            "اتصال فرگمنت نیاز به بررسی دارد\n"
            "اعتبار نشست تمام شده. برای ادامه، ورود تلگرام و اتصال کیف را در مسیر خصوصی بررسی کنید. سفارش‌های قبلی را دوباره پرداخت نکنید."
        )
    for token in ("private", "https:", state.value, "href", str(OWNER)):
        assert token not in view.text + view.plain + str(view.blocks)


def test_editable_notice() -> None:
    appearance = Appearance()
    appearance.messages["fn_expired"] = Message(html="متن تازه", plain="متن تازه")
    notice = Notice("example", CONNECTION_KIND, "expired", 0, None)
    assert render(appearance, notice, "").plain.endswith("متن تازه")


def test_no_login_link_in_private_notification() -> None:
    for template in (
        '<a href="https://example.org/">ورود</a>',
        "t.me/sample",
        "example.org",
    ):
        with pytest.raises(ValueError, match="پیوند"):
            validate_message(
                "fn_auth", Message(html=template, plain="ورود", custom_plain=True)
            )
    with pytest.raises(ValueError, match="پیوند"):
        validate_message(
            "fn_expired", Message(html="ورود", plain="t.me/demo", custom_plain=True)
        )
    validate_message("fn_connection", Message(html="<b>اتصال</b>", plain="اتصال"))


@pytest.mark.parametrize(
    ("cause", "expected"),
    [("market_rate", "نرخ روز تون"), ("market_low", "موجودی آزاد")],
)
def test_private_market_alert(cause: str, expected: str) -> None:
    shop, db = _shop()
    row = SimpleNamespace(event="private", kind=CONNECTION_KIND, reference=cause)
    db.execute.return_value = MagicMock()
    db.execute.return_value.one_or_none.return_value = row
    notice = asyncio.run(_claim(shop))
    assert notice and db.execute.await_args.args[1] == {"actor": OWNER}
    view = render(Appearance(), notice, "https://panel.example/")
    assert expected in view.plain and not view.keys
    assert all(token not in view.plain for token in ("private", cause, str(OWNER)))


def test_private_customer_completion_has_only_support() -> None:
    app = Appearance()
    notice = Notice(
        "done",
        "fragment_done",
        "private",
        1,
        42,
        buyer=101,
        support="https://t.me/example",
    )
    view = render(app, notice, "https://example.org/admin")
    assert view.plain == "سفارش شما انجام شد"
    assert len(view.keys) == 1 and view.keys[0][0].url == notice.support
    fallback = render(
        app, Notice("done", "fragment_done", "private", 1, 42, buyer=101), ""
    )
    assert fallback.plain == view.plain + "\n" + app.buttons["support"].label
    assert not fallback.keys
