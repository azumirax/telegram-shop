"""Telegram review and credit. Every write goes through the same service as the web panel."""

import json
import re
from typing import Any, cast
from uuid import UUID, uuid4

from aiogram import Bot
from aiogram.exceptions import TelegramAPIError
from aiogram.types import CallbackQuery, Message
from pydantic import SecretStr
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from app import operations, wallet
from app.access import Permission
from app.appearance import Appearance
from app.bot.customer import parse_amount
from app.bot.dialog import Dialog, rows
from app.bot.payment_views import entry, heading, line, money, paginate, phrase, table
from app.bot.views import View, choice
from app.private_data import PrivateData
from app.rules import Method
from app.shop import ConflictError, Shop, Snapshot, _clean

_ACTIONS = {
    "a": "f_approve",
    "r": "f_reject",
    "i": "f_issue",
    "x": "f_resolve",
    "m": "manual_credit",
}
_CALLBACK = re.compile(r"rc:([0-9a-f]{32}):([0-9]{1,10}):([arix])")


async def from_photo(shop: Shop, d: Dialog, actor: int, cb: CallbackQuery) -> bool:
    """Detached photo controls must belong to the recipient and exact saved message."""
    match = _CALLBACK.fullmatch(cb.data or "")
    if not match or not cb.message:
        return False
    key = UUID(match[1])
    async with shop.engine.begin() as db:
        if not (await shop.lock_policy(db)).allows(actor, Permission.REVIEW_RECEIPT):
            return False
        revision = await db.scalar(
            text("""
          SELECT revision FROM shop.receipt_messages
          WHERE deposit_id=:key AND actor_id=:actor AND message_id=:mid
        """),
            {"key": key, "actor": actor, "mid": cb.message.message_id},
        )
    if revision is None:
        return False
    d.start("finance")
    d.finance_id = key
    d.finance_revision = int(match[2])
    d.finance_step = match[3] if revision == d.finance_revision else "stale"
    d.active = 0
    return True


def _buttons(v: View, app: Appearance, *keys: str) -> View:
    for group in rows(app, (k for k in keys if app.buttons[k].visible)):
        v.keys.append([choice(app.buttons[k], k) for k in group])
    return v


def _result(d: Dialog, app: Appearance, key: str, **fields: str) -> View:
    d.start("finance")
    d.finance_step = "done"
    return _buttons(heading(app, key, **fields), app, "manage")


async def _queue(shop: Shop, actor: int, d: Dialog, app: Appearance) -> View:
    size = 5
    result = cast(
        dict[str, Any],
        await operations.report(
            shop, actor, operations.Report.DEPOSITS, d.finance_page, size, state="queue"
        ),
    )
    v = heading(app, "admin_queue")
    if not result["items"]:
        line(v, app, "admin_empty")
    for i, row in enumerate(result["items"], 1):
        status = "pay_issue" if row["issue"] else "pay_review"
        line(
            v,
            app,
            "acct_entry",
            method=str(row["user_id"]),
            amount=money(row["amount"], app),
            status=phrase(app, status).plain,
        )
        ref = UUID(row["id"])
        entry(v, app, "q." + ref.hex, i, row["amount"], str(ref))
    paginate(v, app, d.finance_page, result["total"] > d.finance_page * size)
    return _buttons(v, app, "manage")


async def _open(
    shop: Shop,
    bot: Bot,
    actor: int,
    d: Dialog,
    snap: Snapshot,
    command: str,
    secret: SecretStr,
) -> View | None:
    from app.receipt_delivery import send_receipt

    app = snap.appearance
    assert d.finance_id
    result = cast(
        dict[str, Any],
        await operations.report(
            shop, actor, operations.Report.DEPOSITS, 1, 1, q=str(d.finance_id)
        ),
    )
    if not result["items"]:
        raise PermissionError
    row = result["items"][0]
    if row["method"] != "card":
        raise PermissionError
    if command == "photo":
        code = d.finance_step
        if code == "stale" or row["revision"] != d.finance_revision:
            return _result(
                d,
                app,
                "admin_done",
                status=phrase(
                    app, "pay_issue" if row["issue"] else "pay_" + row["state"]
                ).plain,
                reference=row["id"],
            )
        if row["issue"] != (code == "x") or (
            code == "x" and actor != snap.policy.owner_id
        ):
            raise PermissionError
        if not row["issue"] and (row["state"] != "review" or not row["has_receipt"]):
            raise ConflictError
        d.finance_step = code + (".bank" if code == "a" else ".reason")
    else:
        d.finance_step = "details"
    d.finance_revision = row["revision"]
    d.finance_user = row["user_id"]
    d.finance_amount = row["amount"]
    if command == "photo":
        return None
    v = heading(app, "pay_issue" if row["issue"] else "pay_review")
    table(
        v,
        app,
        ("acct_uid", str(row["user_id"])),
        ("pay_request", money(row["amount"], app)),
        ("pay_trace", row["id"]),
    )
    if row["issue_reason"] and row["issue_reason"] not in {
        "late_payment",
        "payment_followup",
    }:
        line(v, app, "pay_reason", reason=row["issue_reason"])
    if row["related_id"]:
        table(v, app, ("pay_trace", row["related_id"]))
    if row["has_receipt"]:
        try:
            await send_receipt(shop, bot, actor, d.finance_id, secret)
        except PermissionError:
            raise
        except (LookupError, ValueError, TelegramAPIError, OSError):
            line(v, app, "admin_image_failed")
            _buttons(v, app, "f_reload")
    elif not row["issue"]:
        _buttons(v, app, "f_issue")
    if row["issue"] and actor == snap.policy.owner_id and not row["has_receipt"]:
        _buttons(v, app, "f_resolve")
    return _buttons(v, app, "f_queue", "manage")


def _purpose(d: Dialog) -> str:
    return f"decision:{d.finance_id}:{d.finance_user}:{d.finance_amount}:{d.finance_bank}:{d.finance_revision}:{d.finance_step[0]}"


def _seal(d: Dialog, key: SecretStr, actor: int, transfer: str, reason: str) -> None:
    d.finance_data = (
        PrivateData(key)
        .encrypt(json.dumps([transfer, reason]), user_id=actor, purpose=_purpose(d))
        .hex()
    )


def _read(d: Dialog, key: SecretStr, actor: int) -> tuple[str, str]:
    if not d.finance_data:
        return "", ""
    transfer, reason = json.loads(
        PrivateData(key).decrypt(
            bytes.fromhex(d.finance_data), user_id=actor, purpose=_purpose(d)
        )
    )
    return transfer, reason


async def _decide(
    shop: Shop, actor: int, d: Dialog, app: Appearance, secret: SecretStr
) -> View:
    kind = d.finance_step[0]
    key = d.finance_id
    if not key:
        raise ValueError
    transfer, reason = _read(d, secret, actor)
    uid, amount = d.finance_user, d.finance_amount
    if kind == "m":
        status = await wallet.manual_credit(
            shop,
            actor,
            uid,
            key,
            amount,
            transfer,
            reason,
            sales_revision=d.finance_revision,
        )
    elif kind in {"i", "x"}:
        await wallet.discrepancy(
            shop,
            actor,
            uid,
            key,
            amount=amount,
            revision=d.finance_revision,
            reason=reason,
            resolved=kind == "x",
            bank_amount=d.finance_bank or None,
            transfer=transfer or None,
        )
        return _result(d, app, "admin_resolved" if kind == "x" else "pay_issue")
    elif kind in {"a", "r"}:
        status = await wallet.review(
            shop,
            actor,
            uid,
            key,
            amount=amount,
            revision=d.finance_revision,
            reason=reason,
            matched=kind == "a",
            resolved=kind == "r",
            bank_amount=d.finance_bank or None,
            transfer=transfer or None,
        )
    else:
        raise ValueError
    return _result(
        d,
        app,
        "admin_done",
        status=phrase(app, "pay_" + status).plain,
        reference=str(key),
    )


async def _form(
    shop: Shop,
    actor: int,
    d: Dialog,
    app: Appearance,
    cmd: str,
    msg: Message | None,
    secret: SecretStr,
) -> View:
    kind, _, step = d.finance_step.partition(".")
    text_input = (msg.text or "").strip() if msg else ""
    if step == "confirm":
        final = {"a": "f_match", "r": "f_final_reject", "m": "f_match"}.get(
            kind, "f_confirm"
        )
        if cmd == final:
            return await _decide(shop, actor, d, app, secret)
        transfer, reason = _read(d, secret, actor)
        v = heading(
            app,
            "admin_summary",
            action=app.buttons[_ACTIONS[kind]].label,
            uid=str(d.finance_user),
            amount=money(d.finance_amount, app),
            reference=str(d.finance_id),
            reason=reason,
        )
        if transfer:
            line(
                v,
                app,
                "admin_actual",
                amount=money(d.finance_bank, app),
                transfer=transfer,
            )
        return _buttons(v, app, final, "cancel")
    if step == "uid":
        if not msg:
            return _buttons(heading(app, "admin_uid"), app, "cancel")
        if not re.fullmatch("[0-9۰-۹٠-٩]{1,16}", text_input):
            raise ValueError
        d.finance_user = int(text_input)
        d.finance_step = "m.amount"
        step = "amount"
        msg = None
    if step == "amount":
        info = cast(
            dict[str, Any], await operations.credit_info(shop, actor, d.finance_user)
        )
        if msg and d.finance_revision != info["sales_revision"]:
            raise ConflictError
        d.finance_revision = info["sales_revision"]
        customer = info["customer"]
        if (
            not info["enabled"]
            or not (customer["verified_at"] or customer.get("trial"))
            or customer["remaining"] < info["minimum"]
        ):
            return _result(d, app, "admin_disabled")
        amount = parse_amount(text_input) if msg else 0
        if not info["minimum"] <= amount <= min(info["maximum"], customer["remaining"]):
            v = heading(
                app,
                "admin_amount",
                uid=str(d.finance_user),
                remaining=money(customer["remaining"], app),
            )
            table(
                v,
                app,
                (
                    "acct_trial_balance" if customer.get("trial") else "acct_funds",
                    money(customer["balance"], app),
                ),
            )
            if msg:
                v.notice("admin_invalid", app)
            return _buttons(v, app, "cancel")
        d.finance_bank = d.finance_amount = amount
        d.finance_id = uuid4()
        d.finance_step = "m.transfer"
    elif step == "bank" and msg:
        amount = parse_amount(text_input)
        if not 0 < amount <= 10**15:
            raise ValueError
        d.finance_bank = amount
        d.finance_step = "a.transfer" if amount == d.finance_amount else "i.transfer"
    elif step == "transfer" and msg:
        wallet.transfer_key(Method.CARD, text_input)
        _seal(d, secret, actor, text_input, "")
        d.finance_step = kind + ".reason"
    elif step == "reason" and msg:
        transfer, _ = _read(d, secret, actor)
        _seal(d, secret, actor, transfer, _clean(text_input, 1, 160))
        d.finance_step = kind + ".confirm"
        return await _form(shop, actor, d, app, "", None, secret)
    step = d.finance_step.partition(".")[2]
    prompt = {
        "bank": "admin_bank",
        "transfer": "admin_transfer",
        "reason": "admin_reason",
    }[step]
    if step == "reason":
        if kind == "r":
            prompt = "admin_reject"
        elif kind == "i" and d.finance_bank:
            prompt = "admin_mismatch"
    v = heading(app, prompt)
    table(
        v,
        app,
        ("acct_uid", str(d.finance_user)),
        ("pay_request", money(d.finance_amount, app)),
        ("pay_trace", str(d.finance_id)),
    )
    return _buttons(v, app, "cancel")


async def render(
    shop: Shop,
    bot: Bot,
    actor: int,
    d: Dialog,
    snap: Snapshot,
    cmd: str,
    msg: Message | None,
    secret: SecretStr,
) -> View:
    app = snap.appearance
    d.hint = ""
    try:
        if cmd == "manual_credit":
            d.finance_step = "m.uid"
        manual = d.finance_step.startswith("m.")
        snap.policy.require(
            actor, Permission.MANUAL_CREDIT if manual else Permission.REVIEW_RECEIPT
        )
        if cmd in {"receipt_queue", "f_queue", "f_next", "f_previous"}:
            page = d.finance_page + (
                1 if cmd == "f_next" else -1 if cmd == "f_previous" else 0
            )
            d.start("finance")
            d.finance_page = page
            d.finance_step = "queue"
        if d.finance_step == "queue" and not cmd.startswith("q."):
            return await _queue(shop, actor, d, app)
        if cmd.startswith("q."):
            d.finance_id = UUID(cmd[2:])
        if cmd.startswith("q.") or cmd in {"photo", "f_reload"}:
            v = await _open(shop, bot, actor, d, snap, cmd, secret)
            if v:
                return v
        elif cmd in ("f_resolve", "f_issue"):
            d.finance_step = "x.reason" if cmd == "f_resolve" else "i.reason"
        if "." not in d.finance_step:
            return _result(d, app, "admin_stale")
        return await _form(shop, actor, d, app, cmd, msg, secret)
    except PermissionError:
        return _result(d, app, "admin_denied")
    except wallet.DuplicateTransfer as error:
        v = _result(d, app, "admin_duplicate")
        if error.related and actor == snap.policy.owner_id:
            table(v, app, ("pay_trace", str(error.related)))
        return v
    except ConflictError:
        return _result(d, app, "admin_stale")
    except (SQLAlchemyError, OSError):
        return _result(d, app, "admin_failed")
    except (ValueError, LookupError):
        return _result(d, app, "admin_invalid")
