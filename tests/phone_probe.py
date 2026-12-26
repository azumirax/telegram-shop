"""آزمون یکپارچه با پایگاه داده موقت و ارسال ساختگی پیامک، بدون تماس شبکه."""

import asyncio
import json
from datetime import UTC, datetime

import httpx
from aiogram.types import Message
from pydantic import SecretStr
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from app.phone import PhoneResult as Result
from app.phone import PhoneVerification, SmsIr, SmsPolicy, purge_expired
from app.private_data import PrivateData


def _contact(uid: int, number: int, mid: int) -> Message:
    return Message.model_validate(
        {
            "message_id": mid,
            "date": datetime.now(UTC),
            "chat": {"id": uid, "type": "private"},
            "from": {"id": uid, "is_bot": False, "first_name": "A"},
            "contact": {
                "phone_number": f"09{number:09}",
                "first_name": "A",
                "user_id": uid,
            },
        }
    )


async def _elapse(engine: AsyncEngine, uid: int, seconds: int) -> None:
    async with engine.begin() as db:
        await db.execute(
            text("""
                UPDATE shop.phone_challenges SET
                  created_at=created_at - make_interval(secs=>:seconds),
                  resend_at=resend_at - make_interval(secs=>:seconds),
                  expires_at=expires_at - make_interval(secs=>:seconds)
                WHERE user_id=:uid
            """),
            {"seconds": seconds, "uid": uid},
        )


async def exercise(engine: AsyncEngine) -> None:
    async with engine.begin() as db:
        await db.execute(
            text(
                "INSERT INTO shop.customers (user_id) SELECT generate_series(91001,91009)"
            )
        )

    codes: list[str] = []
    mode = "sent"

    def send(request: httpx.Request) -> httpx.Response:
        codes.append(json.loads(request.content)["Parameters"][0]["Value"])
        if mode == "timeout":
            raise httpx.ReadTimeout("timeout")
        if mode == "crash":
            raise InterruptedError
        if mode == "rejected":
            return httpx.Response(200, json={"status": 0})
        return httpx.Response(
            200, json={"status": 1, "data": {"messageId": len(codes)}}
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(send)) as client:
        key = SecretStr("ab" * 32)
        private = PrivateData(key)
        service = PhoneVerification(
            engine, SecretStr("fake" * 8), SmsIr(SecretStr("test"), client), key
        )
        policy = SmsPolicy(template_id=1, max_attempts=2)

        async def submit(
            uid: int, number: int, mid: int = 1, rules: SmsPolicy = policy
        ) -> Result:
            return await service.request(
                _contact(uid, number, mid), waiting_for_contact=True, policy=rules
            )

        # ثبت پیش از اثر خارجی و تایید فقط یک بار، حتی با دو درخواست هم‌زمان
        assert set(await asyncio.gather(submit(91001, 1), submit(91001, 1))) == {
            Result.SENT,
            Result.LIMITED,
        }
        assert len(codes) == 1
        async with engine.connect() as db:
            assert await db.scalar(
                text(
                    "SELECT verified_at IS NULL AND phone_encrypted IS NULL FROM shop.customers WHERE user_id=91001"
                )
            )
            pending = await db.scalar(
                text(
                    "SELECT phone_encrypted FROM shop.phone_challenges WHERE user_id=91001"
                )
            )
            mobile = f"+989{1:09}"
            assert isinstance(pending, bytes) and mobile.encode() not in pending
            assert (
                private.decrypt(pending, purpose="phone_otp:1", user_id=91001) == mobile
            )
        assert await service.confirm(91002, 1, codes[0]) is Result.EXPIRED
        code = codes[0].translate(str.maketrans("0123456789", "۰۱۲۳۴۵۶۷۸۹"))
        assert set(
            await asyncio.gather(
                service.confirm(91001, 1, code), service.confirm(91001, 1, code)
            )
        ) == {Result.VERIFIED, Result.ALREADY_VERIFIED}
        async with engine.connect() as db:
            verified = await db.scalar(
                text("SELECT phone_encrypted FROM shop.customers WHERE user_id=91001")
            )
            assert isinstance(verified, bytes) and verified != pending
            assert private.decrypt(verified, purpose="phone", user_id=91001) == mobile
        assert await submit(91001, 2, 2) is Result.ALREADY_VERIFIED
        assert await submit(91002, 1) is Result.NUMBER_IN_USE

        # یک شماره با دو حساب، هم در ارسال و هم ثبت نهایی
        outcomes = await asyncio.gather(submit(91002, 2), submit(91003, 2))
        assert set(outcomes) == {Result.SENT, Result.LIMITED}
        first, second = (91002, 91003) if outcomes[0] == Result.SENT else (91003, 91002)
        await _elapse(engine, first, 65)
        assert await submit(first, 2) is Result.LIMITED
        assert await submit(second, 2, 2) is Result.SENT
        assert len(codes) == 3
        assert set(
            await asyncio.gather(
                service.confirm(first, 1, codes[1]),
                service.confirm(second, 2, codes[2]),
            )
        ) == {Result.VERIFIED, Result.NUMBER_IN_USE}

        assert await submit(91004, 4) is Result.SENT
        assert await service.confirm(91004, 1, "invalid") is Result.WRONG_CODE
        assert await service.confirm(91004, 1, codes[-1] + "0") is Result.EXHAUSTED
        assert await service.confirm(91004, 1, codes[-1]) is Result.EXHAUSTED
        await _elapse(engine, 91004, 65)
        limited = SmsPolicy(template_id=1, hourly_limit=1)
        assert await submit(91004, 5, 2, limited) is Result.LIMITED
        assert await submit(91005, 4, 2, limited) is Result.LIMITED

        # وقفه قبل از ثبت نتیجه و پاسخ نامعلوم، بدون ارسال دوباره
        mode = "timeout"
        assert await submit(91005, 5) is Result.UNKNOWN
        await _elapse(engine, 91005, 65)
        assert await submit(91005, 5, 2) is Result.LIMITED
        assert await service.confirm(91005, 1, codes[-1]) is Result.VERIFIED
        mode = "crash"
        try:
            await submit(91006, 6)
        except InterruptedError:
            pass
        else:
            raise AssertionError("Missing interruption")
        await _elapse(engine, 91006, 65)
        assert await submit(91006, 6, 2) is Result.LIMITED
        assert await service.confirm(91006, 1, codes[-1]) is Result.VERIFIED
        mode = "rejected"
        assert await submit(91007, 7) is Result.REJECTED
        assert await service.confirm(91007, 1, codes[-1]) is Result.EXPIRED
        mode = "sent"
        assert await submit(91008, 8) is Result.SENT
        await service.cancel(91008, 1)
        assert await service.confirm(91008, 1, codes[-1]) is Result.EXPIRED
        assert await submit(91009, 9) is Result.SENT
        await _elapse(engine, 91009, 130)
        assert await service.confirm(91009, 1, codes[-1]) is Result.EXPIRED
        assert len(codes) == 9
        async with engine.connect() as db:
            assert not await db.scalar(
                text("""
                SELECT count(*) FROM shop.phone_challenges
                WHERE user_id BETWEEN 91001 AND 91009
                  AND (phone_encrypted IS NOT NULL OR code_digest IS NOT NULL)
            """)
            )
        assert await submit(91009, 9, 2) is Result.SENT
        await _elapse(engine, 91009, 130)
        await purge_expired(engine)
        async with engine.connect() as db:
            assert await db.scalar(
                text("""
                SELECT phone_encrypted IS NULL AND code_digest IS NULL
                FROM shop.phone_challenges WHERE user_id=91009 AND message_id=2
            """)
            )
        await _elapse(engine, 91009, 3600)
        await purge_expired(engine)
        async with engine.connect() as db:
            assert not await db.scalar(
                text("SELECT count(*) FROM shop.phone_challenges WHERE user_id=91009")
            )
