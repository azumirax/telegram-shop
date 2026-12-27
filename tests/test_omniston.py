"""قرارداد جریان پیشنهاد با سوکت ساختگی، بدون شناسه یا اتصال واقعی."""

import asyncio
import json
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from websockets.asyncio.client import ClientConnection
from websockets.protocol import State

from app import omniston
from app.omniston import Omniston, QuoteUnavailable, gross_output
from app.ton_pricing import NANO

_RPC = "stonfi.omni.v1beta8.QuoteRpc.Quote"
_INPUT = {"ton": {"jetton": "EQCxE6mUtQJKFnGfaROTKOt1lZbDiiX1kCixRv7Nw2Id_sDs"}}
_OUTPUT: dict[str, object] = {"ton": {"native": {}}}
_RFQ = "a1" * 32
_TIME = datetime.fromtimestamp(1798311737, UTC)
_SAMPLE = (
    # Requested TON, microUSDT, net nanoTON, minimum nanoTON, impact in pips.
    (1, 738667, 1000000775, 995000772, 0),
    (10, 7386682, 10000000517, 9950000515, 3),
    (100, 73869450, 100000000824, 99500000820, 39),
    (1000, 738958200, 1000000000580, 995000000578, 396),
)
_COVER = (101, 74445380, 101000000839, 100495000835, 40)


def _wire(sample: tuple[int, int, int, int, int] = _COVER) -> dict[str, Any]:
    _, amount, output, minimum, impact = sample
    step = {
        "input_asset": _INPUT,
        "output_asset": _OUTPUT,
        "chunks": [
            {
                "protocol": "route",
                "input_units": str(amount),
                "output_units": str(output),
            }
        ],
    }
    return {
        "rfq_id": _RFQ,
        "quote_id": "quote-1",
        "resolver_id": "resolver",
        "resolver_name": "Omniston",
        "input_asset": _INPUT,
        "output_asset": _OUTPUT,
        "input_units": str(amount),
        "output_units": str(output),
        "integrator_fee_units": "0",
        "protocol_fee_units": "0",
        "quote_timestamp": str(int(_TIME.timestamp())),
        "estimated_settlement_duration": "1",
        "gas_budget": "260000000",
        "estimated_gas_consumption": "12000000",
        "swap": {
            "routes": [{"steps": [step]}],
            "min_output_amount": str(minimum),
            "price_impact_pips": impact,
        },
    }


def _event(event: dict[str, Any], sub: int = 47) -> str:
    return json.dumps(
        {
            "jsonrpc": "2.0",
            "method": _RPC,
            "params": {"subscription": sub, "result": event},
        }
    )


class Stream:
    def __init__(self, patch: pytest.MonkeyPatch):
        self.now = _TIME + timedelta(milliseconds=300)
        self.ws = MagicMock(spec=ClientConnection)
        self.ws.state = State.OPEN
        self.queue: asyncio.Queue[str | Exception] = asyncio.Queue()
        self.ws.recv = AsyncMock(side_effect=self.recv)
        self.ws.send = AsyncMock()
        self.connect = MagicMock()
        self.connect.return_value.__aenter__.return_value = self.ws
        patch.setattr(omniston, "_Direct", self.connect)
        patch.setattr(omniston, "_now", lambda: self.now)

    async def recv(self) -> str:
        item = await self.queue.get()
        if isinstance(item, Exception):
            raise item
        return item

    def open(self, first: dict[str, Any] | None = None) -> None:
        self.queue.put_nowait('{"jsonrpc":"2.0","id":1,"result":47}')
        self.queue.put_nowait(_event({"ack": {"rfq_id": _RFQ}}))
        if first is not None:
            self.queue.put_nowait(_event({"quote_updated": first}))

    @property
    def sent(self) -> list[dict[str, Any]]:
        return [json.loads(call.args[0]) for call in self.ws.send.await_args_list]


@pytest.fixture(autouse=True)
def stream(monkeypatch: pytest.MonkeyPatch) -> Stream:
    return Stream(monkeypatch)


@pytest.mark.parametrize("sample", _SAMPLE)
def test_sample_volumes_and_only_read_only_operations(
    stream: Stream, sample: tuple[int, int, int, int, int]
) -> None:
    async def scenario() -> None:
        target, usdt, output, minimum, impact = sample
        stream.open(_wire(sample))
        async with Omniston().quote(output_nano=target * NANO) as live:
            q = live.current()
            assert (q.input_micro, q.output_nano, q.minimum_nano, q.impact_pips) == (
                usdt,
                output,
                minimum,
                impact,
            )
            assert q.as_of == _TIME and q.received_at == stream.now
            assert q.gas_nano == 260_000_000 and q.estimated_gas_nano == 12_000_000
            with pytest.raises(QuoteUnavailable, match="insufficient_output"):
                q.require_coverage(target * NANO, 0)
            live.check(q)
        with pytest.raises(QuoteUnavailable):
            live.current()
        assert stream.connect.call_args.args == ("wss://omni-ws.ston.fi",)
        assert stream.connect.call_args.kwargs["proxy"] is None
        assert stream.sent == [
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": _RPC,
                "params": {
                    "input_asset": _INPUT,
                    "output_asset": _OUTPUT,
                    "output_units": str(target * NANO),
                    "settlement_params": [
                        {
                            "swap": {
                                "max_price_slippage_pips": 5000,
                                "max_routes": 1,
                                "allow_risky_routes": False,
                            }
                        }
                    ],
                },
            },
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": _RPC + ".unsubscribe",
                "params": [47],
            },
        ]

    asyncio.run(scenario())


def test_gross_up_covers_gas_and_transfer_exactly_once(stream: Stream) -> None:
    async def scenario() -> None:
        stream.open(_wire())
        async with Omniston(sandbox=True).quote(input_micro=_COVER[1]) as live:
            q = live.current()
            q.require_coverage(100 * NANO, 235_000_835)
            with pytest.raises(QuoteUnavailable):
                q.require_coverage(100 * NANO, 235_000_836)
            gross = gross_output(100 * NANO, 235_000_835, q.gas_nano)
            required = 100 * NANO + 235_000_835 + q.gas_nano
            assert (gross - 1) * 995 < required * 1000 <= gross * 995
            assert stream.connect.call_args.args == ("wss://omni-ws-sandbox.ston.fi",)
            assert "output_units" not in stream.sent[0]["params"]

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "terms",
    [
        {"quote_id": ""},
        {"rfq_id": "b2" * 32},
        {"input_asset": _OUTPUT},
        {"output_asset": _INPUT},
        {"input_units": "74445.38"},
        {"input_units": True},
        {"order": {}},
        {"protocol_fee_units": None},
        {"integrator_fee_units": "4"},
        {"estimated_gas_consumption": "260000001"},
        {"gas_budget": "0"},
        {"quote_timestamp": "1798311732"},
        {"quote_timestamp": "1798311738"},
        {"swap": {"min_output_amount": None}},
        {"swap": {"min_output_amount": "100495000834"}},
        {"swap": {"routes": []}},
        {"swap": {"routes": [{}, {}]}},
        {"swap": {"price_impact_pips": -1}},
    ],
)
def test_ambiguous_or_unsafe_offer(stream: Stream, terms: dict[str, Any]) -> None:
    async def scenario() -> None:
        data = _wire()
        if "swap" in terms:
            data["swap"].update(terms["swap"])
        else:
            data.update(terms)
        stream.open(data)
        with pytest.raises(QuoteUnavailable):
            async with Omniston().quote(output_nano=101 * NANO):
                pytest.fail("unsafe quote")
        assert stream.sent[-1]["method"] == _RPC + ".unsubscribe"

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "output,input_micro",
    [(102 * NANO, None), (100 * NANO, None), (None, _COVER[1] + 1)],
)
def test_foreign_volume_is_not_scaled(
    stream: Stream, output: int | None, input_micro: int | None
) -> None:
    async def scenario() -> None:
        stream.open(_wire())
        with pytest.raises(QuoteUnavailable):
            async with Omniston().quote(output_nano=output, input_micro=input_micro):
                pytest.fail("wrong volume")

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "failure",
    [
        "no_quote",
        "disconnected",
        "changed_route",
        "foreign",
        "replay",
        "garbled",
        "older",
        "wrong_step",
    ],
)
def test_updates_invalidate_previous_decisions(stream: Stream, failure: str) -> None:
    async def scenario() -> None:
        stream.open(_wire())
        async with Omniston().quote(output_nano=101 * NANO) as live:
            first = live.current()
            stream.queue.put_nowait(_event({"keep_alive": {}}))
            await asyncio.sleep(0)
            live.check(first)
            second = {**_wire(), "quote_id": "quote-2"}
            stream.queue.put_nowait(_event({"quote_updated": second}))
            await asyncio.sleep(0)
            with pytest.raises(QuoteUnavailable, match="superseded"):
                live.check(first)
            updated = live.current()
            assert updated.quote_id == "quote-2"
            if failure == "no_quote":
                stream.queue.put_nowait(_event({"no_quote": {}}))
            elif failure == "disconnected":
                stream.queue.put_nowait(ConnectionResetError())
            elif failure == "garbled":
                stream.queue.put_nowait('{"jsonrpc":"2.0","jsonrpc":"2.0"}')
            else:
                third = {**second, "quote_id": "quote-3"}
                chunk = third["swap"]["routes"][0]["steps"][0]["chunks"][0]
                if failure == "changed_route":
                    chunk["protocol"] = "different"
                if failure == "wrong_step":
                    chunk["input_units"] = "1"
                if failure == "replay":
                    third["quote_id"] = "quote-2"
                if failure == "older":
                    third["quote_timestamp"] = "1798311736"
                stream.queue.put_nowait(
                    _event({"quote_updated": third}, 48 if failure == "foreign" else 47)
                )
            await asyncio.sleep(0)
            with pytest.raises(QuoteUnavailable):
                live.check(updated)
            with pytest.raises(QuoteUnavailable):
                live.current()

    asyncio.run(scenario())


def test_time_bound_and_socket_lifetime(stream: Stream) -> None:
    async def scenario() -> None:
        client = Omniston(timeout_ms=10)
        stream.open(_wire())
        async with client.quote(output_nano=101 * NANO) as live:
            q = live.current()
            with pytest.raises(QuoteUnavailable, match="busy"):
                async with client.quote(input_micro=1):
                    pytest.fail("overlap")
            stream.now = _TIME + timedelta(seconds=5)
            with pytest.raises(QuoteUnavailable):
                live.check(q)
            stream.now = q.received_at
            with pytest.raises(QuoteUnavailable):
                live.current()
        stream.open()
        with pytest.raises(QuoteUnavailable, match="connection"):
            async with client.quote(input_micro=1):
                pytest.fail("timeout")
        assert stream.sent[-1]["method"] == _RPC + ".unsubscribe"

    asyncio.run(scenario())


def test_caps_before_opening_socket(stream: Stream) -> None:
    async def scenario() -> None:
        for a, b in [(1, 1), (None, None), (True, None), (None, -1), (None, 2**63)]:
            with pytest.raises(QuoteUnavailable):
                async with Omniston().quote(output_nano=a, input_micro=b):
                    pytest.fail("invalid request")
        with pytest.raises(QuoteUnavailable):
            Omniston(slippage_pips=5001)
        with pytest.raises(QuoteUnavailable):
            Omniston(max_age_ms=5001)
        with pytest.raises(QuoteUnavailable):
            Omniston(timeout_ms=3001)
        stream.connect.assert_not_called()

    asyncio.run(scenario())


def test_protocol_fee_already_in_net_and_snapshot_not_reusable(stream: Stream) -> None:
    async def scenario() -> None:
        data = _wire()
        data["protocol_fee_units"] = "17"
        data["swap"]["routes"][0]["steps"][0]["chunks"][0]["output_units"] = str(
            _COVER[2] + 17
        )
        stream.open(data)
        async with Omniston().quote(input_micro=_COVER[1]) as live:
            q = live.current()
            assert q.protocol_fee_nano == 17
            q.require_coverage(100 * NANO, 235_000_835)
        with pytest.raises(QuoteUnavailable):
            live.check(q)

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "response",
    [
        '{"jsonrpc":"2.0","id":2,"result":47}',
        '{"jsonrpc":"2.0","id":1,"result":true}',
        '{"jsonrpc":"2.0","id":1,"error":{"message":"private"}}',
        '{"jsonrpc":"2.0","id":1,"result":47,"result":47}',
    ],
)
def test_malformed_subscription_no_retry(stream: Stream, response: str) -> None:
    async def scenario() -> None:
        stream.queue.put_nowait(response)
        with pytest.raises(QuoteUnavailable) as exc:
            async with Omniston().quote(input_micro=10_000_000):
                pytest.fail("invalid subscription")
        assert "private" not in str(exc.value) and len(stream.sent) == 1
        stream.connect.return_value.__aexit__.assert_awaited_once()

    asyncio.run(scenario())


def test_immediate_withdrawal_hides_first_offer(stream: Stream) -> None:
    async def scenario() -> None:
        stream.open(_wire())
        stream.queue.put_nowait(_event({"no_quote": {}}))
        with pytest.raises(QuoteUnavailable, match="no_quote"):
            async with Omniston().quote(input_micro=_COVER[1]):
                pytest.fail("withdrawn quote")
        assert stream.sent[-1]["method"] == _RPC + ".unsubscribe"

    asyncio.run(scenario())
