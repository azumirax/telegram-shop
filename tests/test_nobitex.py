import json
from decimal import Decimal

import pytest

from app.nobitex import parse

TS = 1798312212657
DATA = {
    "lastUpdate": TS,
    "status": "ok",
    "asks": [["2907890", "471.03"], ["2907900", "1000.00"]],
    "bids": [["2905550", "900.0"]],
}


def test_gross_cost_and_age() -> None:
    book = parse(json.dumps(DATA).encode(), TS + 1200)
    assert book.cost(Decimal("74.64")) == Decimal("21704490.96")
    assert book.cost(Decimal("1000")) == Decimal("290789528.97")
    book.check(TS + 4999)
    with pytest.raises(ValueError):
        book.check(TS + 5000)
    with pytest.raises(ValueError):
        book.cost(Decimal("1471.04"))
    for last in [(TS + 1, 290789), (TS, 290790), (TS - 1, 250000)]:
        with pytest.raises(ValueError):
            book.check(TS + 1200, previous=last)


@pytest.mark.parametrize(
    "change",
    [
        {"status": "failed"},
        {"lastUpdate": None},
        {"lastUpdate": TS + 1},
        {"lastUpdate": True},
        {"asks": []},
        {"asks": [["2907891", "100"]]},
        {"bids": [["2907890", "1"]]},
        {"bids": [["2000000", "1"]]},
        {"asks": [["2907890", "NaN"]]},
        {"asks": [["2907890", True]]},
        {"asks": [["2907900", "1"], ["2907890", "1"]]},
    ],
)
def test_rejects_unusable_snapshots(change: dict[str, object]) -> None:
    with pytest.raises(ValueError):
        parse(json.dumps({**DATA, **change}).encode(), TS).check(TS)


def test_reject_duplicate_status() -> None:
    with pytest.raises(ValueError):
        parse(b'{"status":"bad",' + json.dumps(DATA).encode()[1:], TS)
