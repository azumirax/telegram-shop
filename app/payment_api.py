"""ورودی‌های عمومی بزن به کارت فقط زمان استعلام را جلو می‌اندازند."""

import hashlib
import json
import re
from typing import Any
from uuid import UUID

from fastapi import APIRouter, Request, Response
from pydantic import SecretStr
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from app.bezanbecard import _payment_id, _unique
from app.payment_signatures import valid_return, valid_webhook
from app.private_data import PrivateData
from app.providers import signing_secret

router = APIRouter(prefix="/payments/bezanbecard")


async def _wake(
    db: AsyncConnection, payment: str, reference: str = "", signer: UUID | None = None
) -> None:
    await db.execute(
        text("""
        UPDATE shop.payments p SET next_check=clock_timestamp()
        WHERE (p.payment_id=:payment OR (p.payment_id IS NULL AND p.operation::text=:reference))
          AND (CAST(:signer AS uuid) IS NULL OR p.webhook_id=:signer OR
            :signer=(SELECT webhook_id FROM shop.providers WHERE name='gateway'))
    """),
        {"payment": payment, "reference": reference, "signer": signer},
    )


async def returned(request: Request) -> bool:
    q = request.query_params
    if (
        set(q) != {"payment", "status", "signature"}
        or len(q.multi_items()) != 3
        or not _payment_id(q["payment"])
    ):
        return False
    state = request.app.state
    async with state.engine.begin() as db:
        signer = await db.scalar(
            text("SELECT return_id FROM shop.payments WHERE payment_id=:id"),
            {"id": q["payment"]},
        )
        if not signer:
            return False
        secret = await signing_secret(db, PrivateData(state.data_key), "return", signer)
        if not valid_return(q["payment"], q["status"], q["signature"], secret):
            return False
        await _wake(db, q["payment"])
        return True


async def _signer(
    db: AsyncConnection, key: SecretStr, body: bytes, header: str
) -> UUID | None:
    # The signature is checked on the exact bytes before any JSON decoding.
    rows = await db.scalars(
        text("""
        SELECT webhook_id FROM shop.providers WHERE name='gateway' AND webhook_id IS NOT NULL
        UNION SELECT webhook_id FROM shop.payments
        WHERE next_check IS NOT NULL OR checking IS NOT NULL OR created_at>now()-interval '4 days'
    """)
    )
    for uid in rows:
        secret = await signing_secret(db, PrivateData(key), "webhook", uid)
        if valid_webhook(body, header, secret):
            return UUID(str(uid))
    return None


def _event(body: bytes) -> tuple[str, str, str, str]:
    data: Any = json.loads(body.decode("utf-8"), object_pairs_hook=_unique)
    if not isinstance(data, dict) or data.get("livemode", False) is not False:
        raise ValueError("Invalid event")
    uid, kind = data.get("id"), data.get("type")
    if (
        not isinstance(uid, str)
        or not re.fullmatch(r"[A-Za-z0-9_-]{1,160}", uid)
        or not isinstance(kind, str)
        or not re.fullmatch(r"[a-z_.]{1,96}", kind)
    ):
        raise ValueError("Invalid event")
    item = data.get("data")
    if not isinstance(item, dict):
        raise TypeError("Invalid event")
    if isinstance(item.get("object"), dict):
        item = item["object"]
    if item.get("livemode", False) is not False:
        raise ValueError("Invalid event")
    pid = item.get("id" if kind.startswith("payment.") else "payment")
    if isinstance(pid, dict):
        pid = pid.get("id")
    if not isinstance(pid, str) or not _payment_id(pid):
        if kind.startswith("payment."):
            raise ValueError("Invalid payment")
        pid = ""
    reference = item.get("reference")
    return (
        uid,
        kind,
        pid,
        reference if isinstance(reference, str) and len(reference) == 36 else "",
    )


@router.post("/webhook")
async def webhook(request: Request) -> Response:
    headers = request.headers.getlist("Bezanbecard-Signature")
    if len(headers) != 1 or len(headers[0]) > 2048:
        return Response(status_code=400)
    raw = bytearray()
    async for chunk in request.stream():
        if len(raw) + len(chunk) > 65536:
            return Response(status_code=413)
        raw.extend(chunk)
    body = bytes(raw)
    state = request.app.state
    async with state.engine.begin() as db:
        signer = await _signer(db, state.data_key, body, headers[0])
        if not signer:
            return Response(status_code=400)
        try:
            uid, kind, pid, ref = _event(body)
        except (TypeError, ValueError, RecursionError):
            return Response(status_code=400)
        digest = hashlib.sha256(body).digest()
        saved = await db.scalar(
            text("""
            INSERT INTO shop.payment_events(event_id,kind,payment_id,signing_key,digest)
            VALUES (:id,:kind,nullif(:pid,''),:key,:digest)
            ON CONFLICT(event_id) DO NOTHING RETURNING event_id
        """),
            {"id": uid, "kind": kind, "pid": pid, "key": signer, "digest": digest},
        )
        if saved and pid:
            await _wake(db, pid, ref, signer)
        elif not saved and digest != await db.scalar(
            text("SELECT digest FROM shop.payment_events WHERE event_id=:id"),
            {"id": uid},
        ):
            return Response(status_code=400)
    return Response(status_code=200)


@router.get("/return")
async def payment_return(request: Request) -> Response:
    return Response(status_code=200 if await returned(request) else 400)
