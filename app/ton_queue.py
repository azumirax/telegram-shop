"""صف اعلان مستقل از ارسال به تلگرام، همراه با نتیجه مالی در یک تراکنش."""

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection


async def enqueue(
    db: AsyncConnection, actor: int, kind: str, reference: str, event: str
) -> None:
    await db.execute(
        text("""
        INSERT INTO shop.ton_notices(event,recipient,kind,reference,available_at)
        VALUES (:event,:actor,:kind,:ref,clock_timestamp()+make_interval(secs=>:delay))
        ON CONFLICT DO NOTHING
    """),
        {
            "event": event,
            "actor": actor,
            "kind": kind,
            "ref": reference,
            "delay": 15 if kind == "unknown" else 0,
        },
    )
