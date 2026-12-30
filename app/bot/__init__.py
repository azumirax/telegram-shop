"""Dedicated aiogram poller. All authorization derives from fresh server snapshots."""

import asyncio
import logging
import secrets
import time
from contextlib import suppress

from aiogram import Bot, Dispatcher
from aiogram.exceptions import TelegramAPIError, TelegramRetryAfter
from aiogram.types import CallbackQuery, Message, Update
from pydantic import SecretStr, ValidationError
from redis.asyncio import Redis
from redis.exceptions import RedisError
from sqlalchemy.exc import SQLAlchemyError

from app import wallet
from app.appearance import CUSTOMER, Appearance, system
from app.bot import finance, service_management, ton_customer, ton_management
from app.bot.customer import CustomerFlow, is_form, step
from app.bot.dialog import CUSTOMER_PAGES, Dialog, can_edit, can_open_web, labels, staff
from app.bot.telegram import deposit_progress, display, remove, same_channel_buttons
from app.bot.views import View, render, unavailable
from app.cards import EMPTY, Card
from app.channels import serve_checks
from app.customers import Confirmation
from app.fragment_dispatch import MarketPort
from app.gateway import BezanCard
from app.identity import Identity
from app.phone import PhoneVerification
from app.shop import ConflictError, Shop, Snapshot, pledge_changed
from app.ton_runtime import TonRuntime

logger = logging.getLogger(__name__)
_NO_KEY = SecretStr("")
INVALID = {
    key: "invalid_" + key
    for key in (
        "title",
        "icon",
        "icon_preview",
        "fallback",
        "message",
        "plain",
        "preview",
    )
}


def _navigate(d: Dialog, msg: Message, snap: Snapshot, actor: int) -> bool:
    """Resolve a fresh entry point before interpreting text as draft input."""
    text = (msg.text or "").strip()
    if text == "/start":
        d.start()
        return True
    editor = can_edit(snap, actor)
    commands = labels(snap.appearance, staff(snap, actor), editor=editor)
    page = (
        "appearance"
        if text in {"/appearance", "/start appearance"}
        else commands.get(text)
    )
    if not page:
        return False
    # Keep the previous ID only in the snapshot until the replacement is delivered.
    d.active = 0
    if page == "appearance" and editor:
        d.start("manage")
        d.goto("settings")
        d.goto("appearance")
    else:
        d.start("denied" if page == "appearance" else page)
    return True


def _message(d: Dialog, msg: Message, snap: Snapshot) -> bool:
    """Return true only for accepted temporary input, never arbitrary chat content."""
    text = (msg.text or "").strip()
    if text in d.previous_labels:
        d.start()
        d.hint = "stale"
    elif text in {"/back", "/cancel"} and d.page != "uncertain":
        d.act(text[1:], snap.appearance)
    elif (
        d.page == "preview" and d.draft and not pledge_changed(snap.appearance, d.draft)
    ):
        d.hint = "choose_menu"
    elif d.page in {
        "title",
        "icon",
        "icon_preview",
        "fallback",
        "message",
        "plain",
        "preview",
    }:
        d.input(msg)
        return bool(text)
    elif d.page != "uncertain":
        d.start()
        d.hint = "choose_menu"
    return False


def _revoked(d: Dialog, snap: Snapshot, actor: int) -> bool:
    return (
        (d.editing and not can_edit(snap, actor))
        or (d.page in {"ton_admin", "service_admin"} and actor != snap.policy.owner_id)
        or (d.page in {"manage", "settings"} and not staff(snap, actor))
        or (d.page == "panel" and not can_open_web(snap, actor))
    )


async def _answer(bot: Bot, cb: CallbackQuery, text: str = "") -> None:
    # Older editable notices could be longer than Telegram's toast limit.
    with suppress(TelegramAPIError, OSError):
        await bot.answer_callback_query(cb.id, text=text[:200] or None)


def _issued(view: View) -> list[str]:
    return [
        item.action
        for row in view.keys
        for item in row
        if not item.url and not item.copy_value
    ]


class Worker:
    def __init__(
        self,
        shop: Shop,
        cache: Redis,
        panel_url: str,
        *,
        phone: PhoneVerification | None = None,
        card: Card | None = None,
        identity: Identity | None = None,
        data_key: SecretStr = _NO_KEY,
        gateway: BezanCard | None = None,
        ton: TonRuntime | None = None,
        market: MarketPort | None = None,
        live_market: MarketPort | None = None,
    ) -> None:
        self.customer = CustomerFlow(
            shop,
            phone,
            card or EMPTY,
            identity,
            data_key,
            gateway,
            ton,
            market,
            live_market,
        )
        self._last_appearance: Appearance | None = None
        self.shop = shop
        self.cache = cache
        self.panel_url = panel_url
        # One poller. Bounded lock striping preserves order without per-user growth.
        self._locks = [asyncio.Lock() for _ in range(256)]
        self._deposit_reads: set[int] = set()
        self._invoice_changed = asyncio.Event()
        self._indicators: set[tuple[int, int]] = set()

    async def handle(
        self, event: Message | CallbackQuery, bot: Bot, event_update: Update
    ) -> None:
        user = event.from_user
        msg = event if isinstance(event, Message) else event.message
        if (
            not msg
            or not user
            or user.is_bot
            or msg.chat.type != "private"
            or msg.chat.id != user.id
            or user.id <= 0
        ):
            return
        actor = user.id
        prefix = f"tg:{bot.id}:"
        if isinstance(event, CallbackQuery) and (event.data or "").partition(":")[
            2
        ] in {"ton_check_deposit", "ton_follow"}:
            # Answer the tap even if another operation already owns the chat lock.
            with suppress(TimeoutError):
                async with asyncio.timeout(2):
                    await _answer(bot, event)
            if actor in self._deposit_reads:
                return
            self._deposit_reads.add(actor)
            try:
                await self._deposit_read(bot, event, prefix, event_update.update_id)
            except (
                RedisError,
                SQLAlchemyError,
                TelegramAPIError,
                OSError,
                ValidationError,
            ):
                logger.warning("Deposit status unavailable")
            finally:
                self._deposit_reads.discard(actor)
                self._indicators.discard((actor, msg.message_id))
            return
        async with self._locks[actor % len(self._locks)]:
            try:
                if not await self.cache.set(
                    prefix + "seen:" + str(event_update.update_id),
                    "1",
                    nx=True,
                    ex=86400,
                ):
                    if isinstance(event, CallbackQuery):
                        await _answer(bot, event)
                    return
                await self._process(
                    bot, event, actor, user.first_name, prefix + "chat:" + str(actor)
                )
            except (SQLAlchemyError, RedisError):
                logger.warning("Bot store unavailable")
                if isinstance(event, CallbackQuery):
                    await _answer(
                        bot, event, system(self._last_appearance, "unavailable")
                    )
                else:
                    with suppress(TelegramAPIError, TimeoutError):
                        await bot.send_message(
                            actor, system(self._last_appearance, "unavailable")
                        )
            except (TelegramAPIError, OSError):
                # A network failure does not establish non-delivery. Never resend.
                logger.warning("Telegram request failed; delivery may be unknown")
            except (ValueError, KeyError, TypeError) as exc:
                # Avoid framework tracebacks containing private request data.
                logger.error("Bot update failed (%s)", type(exc).__name__)

    async def _deposit_read(
        self, bot: Bot, cb: CallbackQuery, prefix: str, update_id: int
    ) -> None:
        actor = cb.from_user.id
        key = prefix + "chat:" + str(actor)
        lock = self._locks[actor % len(self._locks)]
        nonce, _, cmd = (cb.data or "").partition(":")
        async with lock:
            if not await self.cache.set(
                prefix + "seen:" + str(update_id), "1", nx=True, ex=86400
            ):
                return
            raw = await self.cache.get(key)
            if not raw:
                return
            previous = Dialog.model_validate_json(raw)
            if not (
                cb.message
                and previous.active
                and cb.message.message_id == previous.active
                and nonce
                and nonce == previous.nonce
                and cmd in previous.issued
                and previous.page == "ton"
                and previous.ton_id
                and previous.ton_step in {"invoice", "checking", "late", "review"}
            ):
                return
            if previous.ton_step == "checking" and not await self.cache.set(
                key + ":ton:retry:" + previous.ton_id.hex, "1", nx=True, ex=3
            ):
                return
            try:
                async with asyncio.timeout(4):
                    snap = await self.shop.snapshot()
            except (SQLAlchemyError, OSError):
                # This generic message discloses no cached balance or address.
                app = self._last_appearance or Appearance()
                previous.active = await display(
                    bot, actor, ton_customer.read_error(app, cmd), previous
                )
                previous.issued = [k for k in previous.issued if k in {cmd, "ton_back"}]
                await self._remember(key, previous)
                return
            if previous.revision != snap.revision:
                d = previous.model_copy(deep=True)
                d.start("home")
                d.hint = "stale"
                await self._show(
                    bot, actor, cb.from_user.first_name, key, d, previous, snap
                )
                return
            delay = 0
            visible_until = 0.0
            started = time.time()
            try:
                progress = deposit_progress(cb, snap.appearance)
                if progress:
                    self._indicators.add((actor, previous.active))
                    async with asyncio.timeout(2):
                        await bot.edit_message_text(
                            chat_id=actor,
                            message_id=previous.active,
                            rich_message=progress,
                            parse_mode=None,
                        )
                    visible_until = time.monotonic() + 1 + secrets.randbelow(501) / 1000
            except TelegramRetryAfter as err:
                delay = err.retry_after
            except (ValidationError, TelegramAPIError, OSError):
                # Best effort only. Never send a separate progress message.
                logger.info("Skipped deposit indicator")

        # No Telegram edits inside a customer transaction. Navigation stays available.
        d = previous.model_copy(deep=True)
        name = cb.from_user.first_name
        try:
            async with asyncio.timeout(8):
                view = await self.customer.render(bot, actor, name, d, snap, cmd, None)
        except (SQLAlchemyError, OSError):
            d = previous.model_copy(deep=True)
            view = ton_customer.read_error(snap.appearance, cmd)
        if view is None:
            return
        if (remaining := visible_until - time.monotonic()) > 0:
            await asyncio.sleep(remaining)
        for attempt in range(2):
            if delay:
                await asyncio.sleep(delay)
            async with lock:
                if await self.cache.get(key) != raw:
                    return
                # The deadline may have passed during loading or a Telegram retry.
                if started < d.ton_refresh <= time.time():
                    view = await self.customer.render(
                        bot, actor, name, d, snap, cmd, None
                    )
                    if view is None:
                        return
                try:
                    await self._show(
                        bot, actor, name, key, d, previous, snap, cmd, prepared=view
                    )
                    return
                except TelegramRetryAfter as err:
                    if attempt:
                        raise
                    delay = err.retry_after

    async def _remember(self, key: str, d: Dialog) -> None:
        active = d.page == "ton" and d.ton_step in {"invoice", "checking"}
        if not active:
            d.ton_expires = d.ton_refresh = 0
        lifetime = 3600 + max(0, int(d.ton_expires - time.time()))
        await self.cache.set(key, d.model_dump_json(exclude_defaults=True), ex=lifetime)
        if active:
            self._invoice_changed.set()

    async def _tick(
        self, bot: Bot, actor: int, *, restarting: bool = False
    ) -> float | None:
        """One active private trial page, persisted with the existing Redis AOF dialog."""
        key = f"tg:{bot.id}:chat:{actor}"
        async with self._locks[actor % len(self._locks)]:
            raw = await self.cache.get(key)
            if not raw:
                return None
            d = Dialog.model_validate_json(raw)
            if not (
                d.active
                and d.page == "ton"
                and d.ton_id
                and d.ton_step in {"invoice", "checking"}
            ):
                return None
            if not restarting and (delay := d.ton_refresh - time.time()) > 0:
                return delay
            if actor in self._deposit_reads:
                return 0.25
            snap = await self.shop.snapshot()
            if actor != snap.policy.owner_id or actor != self.shop.trial_owner_id:
                return None
            # Never create a new message, reissue a payment or change the keyboard anchor.
            cmd = "ton_check_deposit" if d.ton_step == "checking" else ""
            view = await self.customer.render(bot, actor, "", d, snap, cmd, None)
            if (
                not view
                or d.page != "ton"
                or d.ton_step
                not in {"invoice", "checking", "late", "review", "credited"}
                or not d.active
                or await self.cache.get(key) != raw
            ):
                return 15
            d.revision = snap.revision
            d.issued = _issued(view)
            # Keep the nonce for the same actions, including recovery of an interrupted edit.
            await display(bot, actor, view, d, retry_delay=False, edit_only=True)
            await self._remember(key, d)
            return max(0.05, d.ton_refresh - time.time()) if d.ton_refresh else None

    async def countdown(self, bot: Bot) -> None:
        # Only the trial owner can issue TON invoices. No scans or per-invoice timers.
        actor = self.shop.trial_owner_id
        restarting = True
        while actor:
            self._invoice_changed.clear()
            try:
                delay = await self._tick(bot, actor, restarting=restarting)
                restarting = False
            except TelegramRetryAfter as error:
                await asyncio.sleep(max(1, error.retry_after))
                continue
            except (TelegramAPIError, SQLAlchemyError, RedisError, ValueError, OSError):
                logger.warning("Invoice display refresh unavailable")
                delay = 10
            with suppress(TimeoutError):
                await asyncio.wait_for(self._invoice_changed.wait(), delay)

    async def _commit(
        self, key: str, d: Dialog, actor: int, snap: Snapshot
    ) -> Snapshot:
        assert d.draft is not None
        d.page = "uncertain"
        d.reason = d.reason.strip()
        # Consume the save action durably before calling the transactional service.
        await self._remember(key, d)
        try:
            snap = await self.shop.change_appearance(
                actor, d.revision, d.draft, d.reason
            )
        except (PermissionError, ConflictError):
            snap = await self.shop.snapshot()
            if not can_edit(snap, actor):
                d.start("denied")
            else:
                d.start("appearance")
                d.hint = "edit_conflict"
        except ValueError:
            d.page = "confirm" if d.reason else "preview"
            d.hint = "edit_failed"
        except (SQLAlchemyError, OSError, TimeoutError):
            logger.warning("Appearance commit result pending")
        else:
            d.saved()
        return snap

    async def _process(
        self, bot: Bot, event: Message | CallbackQuery, actor: int, name: str, key: str
    ) -> None:
        raw = await self.cache.get(key)
        try:
            d = Dialog.model_validate_json(raw) if raw else Dialog()
        except ValidationError:
            d = Dialog()
        try:
            snap = await self.shop.snapshot()
        except (SQLAlchemyError, OSError):
            # Only a public read can be retried. No cached privilege authorizes a write.
            if isinstance(event, CallbackQuery):
                await _answer(bot, event, system(self._last_appearance, "unavailable"))
            else:
                selection = d.previous_labels.get(event.text or "", "")
                if selection in CUSTOMER:
                    old_menu, d.active = d.active, 0
                    d.start("unavailable")
                    d.recovery = selection
                    d.nonce = secrets.token_urlsafe(9)
                    d.active = await display(
                        bot, actor, unavailable(self._last_appearance), d
                    )
                    await self._remember(key, d)
                    await remove(bot, actor, old_menu, inline_menu=True)
                else:
                    if d.page in {
                        "kyc",
                        "contact",
                        "otp",
                        "finance",
                        "ton",
                        "ton_admin",
                        "service_admin",
                        "services_trial",
                    }:
                        await remove(bot, actor, event.message_id)
                    await bot.send_message(
                        actor, system(self._last_appearance, "unavailable")
                    )
            return
        self._last_appearance = snap.appearance
        previous = d.model_copy(deep=True)
        stale = d.revision >= 0 and d.revision != snap.revision
        temporary = False
        cb = event if isinstance(event, CallbackQuery) else None
        action = ""
        if isinstance(event, Message) and event.message_id <= d.previous_input:
            return
        if isinstance(event, Message) and _navigate(d, event, snap, actor):
            d.previous_input = event.message_id
            await self._show(bot, actor, name, key, d, previous, snap)
            return
        if cb and (cb.data or "").startswith("rc:"):
            if not await finance.from_photo(self.shop, d, actor, cb):
                await _answer(bot, cb, system(snap.appearance, "admin_denied"))
                return
            action = "photo"
        elif _revoked(d, snap, actor):
            d.start("denied")
        elif d.page == "uncertain" and stale:
            if d.draft == snap.appearance:
                d.saved()
                d.hint = "edit_found"
            else:
                d.start("appearance")
                d.hint = "edit_history"
        elif stale and (cb or d.editing):
            d.start("appearance" if d.editing else "home")
            d.hint = "stale"
        elif cb:
            nonce, _, candidate = (cb.data or "").partition(":")
            if (
                cb.message
                and d.active
                and cb.message.message_id == d.active
                and nonce == d.nonce
                and (
                    candidate in d.issued
                    if d.page in CUSTOMER_PAGES
                    or d.page in {"finance", "ton_admin", "service_admin"}
                    else render(d, snap, actor, name, self.panel_url).accepts(candidate)
                )
            ):
                action = candidate
            else:
                await _answer(bot, cb, system(snap.appearance, "stale"))
                if d.nonce and d.page != "uncertain":
                    return
                d.hint = "stale"
                cb = None
        if cb and action in {"sample", "check"}:
            # A committed change would already have advanced the snapshot above.
            notice = "sample_button" if action == "sample" else "edit_wait"
            await _answer(bot, cb, system(snap.appearance, notice))
            return
        recheck = cb if action == "check_join" else None
        confirmation = None
        if cb and (order_id := self.customer.confirmation_order(d, action)):
            # پس از تطبیق پیام و nonce و پیش از تماس با تلگرام و کارگزار.
            async with self.shop.engine.connect() as db:
                confirmation = Confirmation(order_id, await wallet._now(db))
        if cb and not recheck:
            await _answer(
                bot, cb, system(snap.appearance, "saving") if action == "save" else ""
            )
        incoming: Message | None = None
        try:
            if action == "save":
                snap = await self._commit(key, d, actor, snap)
            elif action:
                if action == "service_admin":
                    d.start("service_admin")
                elif d.page == "service_admin":
                    if action == "service_admin_editor" and can_edit(snap, actor):
                        d.start("manage")
                        d.goto("settings")
                        d.goto("appearance")
                    elif action in {"service_admin_back", "service_admin_cancel"}:
                        service_management.back(d)
                elif action == "ton_admin":
                    d.start("ton_admin")
                elif d.page == "ton_admin":
                    if action == "ta_editor" and can_edit(snap, actor):
                        d.start("manage")
                        d.goto("settings")
                        d.goto("appearance")
                    elif action in {"ta_back", "ta_cancel"}:
                        d.start("ton_admin" if d.ton_admin else "manage")
                elif action in {"receipt_queue", "manual_credit"}:
                    d.start("finance")
                elif d.page == "finance":
                    if action in {"back", "cancel", "manage"}:
                        d.start("manage")
                elif d.page in CUSTOMER_PAGES:
                    step(d, action, snap.appearance)
                else:
                    d.act(action, snap.appearance)
            elif (
                isinstance(event, Message)
                and not _revoked(previous, snap, actor)
                and not (stale and previous.editing)
            ):
                text = (event.text or "").strip()
                cancel = snap.appearance.buttons["cancel"]
                if d.page == "service_admin":
                    if text in {"/back", "/cancel"}:
                        service_management.back(d)
                    elif d.service_admin in {"reason", "find"}:
                        incoming = event
                        temporary = True
                elif d.page == "ton_admin":
                    if text in {"/back", "/cancel"}:
                        d.start("ton_admin" if d.ton_admin else "manage")
                    elif d.ton_admin == "reason" or d.ton_admin.startswith("find:"):
                        incoming = event
                        temporary = True
                elif d.page == "finance":
                    if text in {"/back", "/cancel"}:
                        d.start("manage")
                    else:
                        incoming = event
                        temporary = bool(d.finance_step and text)
                elif (
                    event.photo
                    and d.page in CUSTOMER_PAGES
                    and d.page
                    not in {
                        "kyc",
                        "payment",
                        "join",
                        "otp",
                        "contact",
                        "ton",
                        "services_trial",
                    }
                ):
                    d.start("account")
                    d.goto("history")
                    d.hint = "pay_choose"
                elif d.page in CUSTOMER_PAGES and (
                    text in {"/cancel", "/back"}
                    or (d.page == "contact" and text in {cancel.label, cancel.title})
                ):
                    action = (
                        "back"
                        if d.page in {"kyc", "ton", "services_trial"}
                        and text == "/back"
                        else "cancel"
                    )
                    step(d, action, snap.appearance)
                elif is_form(d):
                    d.hint = ""
                    incoming = event
                    temporary = d.page in {
                        "contact",
                        "otp",
                        "amount",
                        "kyc",
                        "ton",
                        "services_trial",
                    }
                else:
                    temporary = _message(d, event, snap)
            if d.draft:
                Appearance.model_validate(d.draft.model_dump())
        except ValueError:
            d = previous
            temporary = False
            d.hint = INVALID.get(d.page, "invalid_change")
        if isinstance(event, Message):
            d.previous_input = event.message_id
        try:
            await self._show(
                bot,
                actor,
                name,
                key,
                d,
                previous,
                snap,
                action,
                incoming,
                recheck,
                username=event.from_user.username if event.from_user else None,
                confirmation=confirmation,
            )
        finally:
            if temporary and isinstance(event, Message):
                await remove(bot, actor, event.message_id)

    async def _show(
        self,
        bot: Bot,
        actor: int,
        name: str,
        key: str,
        d: Dialog,
        previous: Dialog,
        snap: Snapshot,
        action: str = "",
        incoming: Message | None = None,
        recheck: CallbackQuery | None = None,
        *,
        prepared: View | None = None,
        username: str | None = None,
        confirmation: Confirmation | None = None,
    ) -> None:
        d.nonce = secrets.token_urlsafe(9)
        d.revision = snap.revision
        manager = staff(snap, actor)
        editor = can_edit(snap, actor)
        d.previous_labels = labels(snap.appearance, manager, editor=editor)
        if (
            previous.challenge
            and previous.page == "otp"
            and d.page != "otp"
            and self.customer.phone
        ):
            await self.customer.phone.cancel(actor, previous.challenge)
            d.challenge = 0
        view = prepared
        if d.page == "service_admin":
            view = await service_management.render(
                self.shop,
                actor,
                d,
                snap,
                action,
                incoming,
                self.customer.data_key,
                self.panel_url,
            )
        elif d.page == "ton_admin":
            view = await ton_management.render(
                self.shop,
                actor,
                d,
                snap,
                action,
                incoming,
                self.customer.ton,
                self.panel_url,
            )
        elif d.page == "finance":
            view = await finance.render(
                self.shop, bot, actor, d, snap, action, incoming, self.customer.data_key
            )
        elif prepared is None and (d.page in CUSTOMER_PAGES or not manager):
            try:
                # Leave time for Telegram to receive the one callback answer.
                async with asyncio.timeout(8 if recheck else None):
                    view = await self.customer.render(
                        bot,
                        actor,
                        name,
                        d,
                        snap,
                        action,
                        incoming,
                        username=username,
                        confirmation=confirmation,
                    )
            except TimeoutError:
                if not recheck:
                    raise
                await _answer(bot, recheck, system(snap.appearance, "acct_join_retry"))
                return
        if recheck:
            if d.page == "join" and view:
                notice = "acct_join_retry" if d.join_unavailable else "acct_not_joined"
                await _answer(bot, recheck, system(snap.appearance, notice))
                if d.join_unavailable or (
                    not previous.join_unavailable
                    and same_channel_buttons(recheck, view)
                ):
                    # Preserve the issued nonce and the original recovery destination.
                    return
            else:
                await _answer(bot, recheck)
        if view is None:
            view = render(d, snap, actor, name, self.panel_url)
        elif d.hint:
            view.notice(d.hint, snap.appearance, d.hint_fields)
        d.issued = _issued(view)
        retained = (
            previous.active
            if previous.page == "ton"
            and (
                previous.ton_step in {"receipt", "credited"}
                or (previous.ton_step == "invoice" and d.ton_step == "blocked")
            )
            and (actor, previous.active) not in self._indicators
            and not (
                prepared is not None
                and d.page == "ton"
                and d.ton_step in {"checking", "late", "review", "credited", "invoice"}
                and previous.ton_id == d.ton_id
            )
            and (d.page, d.ton_step, d.ton_id)
            != (previous.page, previous.ton_step, previous.ton_id)
            else 0
        )
        if (
            previous.page == "services_trial"
            and previous.service_step == "receipt"
            and (d.page, d.service_step, d.service_id)
            != (previous.page, previous.service_step, previous.service_id)
        ):
            retained = previous.active
        if retained:
            d.active = 0
        home = d.page == "home"
        d.keyboard_shown = not (view.hide_keyboard or view.contact)
        if not d.keyboard_shown:
            d.anchor = 0
            d.active = await display(
                bot, actor, view, d, anchor=snap.appearance if view.contact else None
            )
        elif not home and previous.page in {"contact", "join"}:
            # Restore the main keyboard together with the next page, without another greeting.
            d.anchor = 0
            d.active = await display(
                bot,
                actor,
                view,
                d,
                anchor=snap.appearance,
                manager=manager,
                editor=editor,
            )
        else:
            if (
                home
                or not (d.anchor or previous.keyboard_shown)
                or previous.revision != d.revision
                or previous.previous_labels != d.previous_labels
            ):
                intro = (
                    view
                    if home
                    else render(Dialog(), snap, actor, name, self.panel_url)
                )
                d.anchor = await display(
                    bot,
                    actor,
                    intro,
                    d,
                    anchor=snap.appearance,
                    manager=manager,
                    editor=editor,
                )
                d.active = 0
            if not home:
                d.active = await display(
                    bot, actor, view, d, retry_delay=prepared is None
                )
        # Publish the new message IDs before retiring only our old menu messages.
        # A failed delivery leaves the previous page usable and a save consumed.
        await self._remember(key, d)
        for message_id in (previous.active, previous.anchor):
            if message_id and message_id not in (d.active, d.anchor, retained):
                await remove(
                    bot, actor, message_id, inline_menu=message_id == previous.active
                )


async def run(
    shop: Shop,
    cache: Redis,
    token: str,
    panel_url: str,
    *,
    phone: PhoneVerification | None,
    identity: Identity | None = None,
    data_key: SecretStr = _NO_KEY,
    gateway: BezanCard | None = None,
    ton: TonRuntime | None = None,
    market: MarketPort | None = None,
    live_market: MarketPort | None = None,
) -> None:
    from app.notifications import deliver
    from app.service_simulation import serve_services
    from app.ton_worker import serve

    worker = Worker(
        shop,
        cache,
        panel_url,
        phone=phone,
        identity=identity,
        data_key=data_key,
        gateway=gateway,
        ton=ton,
        market=market,
        live_market=live_market,
    )
    dp = Dispatcher(disable_fsm=True)
    dp.message.register(worker.handle)
    dp.callback_query.register(worker.handle)
    # aiogram's default poller logs raw Telegram identifiers on startup/errors.
    for name in ("aiogram.dispatcher", "aiogram.event"):
        logging.getLogger(name).disabled = True
    async with Bot(token) as bot, asyncio.TaskGroup() as group:
        channel_checks = group.create_task(serve_checks(cache, bot))
        notifications = group.create_task(deliver(shop, bot, data_key))
        services = (
            group.create_task(
                serve_services(shop, data_key, market=market, live_market=live_market)
            )
            if (shop.trial_owner_id or market or live_market)
            and data_key.get_secret_value()
            else None
        )
        from app.ton_notices import serve_notices

        trial = group.create_task(
            serve(shop, ton, bot, panel_url)
            if ton
            else serve_notices(shop, bot, panel_url)
        )
        countdown = group.create_task(worker.countdown(bot)) if ton else None
        try:
            await dp.start_polling(
                bot,
                allowed_updates=["message", "callback_query"],
                tasks_concurrency_limit=32,
                close_bot_session=False,
            )
        finally:
            channel_checks.cancel()
            notifications.cancel()
            if countdown:
                countdown.cancel()
            if services:
                services.cancel()
            if trial:
                trial.cancel()
