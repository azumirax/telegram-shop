"""تایید شماره با تماس تلگرام و کد یک‌بارمصرف SMS.ir."""

import hmac
import re
import secrets
from datetime import datetime, timedelta
from enum import StrEnum
from typing import TYPE_CHECKING, Protocol

from pydantic import SecretStr
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from app.private_data import PrivateData
from app.sms_ir import SmsClient, SmsPolicy

if TYPE_CHECKING:
    from aiogram.types import Message

__all__ = [
    "PhoneResult",
    "PhoneVerification",
    "SmsIr",
    "SmsPolicy",
    "own_mobile",
    "purge_expired",
]


class PhoneResult(StrEnum):
    INVALID_CONTACT = "invalid_contact"
    DISABLED = "disabled"
    ALREADY_VERIFIED = "already_verified"
    NUMBER_IN_USE = "number_in_use"
    LIMITED = "limited"
    EXPIRED = "expired"
    SENT = "sent"
    REJECTED = "rejected"
    UNKNOWN = "unknown"
    WRONG_CODE = "wrong_code"
    EXHAUSTED = "exhausted"
    VERIFIED = "verified"


_DIGITS = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")


def own_mobile(message: "Message", *, waiting_for_contact: bool) -> str | None:
    # The private status commands use SMS settings without loading the bot.
    from aiogram.enums import ChatType

    contact = message.contact
    user = message.from_user
    if (
        waiting_for_contact is not True
        or message.chat.type != ChatType.PRIVATE
        or not user
        or user.is_bot
        or not 0 < user.id < 2**52
        or message.chat.id != user.id
        or not contact
        or contact.user_id != user.id
        or message.message_id <= 0
        or message.forward_origin
        or message.forward_date
        or message.business_connection_id
        or message.edit_date
    ):
        return None
    match = re.fullmatch(
        r"(?:0|(?:\+|00)?98)(9[0-9]{9})", contact.phone_number.translate(_DIGITS)
    )
    return "+98" + match[1] if match else None


class Sender(Protocol):
    async def send(self, mobile: str, code: str, policy: SmsPolicy) -> PhoneResult: ...


class SenderSource(Protocol):
    async def prepare(
        self, db: AsyncConnection, policy: SmsPolicy
    ) -> Sender | PhoneResult: ...


def send_result(status: str) -> PhoneResult:
    if status == "sent":
        return PhoneResult.SENT
    if status == "disabled":
        return PhoneResult.DISABLED
    if status == "rate_limited":
        return PhoneResult.LIMITED
    if status in ("validation_error", "unauthenticated", "forbidden", "rejected"):
        return PhoneResult.REJECTED
    return PhoneResult.UNKNOWN


class SmsIr(SmsClient):
    async def prepare(self, db: AsyncConnection, policy: SmsPolicy) -> Sender:
        return self

    async def send(self, mobile: str, code: str, policy: SmsPolicy) -> PhoneResult:
        return send_result(await self.send_status(mobile, code, policy))


async def _lock_mobile(db: AsyncConnection, digest: bytes) -> datetime:
    # قفل مشتری پیش از این قفل گرفته می‌شود. کلید مشترک بین حساب‌های مختلف است.
    await db.execute(
        text("SELECT pg_advisory_xact_lock(:key)"),
        {"key": int.from_bytes(digest[:8], signed=True)},
    )
    now: datetime = (await db.execute(text("SELECT clock_timestamp()"))).scalar_one()
    return now


async def _locked_unverified(db: AsyncConnection, user_id: int) -> bool:
    row = (
        await db.execute(
            text("""
                SELECT verified_at IS NULL AND phone_digest IS NULL
                FROM shop.customers WHERE user_id=:uid FOR UPDATE
            """),
            {"uid": user_id},
        )
    ).scalar_one_or_none()
    if row is None:
        raise PermissionError("Unknown customer")
    return bool(row)


async def _discard(db: AsyncConnection, user_id: int, message_id: int) -> None:
    # محدودیت ارسال مجدد حتی پس از انصراف برقرار می‌ماند.
    await db.execute(
        text("""
            UPDATE shop.phone_challenges SET code_digest=NULL, phone_encrypted=NULL
            WHERE user_id=:uid AND message_id=:mid
        """),
        {"uid": user_id, "mid": message_id},
    )


class PhoneVerification:
    def __init__(
        self,
        engine: AsyncEngine,
        secret: SecretStr,
        sender: SenderSource,
        data_key: SecretStr,
    ):
        if len(secret.get_secret_value()) < 32 or secret == data_key:
            raise ValueError("Invalid verification secret")
        self._data = PrivateData(data_key)
        self._engine = engine
        self._secret = secret
        self._sender = sender

    def _digest(self, value: str) -> bytes:
        return hmac.digest(
            self._secret.get_secret_value().encode(), value.encode(), "sha256"
        )

    async def request(
        self, message: "Message", *, waiting_for_contact: bool, policy: SmsPolicy
    ) -> PhoneResult:
        mobile = own_mobile(message, waiting_for_contact=waiting_for_contact)
        if mobile is None:
            return PhoneResult.INVALID_CONTACT
        if policy.template_id is None:
            return PhoneResult.DISABLED
        uid, mid = message.chat.id, message.message_id
        code = f"{secrets.randbelow(1_000_000):06}"
        sender = await self._reserve(uid, mid, message.date, mobile, code, policy)
        if isinstance(sender, PhoneResult):
            return sender

        # در وقفه پس از ثبت، sending تا انقضا مانند نتیجه نامعلوم رفتار می‌کند.
        outcome = await sender.send(mobile, code, policy)
        rejected = outcome not in (PhoneResult.SENT, PhoneResult.UNKNOWN)
        async with self._engine.begin() as db:
            await db.execute(
                text("""
                    UPDATE shop.phone_challenges SET state=:outcome,
                        code_digest=CASE WHEN :rejected THEN NULL ELSE code_digest END,
                        phone_encrypted=CASE WHEN :rejected THEN NULL ELSE phone_encrypted END
                    WHERE user_id=:uid AND message_id=:mid AND state='sending'
                """),
                {
                    "uid": uid,
                    "mid": mid,
                    "outcome": "rejected" if rejected else outcome.value,
                    "rejected": rejected,
                },
            )
        return outcome

    async def _reserve(
        self,
        uid: int,
        mid: int,
        date: datetime,
        mobile: str,
        code: str,
        policy: SmsPolicy,
    ) -> PhoneResult | Sender:
        phone = self._digest("mobile:" + mobile)
        async with self._engine.begin() as db:
            sender = await self._sender.prepare(db, policy)
            if isinstance(sender, PhoneResult):
                return sender
            if not await _locked_unverified(db, uid):
                return PhoneResult.ALREADY_VERIFIED
            now = await _lock_mobile(db, phone)
            if not -30 <= (now - date).total_seconds() <= 300:
                return PhoneResult.EXPIRED
            if await db.scalar(
                text("SELECT 1 FROM shop.customers WHERE phone_digest=:phone"),
                {"phone": phone},
            ):
                return PhoneResult.NUMBER_IN_USE
            recent = (
                await db.execute(
                    text("""
                        SELECT count(*) FILTER (WHERE user_id=:uid) AS per_user,
                               count(*) FILTER (WHERE phone_digest=:phone) AS per_phone,
                               max(CASE WHEN state IN ('sending','unknown')
                                   THEN greatest(resend_at,expires_at) ELSE resend_at END) AS next_at,
                               bool_or(user_id=:uid AND message_id=:mid) AS duplicate
                        FROM shop.phone_challenges
                        WHERE created_at > :since AND (user_id=:uid OR phone_digest=:phone)
                    """),
                    {
                        "uid": uid,
                        "mid": mid,
                        "phone": phone,
                        "since": now - timedelta(hours=1),
                    },
                )
            ).one()
            if (
                recent.duplicate
                or (recent.next_at and recent.next_at > now)
                or max(recent.per_user, recent.per_phone) >= policy.hourly_limit
            ):
                return PhoneResult.LIMITED
            await db.execute(
                text("""
                    UPDATE shop.phone_challenges SET code_digest=NULL,phone_encrypted=NULL,state='closed'
                    WHERE user_id=:uid AND code_digest IS NOT NULL
                """),
                {"uid": uid},
            )
            await db.execute(
                text("""
                    INSERT INTO shop.phone_challenges
                        (user_id,message_id,phone_digest,phone_suffix,phone_encrypted,code_digest,
                         created_at,expires_at,resend_at,attempts_left,state)
                    VALUES (:uid,:mid,:phone,:suffix,:encrypted,:code,:now,:expires,:resend,:attempts,'sending')
                """),
                {
                    "uid": uid,
                    "mid": mid,
                    "phone": phone,
                    "suffix": mobile[-4:],
                    "encrypted": self._data.encrypt(
                        mobile, purpose=f"phone_otp:{mid}", user_id=uid
                    ),
                    "code": self._digest(f"otp:{uid}:{mid}:{code}"),
                    "now": now,
                    "expires": now + timedelta(seconds=policy.ttl_seconds),
                    "resend": now + timedelta(seconds=policy.resend_seconds),
                    "attempts": policy.max_attempts,
                },
            )
        return sender

    async def confirm(self, user_id: int, message_id: int, code: str) -> PhoneResult:
        """شناسه پیام مربوط به ارسال تماس است. فقط فرستنده همان گفتگو مجاز است."""
        params = {"uid": user_id, "mid": message_id}
        async with self._engine.begin() as db:
            if not await _locked_unverified(db, user_id):
                return PhoneResult.ALREADY_VERIFIED
            row = (
                await db.execute(
                    text("""
                        SELECT phone_digest,phone_encrypted,code_digest,expires_at,attempts_left
                        FROM shop.phone_challenges
                        WHERE user_id=:uid AND message_id=:mid FOR UPDATE
                    """),
                    params,
                )
            ).one_or_none()
            if row is None:
                return PhoneResult.EXPIRED
            if not row.attempts_left:
                return PhoneResult.EXHAUSTED
            if row.code_digest is None or row.phone_encrypted is None:
                return PhoneResult.EXPIRED
            now = await _lock_mobile(db, row.phone_digest)
            if row.expires_at <= now:
                await _discard(db, user_id, message_id)
                return PhoneResult.EXPIRED
            code = code.strip().translate(_DIGITS)
            if not re.fullmatch("[0-9]{6}", code) or not hmac.compare_digest(
                self._digest(f"otp:{user_id}:{message_id}:{code}"), row.code_digest
            ):
                await db.execute(
                    text("""
                        UPDATE shop.phone_challenges SET attempts_left=attempts_left-1,
                           code_digest=CASE WHEN attempts_left=1 THEN NULL ELSE code_digest END,
                           phone_encrypted=CASE WHEN attempts_left=1 THEN NULL ELSE phone_encrypted END
                        WHERE user_id=:uid AND message_id=:mid
                    """),
                    params,
                )
                return (
                    PhoneResult.EXHAUSTED
                    if row.attempts_left == 1
                    else PhoneResult.WRONG_CODE
                )

            mobile = self._data.decrypt(
                row.phone_encrypted, purpose=f"phone_otp:{message_id}", user_id=user_id
            )
            if not hmac.compare_digest(
                self._digest("mobile:" + mobile), row.phone_digest
            ):
                raise ValueError("Invalid phone record")
            linked = await db.scalar(
                text("""
                    UPDATE shop.customers SET phone_digest=:phone, phone_suffix=:suffix,
                        phone_encrypted=:encrypted, verified_at=:now
                    WHERE user_id=:uid AND NOT EXISTS (
                        SELECT 1 FROM shop.customers WHERE phone_digest=:phone
                    ) RETURNING user_id
                """),
                {
                    "uid": user_id,
                    "phone": row.phone_digest,
                    "suffix": mobile[-4:],
                    "encrypted": self._data.encrypt(
                        mobile, purpose="phone", user_id=user_id
                    ),
                    "now": now,
                },
            )
            await db.execute(
                text("""
                    UPDATE shop.phone_challenges SET state=:state,code_digest=NULL,phone_encrypted=NULL
                    WHERE user_id=:uid AND message_id=:mid
                """),
                {**params, "state": "verified" if linked else "closed"},
            )
            return PhoneResult.VERIFIED if linked else PhoneResult.NUMBER_IN_USE

    async def wait_seconds(self, user_id: int, message_id: int) -> int | None:
        async with self._engine.connect() as db:
            value = await db.scalar(
                text("""
                SELECT greatest(0,ceil(extract(epoch FROM
                    ((CASE WHEN state IN ('sending','unknown') THEN greatest(resend_at,expires_at)
                           ELSE resend_at END)-clock_timestamp()))))::int
                FROM shop.phone_challenges WHERE user_id=:uid AND message_id=:mid
            """),
                {"uid": user_id, "mid": message_id},
            )
            return int(value) if value is not None else None

    async def cancel(self, user_id: int, message_id: int) -> None:
        async with self._engine.begin() as db:
            await _discard(db, user_id, message_id)


async def purge_expired(engine: AsyncEngine) -> None:
    async with engine.begin() as db:
        await db.execute(
            text("""
            UPDATE shop.phone_challenges SET code_digest=NULL,phone_encrypted=NULL
            WHERE expires_at<=now() AND (code_digest IS NOT NULL OR phone_encrypted IS NOT NULL)
        """)
        )
        await db.execute(
            text("""
            DELETE FROM shop.phone_challenges WHERE created_at<=now()-interval '1 hour'
        """)
        )
