"""خواندن مستقل دو تراکنش نهایی از TON Center v3. فقط شبکه اصلی."""

import asyncio
import base64
import logging
import re
from dataclasses import dataclass

import httpx
from ton_core import Cell

from app.fragment_source import Invoice, account_id, decode_response
from deploy.fragment_review import _CODE, _amount

from . import Stop
from .purchase import Plan, check


@dataclass(frozen=True, slots=True, repr=False)
class ChainPayment:
    transaction: bytes
    delivery_tx: bytes
    signed_body: bytes
    fee: int
    at: int


def _hash(value: object) -> bytes:
    check(isinstance(value, str), "chain_hash")
    raw = str(value)
    if re.fullmatch("[a-fA-F0-9]{64}", raw):
        result = bytes.fromhex(raw)
    elif re.fullmatch("(?:[a-zA-Z0-9+/]{43}|[a-zA-Z0-9_-]{43})=?", raw):
        result = base64.b64decode(raw.rstrip("=") + "=", altchars=b"-_", validate=True)
        check(
            base64.urlsafe_b64encode(result).decode().rstrip("=")
            == raw.rstrip("=").replace("+", "-").replace("/", "_"),
            "chain_hash",
        )
    else:
        raise Stop("chain_hash")
    check(len(result) == 32 and any(result), "chain_hash")
    return result


def obj(value: object) -> dict[str, object]:
    if not isinstance(value, dict):
        raise Stop("chain_format")
    return value


def _account(value: object) -> bytes:
    if not isinstance(value, str):
        raise Stop("chain_account")
    return account_id(value.lower() if value.startswith("0:") else value)


def _final(tx: dict[str, object], address: str) -> bytes:
    check(_account(tx["account"]) == account_id(address), "chain_account")
    # OpenAPI مقدار عددی می‌دهد. MarshalJSON نمایه‌ساز نام متناظر را می‌فرستد.
    finality = tx.get("finality")
    check(
        type(tx.get("mc_block_seqno")) is int
        and int(str(tx["mc_block_seqno"])) > 0
        and (type(finality) is int and finality == 2 or finality == "finalized")
        and tx.get("emulated") is False,
        "chain_finality",
    )
    desc = obj(tx["description"])
    check(
        desc.get("aborted") is False
        and desc.get("destroyed") is False
        and desc.get("bounce") is None
        and desc.get("type") == "ord",
        "chain_execution",
    )
    compute = obj(desc["compute_ph"])
    check(
        compute.get("success") is True
        and compute.get("skipped") is False
        and type(compute.get("exit_code")) is int
        and compute["exit_code"] == 0,
        "chain_compute",
    )
    action = obj(desc["action"])
    check(
        action.get("success") is True
        and action.get("valid") is True
        and action.get("no_funds") is False
        and type(action.get("result_code")) is int
        and action["result_code"] == 0
        and type(action.get("skipped_actions")) is int
        and action["skipped_actions"] == 0,
        "chain_action",
    )
    return _hash(tx["hash"])


def _outgoing(tx: dict[str, object]) -> dict[str, object]:
    rows = tx["out_msgs"]
    if not isinstance(rows, list) or len(rows) != 1:
        raise Stop("chain_count")
    return obj(rows[0])


def verify(
    plan: Plan, signed: bytes, source: dict[str, object], target: dict[str, object]
) -> ChainPayment:
    """همان بدنه امضا شده، خروجی دقیق و ورود نهایی همان پیام به مقصد."""
    return _verify(
        plan.invoice,
        signed,
        source,
        target,
        sender=plan.expected.sender_address,
        checked=plan.estimate.checked_at,
        balance=plan.balance,
        fee_cap=plan.scope.fee_cap,
    )


def _verify(
    invoice: Invoice,
    signed: bytes,
    source: dict[str, object],
    target: dict[str, object],
    *,
    sender: str,
    checked: int,
    balance: int,
    fee_cap: int,
) -> ChainPayment:
    (message,) = invoice.messages
    first = _final(source, sender)
    last = _final(target, message.address)
    check(
        first != last
        and source.get("end_status") == "active"
        and source.get("orig_status", "active") == "active"
        and source.get("total_fees_extra_currencies") in (None, {}),
        "chain_transaction",
    )
    incoming = obj(source["in_msg"])
    check(
        "source" in incoming
        and incoming["source"] is None
        and incoming.get("init_state") is None
        and _account(incoming["destination"]) == account_id(sender)
        and _hash(obj(incoming["message_content"])["hash"]) == signed,
        "chain_signed",
    )
    out = _outgoing(source)
    received = obj(target["in_msg"])
    check(_hash(out["hash"]) == _hash(received["hash"]), "chain_link")
    check(message.payload is not None, "chain_payload")
    expected = Cell.one_from_boc(message.payload).hash
    for msg in (out, received):
        check(
            _account(msg["source"]) == account_id(sender)
            and _account(msg["destination"]) == account_id(message.address)
            and _amount(msg["value"]) == message.amount
            and msg.get("bounced") is False
            and msg.get("init_state") is None
            and msg.get("value_extra_currencies") in (None, {})
            and _hash(obj(msg["message_content"])["hash"]) == expected,
            "chain_message",
        )
    at = _amount(source["now"])
    delivered_at = _amount(target["now"])
    check(
        checked <= at < invoice.valid_until
        and at <= delivered_at
        and _amount(source["mc_block_seqno"]) <= _amount(target["mc_block_seqno"]),
        "chain_time",
    )
    old, new = obj(source["account_state_before"]), obj(source["account_state_after"])
    for row in (old, new):
        check(
            row.get("account_status", "active") == "active"
            and ("code_hash" not in row or _hash(row["code_hash"]) == _CODE.hash),
            "chain_account",
        )
    before = _amount(old["balance"])
    after = _amount(new["balance"])
    fee = before - after - message.amount
    check(
        before == balance
        and 0 < fee <= fee_cap
        and (
            "fwd_fee" not in received
            or _amount(received["fwd_fee"]) == _amount(out["fwd_fee"])
        )
        and fee == _amount(source["total_fees"]) + _amount(out["fwd_fee"]),
        "chain_fee",
    )
    return ChainPayment(first, last, signed, fee, delivered_at)


async def _exchange(
    request: httpx.Request, rpc_timeout: float, limit: int
) -> dict[str, object]:
    # استفاده مستقیم از حمل‌ونقل، بدون ثبت URL حاوی اثر پیام توسط HTTPX.
    check(
        request.url.scheme == "https"
        and request.url.host == "toncenter.com"
        and request.url.port is None
        and (request.method, request.url.path)
        in {
            ("GET", "/api/v3/transactionsByMessage"),
            ("POST", "/api/v2/sendBocReturnHash"),
        },
        "chain_endpoint",
    )
    check(type(rpc_timeout) in (float, int) and 0 < rpc_timeout < 60, "clock")
    check(
        not any(
            logging.getLogger(name).isEnabledFor(logging.DEBUG)
            for name in ("httpcore.connection", "httpcore.http11")
        ),
        "chain_logging",
    )
    async with (
        asyncio.timeout(rpc_timeout),
        httpx.AsyncHTTPTransport(trust_env=False, retries=0) as transport,
    ):
        response = await transport.handle_async_request(request)
        try:
            check(
                response.status_code == 200
                and response.headers.get("content-encoding", "identity").lower()
                == "identity",
                "chain_response",
            )
            raw = bytearray()
            async for block in response.aiter_raw(8192):
                check(len(raw) + len(block) <= limit, "chain_size")
                raw.extend(block)
            try:
                data = decode_response(bytes(raw))
            except ValueError:
                raise Stop("chain_response") from None
            check(
                "error" not in data and data.get("ok", True) is True, "chain_response"
            )
            return data
        finally:
            await response.aclose()


async def _read(key: str, binding: bytes, rpc_timeout: float) -> dict[str, object]:
    check(
        key in ("msg_hash", "body_hash")
        and type(binding) is bytes
        and len(binding) == 32
        and any(binding),
        "chain_hash",
    )
    params = {key: binding.hex(), "direction": "in", "limit": "2"}
    request = httpx.Request(
        "GET",
        "https://toncenter.com/api/v3/transactionsByMessage",
        params=params,
        headers={"Accept-Encoding": "identity"},
    )
    records = (await _exchange(request, rpc_timeout, 256 * 1024)).get("transactions")
    if not isinstance(records, list) or len(records) != 1:
        raise Stop("chain_ambiguous")
    return obj(records[0])


async def observe(
    plan: Plan, signed: bytes, *, rpc_timeout: float, interval: float
) -> ChainPayment:
    check(
        type(rpc_timeout) in (float, int)
        and 0 < rpc_timeout < 60
        and type(interval) in (float, int)
        and 1 <= interval < 60,
        "clock",
    )
    try:
        tx = await _read("body_hash", signed, rpc_timeout)
        _final(tx, plan.expected.sender_address)
        check(
            _hash(obj(obj(tx["in_msg"])["message_content"])["hash"]) == signed,
            "chain_signed",
        )
        outbound = _hash(_outgoing(tx)["hash"])
        await asyncio.sleep(interval)
        other = await _read("msg_hash", outbound, rpc_timeout)
        return verify(plan, signed, tx, other)
    except Stop:
        raise
    except (ValueError, KeyError, TypeError):
        raise Stop("chain_format") from None
    except Exception:  # noqa: BLE001 - خطای شبکه یا پاسخ حاوی اطلاعات سفارش است
        raise Stop("chain_unavailable") from None
