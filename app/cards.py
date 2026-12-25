"""Encrypted, revisioned shop card. The rules row serializes quotes and updates."""

import hmac
import json
import re
import secrets
from dataclasses import dataclass
from typing import Any

from pydantic import Field, SecretStr, StrictBool, StrictInt
from sqlalchemy import RowMapping, text
from sqlalchemy.ext.asyncio import AsyncConnection

from app.panel import Body
from app.private_data import PrivateData
from app.rules import Method, Policy, Rules, load_policy, owner_only, write_rules
from app.shop import ConflictError, Shop, _clean


@dataclass(frozen=True, repr=False)
class Card:
    number: SecretStr
    holder: SecretStr
    secret: SecretStr
    tag: bytes | None = None

    @property
    def fingerprint(self) -> bytes:
        if self.tag:
            return self.tag
        destination = f"destination:{self.number.get_secret_value()}:{self.holder.get_secret_value()}"
        return hmac.digest(
            self.secret.get_secret_value().encode(), destination.encode(), "sha256"
        )

    @property
    def ready(self) -> bool:
        return bool(
            re.fullmatch(r"[0-9]{16}", self.number.get_secret_value())
            and self.holder.get_secret_value().strip()
            and (self.tag or len(self.secret.get_secret_value()) >= 32)
        )


EMPTY = Card(SecretStr(""), SecretStr(""), SecretStr(""))


class CardChange(Body):
    revision: StrictInt = Field(ge=0)
    rules_revision: StrictInt = Field(ge=0)
    enabled: StrictBool
    minimum: StrictInt | None
    maximum: StrictInt | None
    reason: SecretStr = Field(min_length=1, max_length=160)
    number: SecretStr = Field(default=SecretStr(""), max_length=32)
    holder: SecretStr = Field(default=SecretStr(""), max_length=100)


def normalize(value: str) -> str:
    return value.translate(
        str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789", " -")
    )


def replacement(number: str, holder: str) -> Card:
    digits = normalize(number)
    name = _clean(holder, 2, 100)
    if not re.fullmatch("[0-9]{16}", digits) or len(set(digits)) == 1:
        raise ValueError("Invalid card")
    parts = [int(c) * (2 - i % 2) for i, c in enumerate(digits)]
    if sum(p - 9 if p > 9 else p for p in parts) % 10:
        raise ValueError("Invalid card")
    if not any(c.isalpha() for c in name) or any(
        c.isnumeric() or c in "<>" for c in name
    ):
        raise ValueError("Invalid holder")
    return Card(
        SecretStr(digits), SecretStr(name), SecretStr(""), secrets.token_bytes(32)
    )


def _purpose(version: int, tag: bytes) -> str:
    return f"shop-card:{version}:{tag.hex()}"


def _decode(row: RowMapping, key: SecretStr) -> Card:
    if not row["destination"]:
        return EMPTY
    tag = row["destination"]
    plain = PrivateData(key).decrypt(
        row["encrypted"],
        user_id=row["actor_id"],
        purpose=_purpose(row["revision"], tag),
    )
    number, holder = json.loads(plain)
    return Card(SecretStr(number), SecretStr(holder), SecretStr(""), tag)


async def destination(
    db: AsyncConnection, key: SecretStr, tag: bytes | None = None
) -> Card:
    if not key.get_secret_value():
        return EMPTY
    row = (
        (
            await db.execute(
                text("""
        SELECT * FROM shop.card_versions
        WHERE CAST(:tag AS bytea) IS NULL OR destination=:tag
        ORDER BY revision DESC LIMIT 1
        """),
                {"tag": tag},
            )
        )
        .mappings()
        .first()
    )
    return _decode(row, key) if row else EMPTY


async def _append(
    db: AsyncConnection,
    actor: int,
    revision: int,
    card: Card,
    key: SecretStr,
    rules: Rules,
    reason: str,
) -> None:
    encrypted = None
    tag = card.fingerprint if card.ready else None
    if tag:
        body = json.dumps(
            [card.number.get_secret_value(), card.holder.get_secret_value()]
        )
        encrypted = PrivateData(key).encrypt(
            body, user_id=actor, purpose=_purpose(revision, tag)
        )
    await db.execute(
        text("""
        INSERT INTO shop.card_versions(revision,actor_id,destination,encrypted,minimum,maximum,enabled,reason)
        VALUES (:rev,:actor,:tag,:data,:lo,:hi,:enabled,:reason)
        """),
        {
            "rev": revision,
            "actor": actor,
            "tag": tag,
            "data": encrypted,
            "lo": rules.minimum,
            "hi": rules.maximum,
            "enabled": Method.CARD in rules.methods,
            "reason": reason,
        },
    )


async def import_legacy(shop: Shop, owner: int, key: SecretStr, card: Card) -> None:
    if not card.ready or not key.get_secret_value():
        return
    async with shop.engine.begin() as db:
        await owner_only(shop, db, owner)
        policy = await load_policy(db, write=True)
        if not await db.scalar(text("SELECT EXISTS(SELECT 1 FROM shop.card_versions)")):
            await _append(db, owner, 1, card, key, policy.rules, "انتقال مقصد قبلی")


def _mask(card: Card) -> dict[str, str]:
    if not card.ready:
        return {"masked_number": "", "masked_holder": ""}
    return {
        "masked_number": "•••• •••• •••• " + card.number.get_secret_value()[-4:],
        "masked_holder": card.holder.get_secret_value().strip()[:1] + "•••",
    }


async def _state(
    db: AsyncConnection, key: SecretStr, current: Policy
) -> dict[str, Any]:
    rows = (
        (
            await db.execute(
                text("SELECT * FROM shop.card_versions ORDER BY revision DESC LIMIT 20")
            )
        )
        .mappings()
        .all()
    )
    history = [
        {
            **{
                k: row[k]
                for k in ("revision", "at", "reason", "minimum", "maximum", "enabled")
            },
            **_mask(_decode(row, key)),
        }
        for row in rows
    ]
    card = _decode(rows[0], key) if rows else EMPTY
    return {
        **_mask(card),
        "revision": rows[0]["revision"] if rows else 0,
        "rules_revision": current.revision,
        "minimum": current.rules.minimum,
        "maximum": current.rules.maximum,
        "enabled": card.ready and Method.CARD in current.rules.methods,
        "configured": card.ready,
        "ready": bool(key.get_secret_value()),
        "history": history,
    }


async def settings(
    shop: Shop, actor: int, key: SecretStr, body: CardChange | None = None
) -> dict[str, Any]:
    async with shop.engine.begin() as db:
        await owner_only(shop, db, actor)
        current = await load_policy(db, write=body is not None)
        if body is None:
            return await _state(db, key, current)
        version = await db.scalar(
            text("SELECT coalesce(max(revision),0) FROM shop.card_versions")
        )
        if current.revision != body.rules_revision or body.revision != version:
            raise ConflictError
        previous = await destination(db, key)
        card = previous
        number = body.number.get_secret_value().strip()
        holder = body.holder.get_secret_value().strip()
        reason = _clean(body.reason.get_secret_value(), 1, 160)
        if number or holder:
            candidate = replacement(number, holder)
            if (candidate.number, candidate.holder) != (
                previous.number,
                previous.holder,
            ):
                card = candidate
        if re.search("[0-9]{12,}", normalize(reason)) or any(
            c.ready and c.holder.get_secret_value() in reason for c in (previous, card)
        ):
            raise ValueError("Private reason")
        if (
            not key.get_secret_value()
            or (body.enabled and not card.ready)
            or (body.minimum is None) != (body.maximum is None)
        ):
            raise ValueError("Incomplete card settings")
        methods = list(current.rules.methods)
        if body.enabled and Method.CARD not in methods:
            methods.append(Method.CARD)
        if not body.enabled and Method.CARD in methods:
            methods.remove(Method.CARD)
        rules = Rules.model_validate(
            {
                **current.rules.model_dump(),
                "minimum": body.minimum,
                "maximum": body.maximum,
                "methods": tuple(methods),
            }
        )
        if rules == current.rules and card is previous:
            raise ValueError("Unchanged settings")
        await _append(db, actor, version + 1, card, key, rules, reason)
        updated = await write_rules(db, actor, current, rules, reason)
        return await _state(db, key, updated)
