"""قیمت نمایشی همان گزینه فروش. اصل فاکتور فقط از پاسخ ایجاد می‌آید."""

from html.parser import HTMLParser

from app.fragment_source.client import _principal
from app.fragment_source.connection import Unavailable


class _Prices(HTMLParser):
    def __init__(self, field: str, amount: int) -> None:
        super().__init__()
        self.field = field
        self.amount = str(amount)
        self.inside = False
        self.selected = False
        self.options = 0
        self.values: list[str] = []
        self.reading = False
        self.current = ""
        self.tag = ""
        self.nested = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        values = dict(attrs)
        classes = (values.get("class") or "").split()
        if tag == "label" and "tm-form-radio-item" in classes:
            if self.inside:
                raise Unavailable("response")
            self.inside = True
        elif self.inside and tag == "input" and values.get("type") == "radio":
            if self.selected:
                raise Unavailable("response")
            if values.get("name") == self.field and values.get("value") == self.amount:
                if "disabled" in values:
                    raise Unavailable("changed")
                self.options += 1
                self.selected = True
        elif self.reading:
            if tag != "span" or classes != ["mini-frac"] or self.nested:
                raise Unavailable("response")
            self.nested = True
        elif self.selected and tag in {"div", "span"} and "icon-ton" in classes:
            self.tag = tag
            self.reading = True
            self.current = ""

    def handle_data(self, data: str) -> None:
        if self.reading:
            self.current += data

    def handle_endtag(self, tag: str) -> None:
        if self.reading and self.nested:
            if tag != "span":
                raise Unavailable("response")
            self.nested = False
            return
        if tag == self.tag and self.reading:
            self.reading = False
            self.values.append(self.current.strip())
        if tag == "label":
            if self.reading:
                raise Unavailable("response")
            self.inside = self.selected = False


def display_price(html: bytes, kind: str, amount: int) -> int:
    if (kind, amount) not in {
        ("stars", 50),
        ("premium", 3),
        ("premium", 6),
        ("premium", 12),
    }:
        raise Unavailable("changed")
    prices = _Prices("stars" if kind == "stars" else "months", amount)
    prices.feed(html.decode("utf-8"))
    prices.close()
    if prices.inside or prices.options != 1 or len(prices.values) != 1:
        raise Unavailable("response")
    return _principal(prices.values[0])


def quantity_price(response: dict[str, object], quantity: int) -> int:
    html = response.get("cur_price")
    echoed = response.get("quantity", quantity)
    if type(echoed) is not int or echoed != quantity or not isinstance(html, str):
        raise Unavailable("response")
    prices = _Prices("stars", quantity)
    prices.selected = True
    prices.feed(html)
    prices.close()
    if prices.reading or len(prices.values) != 1:
        raise Unavailable("response")
    return _principal(prices.values[0])
