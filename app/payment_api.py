"""ورودی‌های عمومی بزن به کارت فقط زمان استعلام را جلو می‌اندازند."""

import hashlib
import json
import re
from html import escape
from typing import Any
from uuid import UUID

from fastapi import APIRouter, Request, Response
from fastapi.responses import HTMLResponse
from pydantic import SecretStr
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from app.bezanbecard import Environment, _payment_id, _unique
from app.payment_signatures import valid_return, valid_webhook
from app.private_data import PrivateData
from app.providers import signing_secret

router = APIRouter(prefix="/payments/bezanbecard")


async def _wake(
    db: AsyncConnection,
    payment: str,
    environment: Environment,
    reference: str = "",
    signer: UUID | None = None,
) -> None:
    await db.execute(
        text("""
        UPDATE shop.payments p SET next_check=clock_timestamp()
        WHERE (p.payment_id=:payment OR (p.payment_id IS NULL AND p.operation::text=:reference))
          AND p.environment=:env AND (CAST(:signer AS uuid) IS NULL OR p.webhook_id=:signer)
    """),
        {
            "payment": payment,
            "env": environment,
            "reference": reference,
            "signer": signer,
        },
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
        rows = await db.execute(
            text(
                "SELECT return_id,environment FROM shop.payments WHERE payment_id=:id"
            ),
            {"id": q["payment"]},
        )
        for signer, environment in rows:
            secret = await signing_secret(
                db, PrivateData(state.data_key), "return", signer
            )
            if valid_return(q["payment"], q["status"], q["signature"], secret):
                await _wake(db, q["payment"], environment)
                return True
        return False


async def _signer(
    db: AsyncConnection, key: SecretStr, body: bytes, header: str
) -> tuple[UUID, Environment] | None:
    # Verify raw bytes first. Include old webhook keys on in-flight orders,
    # even when the deployment has since changed the selected environment.
    rows = await db.execute(
        text("""
        SELECT id,environment FROM shop.signing_keys WHERE kind='webhook' AND id IN (
            SELECT webhook_id FROM shop.providers WHERE name='gateway'
            UNION SELECT webhook_id FROM shop.gateway_standby
            UNION SELECT webhook_id FROM shop.payments p
            JOIN shop.deposits d ON p.operation=d.id
            WHERE p.next_check IS NOT NULL OR p.checking IS NOT NULL OR d.state IN ('open','unknown','sending')
                OR p.created_at>now()-interval '4 days'
        )
    """)
    )
    for uid, environment in rows:
        secret = await signing_secret(db, PrivateData(key), "webhook", uid)
        if valid_webhook(body, header, secret):
            return UUID(str(uid)), environment
    return None


def _event(body: bytes, environment: Environment) -> tuple[str, str, str, str]:
    data: Any = json.loads(body.decode("utf-8"), object_pairs_hook=_unique)
    live = environment == "production"
    if not isinstance(data, dict) or data.get("livemode", live) is not live:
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
    if item.get("livemode", live) is not live:
        raise ValueError("Invalid event")
    if isinstance(item.get("object"), dict):
        item = item["object"]
    if item.get("livemode", live) is not live or (
        live and not data.get("livemode") and not item.get("livemode")
    ):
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
        signature = await _signer(db, state.data_key, body, headers[0])
        if not signature:
            return Response(status_code=400)
        signer, environment = signature
        try:
            uid, kind, pid, ref = _event(body, environment)
        except (TypeError, ValueError, RecursionError):
            return Response(status_code=400)
        if environment == "production":
            uid = "production:" + uid
        digest = hashlib.sha256(body).digest()
        saved = await db.scalar(
            text("""
            INSERT INTO shop.payment_events(event_id,kind,payment_id,signing_key,digest,environment)
            VALUES (:id,:kind,nullif(:pid,''),:key,:digest,:env)
            ON CONFLICT(event_id) DO NOTHING RETURNING event_id
        """),
            {
                "id": uid,
                "kind": kind,
                "pid": pid,
                "key": signer,
                "digest": digest,
                "env": environment,
            },
        )
        if saved and pid:
            await _wake(db, pid, environment, ref, signer)
        elif not saved and digest != await db.scalar(
            text("SELECT digest FROM shop.payment_events WHERE event_id=:id"),
            {"id": uid},
        ):
            return Response(status_code=400)
    return Response(status_code=200)


@router.get("/return")
async def payment_return(request: Request) -> HTMLResponse:
    valid = await returned(request)
    if valid:
        heading = "نتیجه پرداخت را در ربات ببینید"
        message = "وضعیت پرداخت در ربات به‌روز می‌شود."
        icon = '<circle cx="12" cy="12" r="10"/><path d="M12 6v6h5"/>'
    else:
        heading = "پیوند بازگشت معتبر نیست"
        message = "برای پیگیری، وضعیت پرداخت را در ربات ببینید."
        icon = '<path d="M10 4a2.3 2.3 0 0 1 4 0l8 14a2 2 0 0 1-2 3H4a2 2 0 0 1-2-3zM12 9v4m0 4h.01"/>'
    style = escape(getattr(request.app.state, "return_style", ""))
    css = f'<link rel="stylesheet" href="{style}">' if style else ""
    # Neither the URL parameters nor the reported payment state are reflected.
    return HTMLResponse(
        f"""<!doctype html>
<html dir="rtl" lang="fa"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="robots" content="noindex,nofollow"><title>{heading}</title>{css}</head>
<body><main class="payment-return"><section class="panel">
<div class="icon {"" if valid else "invalid"}" aria-hidden="true">
<svg viewBox="0 0 24 24" width="28" height="28" fill="none" stroke="currentColor" stroke-linecap="round" stroke-linejoin="round">{icon}</svg></div>
<h1>{heading}</h1><p>{message}</p><p><b>حساب کاربری ← سوابق واریز</b></p>
<p>تا مشخص شدن نتیجه، دوباره واریز نکنید.</p>
</section></main></body></html>""",
        status_code=200 if valid else 400,
    )
