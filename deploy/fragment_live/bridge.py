"""پل یک‌بارمصرف TON Connect فقط برای نمایش اتصال و دریافت اثبات."""

import asyncio
import base64
import json
from urllib.parse import urlencode

import httpx
from nacl.public import Box, PrivateKey, PublicKey

from app.fragment_source import decode_response
from app.fragment_source.client import Payer, check_http_status
from app.fragment_source.connection import Unavailable
from app.fragment_source.oauth import Display
from app.fragment_source.session import Answer, Challenge
from app.fragment_source.transport import ROOT, Wire, _backoff
from deploy.fragment_review import normalize_payer

BRIDGES = {
    "tonkeeper": "https://bridge.tonapi.io/bridge/events",
    "mytonwallet": "https://tonconnectbridge.mytonwallet.org/bridge/events",
    "telegram-wallet": "https://walletbot.me/tonconnect-bridge/bridge/events",
    "tonhub": "https://connect.tonhubapi.com/tonconnect/events",
}


def _answer(data: bytes, key: PrivateKey, payer: Payer) -> Answer:
    try:
        packet = decode_response(data)
        peer = PublicKey(bytes.fromhex(str(packet["from"])))
        clear = Box(key, peer).decrypt(
            base64.b64decode(str(packet["message"]), validate=True)
        )
        event = decode_response(clear)
        payload = event["payload"]
        if event["event"] != "connect" or not isinstance(payload, dict):
            raise ValueError
        items = payload["items"]
        if not isinstance(items, list) or len(items) != 2:
            raise ValueError
        (account,) = [item.copy() for item in items if item["name"] == "ton_addr"]
        (proof,) = [item for item in items if item["name"] == "ton_proof"]
        account.pop("name")
        if (
            set(account) != {"chain", "address", "publicKey", "walletStateInit"}
            or account["chain"] != "-239"
        ):
            raise ValueError
        received = normalize_payer(
            Payer(account["address"], account["publicKey"], account["walletStateInit"])
        )
        if payer != received or not isinstance(payload["device"], dict):
            raise ValueError
        return Answer(
            payer.account().encode(), json.dumps(proof).encode(), payload["device"]
        )
    except Exception:  # noqa: BLE001 - خطای رمزگشایی و داده کیف محرمانه‌اند
        raise Unavailable("session") from None


async def connect(
    wire: Wire,
    challenge: Challenge,
    payer: Payer,
    app: str,
    display: Display,
    *,
    backend: httpx.MockTransport | None = None,
) -> Answer:
    if (
        app not in BRIDGES
        or challenge.address != payer.address
        or challenge.domain != "fragment.com"
    ):
        raise Unavailable("changed")
    key = PrivateKey.generate()
    handle = bytes(key.public_key).hex()
    request = {
        "manifestUrl": ROOT + "tonconnect-manifest.json",
        "items": [
            {"name": "ton_addr"},
            {"name": "ton_proof", "payload": challenge.payload},
        ],
    }
    link = "tc://?" + urlencode(
        {"v": 2, "id": handle, "r": json.dumps(request, separators=(",", ":"))}
    )
    try:
        async with backend or httpx.AsyncHTTPTransport(
            trust_env=False, retries=0
        ) as client:
            req = httpx.Request(
                "GET",
                BRIDGES[app],
                params={"client_id": handle},
                headers={"Accept": "text/event-stream", "Accept-Encoding": "identity"},
            )
            async with asyncio.timeout(wire.connection.timeout):
                response = await client.handle_async_request(req)
            try:
                if response.status_code == 429:
                    await wire.vault.pause(
                        _backoff(
                            response.headers.get("retry-after"),
                            wire.connection.rate_floor,
                        )
                    )
                check_http_status(response.status_code)
                if (
                    response.headers.get("content-type", "").split(";")[0]
                    != "text/event-stream"
                    or response.headers.get("content-encoding", "identity")
                    != "identity"
                ):
                    raise Unavailable("response")
                await display(link)
                remaining = 131072
                pending = b""
                async for chunk in response.aiter_raw():
                    remaining -= len(chunk)
                    if remaining < 0:
                        raise Unavailable("response")
                    pending += chunk
                    while b"\n" in pending:
                        line, _, pending = pending.partition(b"\n")
                        if line.startswith(b"data:") and line[5:].strip() not in (
                            b"",
                            b"heartbeat",
                        ):
                            return _answer(line[5:].strip(), key, payer)
                raise Unavailable("offline")
            finally:
                await response.aclose()
    except (httpx.HTTPError, OSError, TimeoutError):
        raise Unavailable("offline") from None
