"""پل یک‌بارمصرف TON Connect فقط برای نمایش اتصال و دریافت اثبات."""

import asyncio
import base64
import json
import re
from urllib.parse import urlencode

import httpx
from nacl.exceptions import CryptoError
from nacl.public import Box, PrivateKey, PublicKey

from app.fragment_source import decode_response
from app.fragment_source.client import Payer, check_http_status
from app.fragment_source.connection import Unavailable
from app.fragment_source.oauth import Display
from app.fragment_source.ownership import WalletError
from app.fragment_source.session import Answer, Challenge
from app.fragment_source.transport import ROOT, Wire, _backoff
from deploy.fragment_review import normalize_payer

BRIDGES = {
    "tonkeeper": "https://bridge.tonapi.io/bridge/events",
    "mytonwallet": "https://tonconnectbridge.mytonwallet.org/bridge/events",
    "telegram-wallet": "https://walletbot.me/tonconnect-bridge/bridge/events",
    "tonhub": "https://connect.tonhubapi.com/tonconnect/events",
}


def _decrypt(data: bytes, key: PrivateKey) -> dict[str, object]:
    try:
        packet = decode_response(data)
        sender, message = packet["from"], packet["message"]
        if (
            not isinstance(sender, str)
            or not re.fullmatch("[a-fA-F0-9]{64}", sender)
            or not isinstance(message, str)
        ):
            raise ValueError
        peer = PublicKey(bytes.fromhex(sender))
        encrypted = base64.b64decode(message, validate=True)
    except (ValueError, KeyError, TypeError):
        raise WalletError("bridge_packet") from None
    try:
        clear = Box(key, peer).decrypt(encrypted)
    except (CryptoError, ValueError, TypeError):
        raise WalletError("bridge_decrypt") from None
    try:
        return decode_response(clear)
    except ValueError:
        raise WalletError("wallet_event") from None


def _account(item: dict[str, object], expected: Payer) -> Payer:
    """ورودی خام ton_addr فقط network دارد. chain در سمت Fragment ساخته می‌شود."""
    if "chain" in item or item.get("network") != "-239":
        raise WalletError("account_network")
    if item.keys() != {"name", "address", "network", "publicKey", "walletStateInit"}:
        raise WalletError("account_format")
    address, public, state = item["address"], item["publicKey"], item["walletStateInit"]
    if not isinstance(address, str) or address.lower() != expected.address:
        raise WalletError("account_address")
    if not isinstance(public, str) or public.lower() != expected.public_key.lower():
        raise WalletError("account_public_key")
    if not isinstance(state, str) or not re.fullmatch(
        r"[A-Za-z0-9+/]{1,8192}={0,2}", state
    ):
        raise WalletError("account_state_init")
    try:
        received = normalize_payer(Payer(address.lower(), public.lower(), state))
    except ValueError:
        raise WalletError("account_state_init") from None
    if received != expected:
        raise WalletError("account_state_init")
    return received


def _failure(error: object) -> WalletError:
    # فقط کدهای ثابت. متن و داده خطای کیف از این مرز بیرون نمی‌روند.
    code = error.get("code") if isinstance(error, dict) else None
    if type(code) is int:
        if code == 300:
            return WalletError("wallet_declined")
        if code in (2, 3):
            return WalletError("wallet_manifest")
        if code == 400:
            return WalletError("wallet_unsupported")
    return WalletError("wallet_response_error")


def _answer(data: bytes, key: PrivateKey, payer: Payer) -> Answer:
    event = _decrypt(data, key)
    payload = event.get("payload")
    if event.get("event") == "connect_error":
        raise _failure(payload)
    if (
        event.get("event") != "connect"
        or not isinstance(payload, dict)
        or "response" in event
    ):
        raise WalletError("wallet_event")
    items = payload.get("items")
    if (
        not isinstance(items, list)
        or len(items) != 2
        or not all(isinstance(i, dict) for i in items)
    ):
        raise WalletError("wallet_items")
    address, proof = items
    if address.get("name") == "ton_proof":
        address, proof = proof, address
    if address.get("name") != "ton_addr" or proof.get("name") != "ton_proof":
        raise WalletError("wallet_items")
    for item in items:
        if "error" in item:
            raise _failure(item["error"])
    received = _account(address, payer)
    device = payload.get("device")
    if not isinstance(device, dict):
        raise WalletError("wallet_device")
    return Answer(received.account().encode(), json.dumps(proof).encode(), device)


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
            {"name": "ton_addr", "network": "-239"},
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
