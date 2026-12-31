"""دو منبع عمومی ساختگی، همان قرارداد نرخ مرجع کارگزار مشتری."""

import asyncio
import time
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from test_omniston import _SAMPLE, _TIME, Stream, _event, _wire

from app import swapwallet
from app.swapwallet import Observation, SwapObserver
from deploy.fragment_live import rates


@pytest.mark.parametrize("event", ["update", "withdraw", "foreign"])
def test_latest_quote_at_sampling_boundary(
    monkeypatch: pytest.MonkeyPatch, event: str
) -> None:
    stream = Stream(monkeypatch)
    source = rates.Rates(MagicMock(production_allowed=False))
    source.cash = SwapObserver(clock=lambda: stream.now)
    fetch = AsyncMock(return_value=Observation(Decimal(110000), stream.now, _TIME))
    monkeypatch.setattr(swapwallet, "fetch_usdt_toman", fetch)
    clock = SimpleNamespace(
        time=lambda: stream.now.timestamp(), monotonic=time.monotonic
    )
    monkeypatch.setattr(rates, "time", clock)

    async def scenario() -> None:
        stream.open()
        stream.queue.put_nowait(_event({"keep_alive": {}}))
        stream.queue.put_nowait(_event({"quote_updated": _wire(_SAMPLE[0])}))
        next_quote = _wire((1, 740000, 1000000775, 995000772, 0))
        next_quote["quote_id"] = "quote-2"
        stream.queue.put_nowait(
            _event(
                {"no_quote": {}}
                if event == "withdraw"
                else {"quote_updated": next_quote},
                48 if event == "foreign" else 47,
            )
        )

        async def recv() -> str:
            # The update arrives after the subscription yields, before sampling.
            if stream.queue.qsize() == 1:
                await asyncio.sleep(0)
            return await stream.recv()

        stream.ws.recv.side_effect = recv
        if event == "update":
            rate = await source.get(5, inspect=True)
            assert Decimal(rate.rate_toman) == Decimal(81400)
            assert rate.input_micro == 740000
            assert rate.valid_until == int(stream.now.timestamp()) + 300
        else:
            with pytest.raises(ValueError, match="Market unavailable"):
                await source.get(5, inspect=True)
            assert source.issue == "omniston"
            with pytest.raises(ValueError, match="Market unavailable"):
                await source.get(5, inspect=True)
            assert source.issue == "retry"
        assert len(stream.sent) == 2 and stream.sent[1]["method"].endswith(
            ".unsubscribe"
        )
        fetch.assert_awaited_once()

    asyncio.run(scenario())
