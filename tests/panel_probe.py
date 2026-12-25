"""آزمون درون کانتینر API با دادهٔ ساختگی و سرویس‌های محلی Compose."""

import asyncio
import json
import sys
from collections.abc import Mapping
from http.cookiejar import CookieJar
from typing import Any
from urllib.error import HTTPError
from urllib.request import HTTPCookieProcessor, ProxyHandler, Request, build_opener

from app.bot.dialog import Dialog
from app.bot.telegram import reply
from app.bot.views import render
from app.config import Settings
from app.shop import ConflictError, Snapshot

ORIGIN = "http://127.0.0.1:8765"
API = "http://127.0.0.1:8000/api/"


class Browser:
    def __init__(self) -> None:
        self.cookies = CookieJar()
        self.http = build_opener(ProxyHandler({}), HTTPCookieProcessor(self.cookies))
        self.csrf = ""

    def call(
        self, path: str, data: Mapping[str, object] | None = None, expected: int = 200
    ) -> dict[str, Any]:
        headers = {"Origin": ORIGIN, "Content-Type": "application/json"}
        if self.csrf:
            headers["X-CSRF-Token"] = self.csrf
        payload = json.dumps(data).encode() if data is not None else None
        req = Request(API + path, data=payload, headers=headers)
        try:
            response = self.http.open(req, timeout=8)
        except HTTPError as error:
            with error:
                assert error.code == expected, (path, error.code, expected)
                if expected == 429:
                    assert 1 <= int(error.headers["Retry-After"]) <= 300
                return {}
        with response:
            assert response.status == expected, (path, response.status, expected)
            assert response.headers["Cache-Control"] == "no-store"
            if expected == 204:
                return {}
            result: dict[str, Any] = json.load(response)
            return result

    def login(self, username: str, password: str) -> dict[str, Any]:
        state = self.call("login", {"username": username, "password": password})
        assert len(self.cookies) == 1
        self.csrf = state["csrf"]
        assert self.csrf
        return state

    def logout(self) -> None:
        cookie = next(iter(self.cookies))
        self.call("logout", {}, 204)
        assert len(self.cookies) == 0
        self.cookies.set_cookie(cookie)
        self.call("session", expected=401)


async def concurrent_changes(settings: Settings, tag: str) -> Snapshot:
    engine = settings.engine()
    try:
        shop = settings.shop(engine)
        assert shop is not None
        initial = await shop.snapshot()
        reason = f"race-{tag}"
        results = await asyncio.gather(
            shop.change_name(101, initial.revision, f"first-{tag}", reason),
            shop.change_name(101, initial.revision, f"second-{tag}", reason),
            return_exceptions=True,
        )
        assert sum(isinstance(r, ConflictError) for r in results) == 1
        current = await shop.snapshot()
        assert results.count(current) == 1
        assert current.revision == initial.revision + 1
        assert (await shop.history(101, q=reason))["total"] == 1

        appearance = current.appearance.model_copy(deep=True)
        appearance.buttons["guide"].title = f"راهنما {tag}"
        return await shop.change_appearance(202, current.revision, appearance, "")
    finally:
        await engine.dispose()


def exercise(settings: Settings, tag: str) -> None:
    owner, manager = Browser(), Browser()
    owner.call("session", expected=401)
    owner.call("customers", expected=401)
    owner.call("identity", expected=401)
    initial = owner.login("owner", "syntheticOwnerTest")
    assert initial["role"] == "owner" and initial["manager"]["grants"] == []
    limited = manager.login("manager", "syntheticManagerTest")
    assert limited["role"] == "manager" and limited["permissions"] == []
    assert limited["manager"] is None and limited["appearance"] is None
    manager.call("history", expected=403)
    grants = ["settings.view", "settings.edit", "history.view", "appearance.manage"]
    update = {"revision": initial["revision"], "reason": tag, "grants": grants}
    manager.call("grants", update, 403)
    owner.csrf = manager.csrf
    owner.call("grants", update, 403)
    owner.csrf = initial["csrf"]
    owner.call("grants", update)
    assert sorted(manager.call("session")["permissions"]) == sorted(grants)

    for path in (
        "rules",
        "customers",
        "journal",
        "reconciliation",
        "deposits",
        "rules/history",
    ):
        manager.call(path, expected=403)
        assert owner.call(path)
    for name in ("sms", "gateway"):
        path = "providers/" + name
        manager.call(path, expected=403)
        provider = owner.call(path)
        assert "api_key" not in provider and not provider["enabled"]
        manager.call(
            path + "/test", {"revision": 0, "confirmed": True, "reason": tag}, 403
        )
    path = "deposits/00000000-0000-0000-0000-000000000000/receipt"
    manager.call(path, expected=403)
    owner.call(path, expected=404)
    manager.call("credit-info?user_id=101", expected=403)
    manager.call("identity", expected=403)
    assert not owner.call("identity")["items"]
    sample = {"id": 1, "revision": 1, "kind": "card"}
    owner.call("identity/media", {**sample, "kind": "pan"}, 422)
    owner.csrf = manager.csrf
    owner.call("identity/media", sample, 403)
    owner.csrf = initial["csrf"]
    rules = owner.call("rules")
    assert rules["rules"]["phone_limit"] == 650_000
    assert rules["rules"]["full_limit"] == 10_000_000
    policy = {**rules, "confirmed": True, "reason": tag}
    manager.call("rules", policy, 403)
    owner.csrf = manager.csrf
    owner.call("rules", policy, 403)
    owner.csrf = initial["csrf"]
    owner.call("rules", {**policy, "confirmed": False}, 422)
    mixed = {**rules["rules"], "phone_limit": 200_000, "notify_reviewers": False}
    owner.call("rules", {**policy, "rules": mixed, "reason": ""}, 422)
    owner.call("customers?size=999", expected=422)
    edited = asyncio.run(concurrent_changes(settings, tag))
    state = manager.call("session")
    assert state["revision"] == edited.revision
    assert state["appearance"]["buttons"]["guide"]["title"] == f"راهنما {tag}"
    rename = {
        "revision": edited.revision,
        "shop_name": f"فروشگاه {tag}",
        "reason": "",
    }
    renamed = manager.call("settings", rename)
    manager.call("settings", rename, 409)
    query = f"history?q={tag}&source=web&kind=settings&role=manager&days=1"
    history = manager.call(query)
    assert history["total"] == 1
    event = history["items"][0]
    assert event["revision"] == renamed["revision"]
    assert event["actor"] == state["name"] and event["reason"] == rename["reason"]
    assert event["before"] == edited.shop_name and event["after"] == rename["shop_name"]
    assert manager.call(query.replace("web", "telegram"))["total"] == 0
    assert manager.call(f"history?q={tag}&source=telegram")["total"] == 1

    revoked = owner.call(
        "grants", {"revision": renamed["revision"], "reason": tag, "grants": []}
    )
    forbidden = {**rename, "shop_name": "نام غیرمجاز"}
    manager.call("settings", forbidden, 403)
    manager.call("settings", {**forbidden, "revision": revoked["revision"]}, 403)
    manager.call("history", expected=403)
    assert manager.call("session")["permissions"] == []
    assert owner.call("session")["revision"] == revoked["revision"]
    assert owner.call(f"history?q={tag}")["total"] == 5
    manager.logout()
    owner.logout()

    anonymous = Browser()
    credentials = {"username": f"unknown{tag}", "password": "wrong"}
    for _ in range(5):
        anonymous.call("login", credentials, 401)
    anonymous.call("login", credentials, 429)


async def verify_menu(tag: str, settings: Settings) -> None:
    engine = settings.engine()
    try:
        shop = settings.shop(engine)
        assert shop is not None
        state = await shop.snapshot()
        keyboard = reply(state.appearance, False, False)
        assert any(
            f"راهنما {tag}" in button.text
            for row in keyboard.keyboard
            for button in row
        )
        assert tag in render(Dialog(), state, 303, "سارا", "").text
    finally:
        await engine.dispose()


def verify(tag: str) -> None:
    owner = Browser()
    state = owner.login("owner", "syntheticOwnerTest")
    assert state["shop_name"] == f"فروشگاه {tag}"
    assert state["appearance"]["buttons"]["guide"]["title"] == f"راهنما {tag}"
    assert state["manager"]["grants"] == []
    assert owner.call(f"history?q={tag}")["total"] == 5
    owner.logout()


if __name__ == "__main__":
    config = Settings()
    assert config.environment == "test" and config.panel_origin == ORIGIN
    assert (config.owner_id, config.manager_id) == (101, 202)
    if sys.argv[1] == "exercise":
        exercise(config, sys.argv[2])
    else:
        assert sys.argv[1] == "verify"
        verify(sys.argv[2])
        asyncio.run(verify_menu(sys.argv[2], config))
