"""تصویر و سابقه پرداخت مستقل از پیام‌های قابل حذف مدیران."""

import hashlib
import json
from dataclasses import dataclass
from typing import TYPE_CHECKING
from uuid import UUID

from pydantic import SecretStr
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from app.access import Permission
from app.private_data import PrivateData
from app.shop import ConflictError, Shop, _clean

if TYPE_CHECKING:
    from aiogram import Bot
    from aiogram.types import Message


@dataclass(frozen=True, repr=False)
class Photo:
    message_id: int
    telegram_id: str
    unique_id: str
    data: bytes

    @classmethod
    async def fetch(cls, bot: "Bot", msg: "Message") -> "Photo":
        from app.evidence import download

        data = await download(bot, msg, "card")
        assert msg.photo
        file = max(msg.photo, key=lambda p: p.width * p.height)
        return cls(msg.message_id, file.file_id, file.file_unique_id, data)


async def record_event(
    db: AsyncConnection,
    key: UUID,
    actor: int,
    event: str,
    reason: str,
    *,
    issue: bool = False,
    related: UUID | None = None,
    bank_amount: int | None = None,
    bank_ref: bytes | None = None,
) -> None:
    reason = _clean(reason, 1, 160)
    await db.execute(
        text("""
        WITH updated AS (
            INSERT INTO shop.receipts(deposit_id,issue,issue_reason)
            VALUES (:key,:issue,:label)
            ON CONFLICT (deposit_id) DO UPDATE SET revision=shop.receipts.revision+1,
                issue=EXCLUDED.issue,issue_reason=EXCLUDED.issue_reason RETURNING revision
        )
        INSERT INTO shop.receipt_history(deposit_id,revision,actor_id,event,reason,related_id,
                                         bank_amount,bank_ref)
        SELECT :key,revision,:actor,:event,:reason,:related,:amount,:reference FROM updated
    """),
        {
            "key": key,
            "issue": issue,
            "label": reason if issue else "",
            "actor": actor,
            "event": event,
            "reason": reason,
            "related": related,
            "amount": bank_amount,
            "reference": bank_ref,
        },
    )


async def attach(
    db: AsyncConnection,
    key: UUID,
    user: int,
    photo: Photo,
    secret: SecretStr,
    *,
    late: bool,
    notify: bool,
) -> bool:
    from app.evidence import validate_media

    validate_media("card", photo.data)
    if (
        not photo.unique_id
        or not photo.telegram_id
        or photo.message_id <= 0
        or len(photo.telegram_id) > 1024
        or len(photo.unique_id) > 512
    ):
        raise ValueError("Invalid receipt")
    digest = hashlib.sha256(photo.unique_id.encode()).digest()
    content_hash = hashlib.sha256(photo.data).digest()
    cached = (
        await db.execute(
            text("""
        SELECT deposit_id,file_key,content_key FROM shop.receipts
        WHERE file_key=:digest OR content_key=:content OR (deposit_id=:key AND image IS NOT NULL)
    """),
            {"digest": digest, "content": content_hash, "key": key},
        )
    ).all()
    if cached:
        if (
            len(cached) == 1
            and cached[0].deposit_id == key
            and cached[0].content_key == content_hash
        ):
            return False
        raise ConflictError
    cipher = PrivateData(secret)
    ids = json.dumps([photo.telegram_id, photo.unique_id, photo.message_id])
    # The customer row serializes writes to this request. Independent accounts
    # can race to use a picture, so both content and Telegram identity are unique.
    # A reviewer can already have flagged a historical payment without a photo.
    # Serialize this update on the customer's lock, preserve the issue history.
    values = {
        "key": key,
        "digest": digest,
        "hash": content_hash,
        "file": cipher.encrypt(ids, purpose=f"receipt-file:{key}", user_id=user),
        "image": cipher.encrypt_bytes(
            photo.data, purpose=f"receipt:{key}", user_id=user
        ),
    }
    stored = await db.scalar(
        text("""
        INSERT INTO shop.receipts(deposit_id,file_key,content_key,file_encrypted,image,received_at,revision)
        VALUES (:key,:digest,:hash,:file,:image,clock_timestamp(),0)
        ON CONFLICT DO NOTHING RETURNING deposit_id
    """),
        values,
    )
    if not stored and not await db.scalar(
        text("""
             UPDATE shop.receipts SET file_key=:digest,content_key=:hash,file_encrypted=:file,
                    image=:image,received_at=clock_timestamp()
             WHERE deposit_id=:key AND image IS NULL RETURNING deposit_id
        """),
        values,
    ):
        raise ConflictError
    await record_event(
        db,
        key,
        user,
        "late" if late else "received",
        "late_payment" if late else "receipt",
        issue=late,
    )
    if notify:
        # Expand to currently authorized recipients in the delivery worker.
        await db.execute(
            text(
                "INSERT INTO shop.receipt_delivery(deposit_id,actor_id) VALUES (:key,0)"
            ),
            {"key": key},
        )
    return True


async def image(shop: Shop, actor: int, key: UUID, secret: SecretStr) -> bytes:
    from app.evidence import validate_media

    async with shop.engine.begin() as db:
        (await shop.lock_policy(db)).require(actor, Permission.REVIEW_RECEIPT)
        row = (
            await db.execute(
                text("""
            SELECT user_id,image FROM shop.receipts r JOIN shop.deposits d ON r.deposit_id=d.id
            WHERE d.id=:key AND d.method='card' AND r.image IS NOT NULL
        """),
                {"key": key},
            )
        ).one_or_none()
        if not row:
            raise LookupError
        result = PrivateData(secret).decrypt_bytes(
            row.image, purpose=f"receipt:{key}", user_id=row.user_id
        )
        validate_media("card", result)
        return result
