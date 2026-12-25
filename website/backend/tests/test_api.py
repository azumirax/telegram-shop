import io
import json
import secrets
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from starino import pricing
from starino.api import create_app
from starino.storage import initialize, transaction

URL = "http://127.0.0.1:4190"
HEADERS = {"origin": URL, "x-starino": "1"}
SELECTION = {
    "product": "stars",
    "amount": "۱٠۰",
    "recipient": "@sample_user",
    "gift": True,
}


class Shop:
    def __init__(self, tmp_path: Path) -> None:
        self.db = tmp_path / "shop.sqlite"
        self.key = secrets.token_bytes(32)
        self.roles = {k: secrets.token_urlsafe(32) for k in ("owner", "reviewer")}
        self.now = 200000
        self.sms: dict[str, str] = {}
        self.app = create_app(
            self.db,
            self.key,
            port=4190,
            credentials=self.roles,
            clock=lambda: self.now,
            outbox=self.sms,
        )
        with transaction(self.db) as db:
            pricing.set_manual_rate(db, "200000", "test", self.now)

    def client(self, role: str = "") -> TestClient:
        headers = HEADERS.copy()
        if role:
            headers["authorization"] = "Bearer " + self.roles[role]
        client = TestClient(self.app, base_url=URL, headers=headers)
        response = client.get("/api/session")
        assert response.status_code == 200
        assert "HttpOnly" in response.headers["set-cookie"]
        return client

    def sign_in(
        self, client: TestClient, n: int = 1, *, profile: bool = True
    ) -> dict[str, Any]:
        before = client.cookies["starino_browser"]
        res = client.post("/api/start", json={"mobile": "09" + str(n).zfill(9)})
        assert res.status_code == 200 and set(res.json()) == {"challenge"}
        ch = res.json()["challenge"]
        data = {"challenge": ch, "code": self.sms[ch]}
        resp = client.post("/api/verify", json=data)
        assert resp.status_code == 200 and before != client.cookies["starino_browser"]
        assert client.post("/api/verify", json=data).status_code == 400
        if profile and not resp.json()["customer"]["first"]:
            assert (
                client.post(
                    "/api/profile", json={"first": "آوا", "last": "نمونه"}
                ).status_code
                == 200
            )
        result: dict[str, Any] = resp.json()
        return result

    def order(self, client: TestClient) -> dict[str, Any]:
        quote = client.post("/api/quotes", json=SELECTION).json()
        result: dict[str, Any] = client.post(
            "/api/confirm", json={"id": quote["id"]}
        ).json()["order"]
        return result


@pytest.fixture
def shop(tmp_path: Path) -> Shop:
    return Shop(tmp_path)


def test_boundaries(shop: Shop) -> None:
    c = shop.client()
    catalog = c.get("/api/catalog")
    assert len(catalog.json()["stars"]) == 22 and len(catalog.json()["premium"]) == 3
    assert not any(
        word in catalog.text
        for word in ("rate", "USDT", "profit", "swapwallet", "fragment", "base", "fee")
    )
    for name in ("gift", "reaction", "boost", "wallet", "other"):
        assert (
            c.post("/api/quotes", json=SELECTION | {"product": name}).status_code == 422
        )
    patch: dict[str, Any]
    for patch in (
        {"price": 1},
        {"recipient": "@@invalid"},
        {"gift": 1},
        {"amount": True},
        {"amount": 50.1},
        {"snapshot": {}},
    ):
        assert c.post("/api/quotes", json=SELECTION | patch).status_code == 422
    assert (
        c.post(
            "/api/quotes", json=SELECTION, headers={"origin": "https://other.invalid"}
        ).status_code
        == 403
    )
    assert (
        c.post("/api/quotes", json=SELECTION, headers={"x-starino": ""}).status_code
        == 403
    )
    assert (
        c.get("/api/session", headers={"host": "untrusted.invalid"}).status_code == 403
    )
    assert c.post("/api/start", content=b"x" * 32769).status_code == 413
    assert c.post("/api/start", json={"extra": "private"}).text.find("private") == -1
    assert c.get("/api/manage/pricing").status_code == 403
    assert c.get("/api/manage/orders").status_code == 403
    assert c.post("/api/confirm", json={"id": "unknown"}).status_code == 401
    with pytest.raises(RuntimeError):
        initialize(shop.db, secrets.token_bytes(32), shop.now)


def test_price_consent_timeout_and_recovery(shop: Shop) -> None:
    c = shop.client()
    quote = c.post("/api/quotes", json=SELECTION).json()
    assert quote["price"] == 309000 and "snapshot" not in quote
    assert shop.sign_in(c, profile=False)["draft"] == quote
    assert c.post("/api/confirm", json={"id": quote["id"]}).status_code == 403
    c.post("/api/profile", json={"first": "آوا", "last": "نمونه"})
    admin = shop.client("owner")
    before = admin.get("/api/manage/pricing").json()["settings"]["version"]
    change = {"version": before, "changes": {"profit": "0"}, "product": "stars"}
    assert admin.put("/api/manage/pricing", json=change).status_code == 200
    assert admin.put("/api/manage/pricing", json=change).status_code == 409
    assert (
        c.post("/api/confirm", json={"id": quote["id"], "price": 1}).status_code == 422
    )
    old = {"id": quote["id"]}
    fresh = c.post("/api/confirm", json=old).json()["needs_confirmation"]
    assert fresh["price"] == 300000 and fresh["id"] != old["id"]
    assert c.post("/api/confirm", json=old).json()["needs_confirmation"] == fresh
    assert c.get("/api/session").json()["orders"] == []
    shop.now += 600
    again = c.post("/api/confirm", json={"id": fresh["id"]}).json()[
        "needs_confirmation"
    ]
    assert again["price"] == fresh["price"] and again["id"] != fresh["id"]
    data = {"id": again["id"]}

    def submit(_: int) -> str:
        result = c.post("/api/confirm", json=data).json()
        return str(result["order"]["id"])

    with ThreadPoolExecutor(2) as pool:
        ids = list(pool.map(submit, range(2)))
    assert ids[0] == ids[1] and len(c.get("/api/session").json()["orders"]) == 1
    shop.now += 3600
    assert submit(0) == ids[0]
    assert c.post("/api/quotes", json=SELECTION).status_code == 503
    with transaction(shop.db) as db:
        row = db.execute("SELECT * FROM shop_orders").fetchone()
        snap = json.loads(row["snapshot"])
        assert (
            snap["confirmed_at"] == row["created"]
            and snap["rate"] == "200000"
            and snap["profit"] == "0"
        )
        assert row["destination_version"] == "demo-masked-v1"


def test_access_and_review(shop: Shop) -> None:
    c, other, owner, reviewer = [shop.client(r) for r in ("", "", "owner", "reviewer")]
    shop.sign_in(c)
    assert other.post("/api/start", json={}).status_code == 429
    shop.now += 61
    shop.sign_in(other, 2)
    quote = c.post("/api/quotes", json=SELECTION).json()
    assert other.post("/api/confirm", json={"id": quote["id"]}).status_code == 404
    order = shop.order(c)
    path = "/api/orders/" + order["id"]
    manage = path.replace("/api/", "/api/manage/")
    assert c.post(path + "/upload").json()["stage"] == "upload"
    assert (
        c.post(
            path + "/receipt", content=b"<svg/>", headers={"content-type": "image/png"}
        ).status_code
        == 422
    )
    out = io.BytesIO()
    Image.new("RGB", (280, 320), "green").save(out, format="PNG")
    image = out.getvalue()
    for _ in range(2):
        assert (
            c.post(
                path + "/receipt", content=image, headers={"content-type": "image/png"}
            ).json()["receipts"]
            == 1
        )
    for method, suffix in (("GET", ""), ("GET", "/receipt"), ("POST", "/cancel")):
        assert other.request(method, path + suffix).status_code == 404
    assert (
        other.post(
            path + "/receipt", content=image, headers={"content-type": "image/png"}
        ).status_code
        == 404
    )
    assert reviewer.get("/api/manage/pricing").status_code == 403
    assert c.get(manage + "/receipt").status_code == 403
    receipt = reviewer.get(manage + "/receipt")
    assert (
        receipt.content.startswith(b"\xff\xd8")
        and receipt.headers["cache-control"] == "no-store"
    )
    decide = {
        "stage": "paid",
        "amount": order["price"],
        "reference": "sample-ref",
        "revision": 1,
        "expected_stage": "review",
    }
    assert reviewer.post(manage, json=decide).status_code == 403
    assert owner.post(manage, json=decide).json()["stage"] == "paid"
    assert owner.post(manage, json=decide).status_code == 409
    assert c.get(path).json()["stage"] == "paid"
    assert "sample-ref" not in c.get(path).text
    assert c.post("/api/logout").status_code == 200
    assert c.get(path).status_code == 401
    shop.now += 61
    assert shop.sign_in(c)["orders"][0]["id"] == order["id"]


def test_attempts_and_content(shop: Shop) -> None:
    c = shop.client()
    ch = c.post("/api/start", json={}).json()["challenge"]
    for i in range(5):
        result = c.post("/api/verify", json={"challenge": ch, "code": "bad"})
        assert result.status_code == (429 if i == 4 else 400)
    assert (
        c.post("/api/verify", json={"challenge": ch, "code": shop.sms[ch]}).status_code
        == 400
    )
    article = {
        "version": 0,
        "article": {
            "title": "آزمایش",
            "intro": "سفارش نمونه",
            "sections": [["الف", "ب"]],
        },
    }
    path = "/api/manage/content/about"
    assert shop.client("reviewer").put(path, json=article).status_code == 403
    owner = shop.client("owner")
    assert owner.put(path, json=article).status_code == 200
    assert owner.put(path, json=article).status_code == 409
    assert (
        c.get("/api/catalog").json()["pages"]["about"]["article"] == article["article"]
    )
    assert owner.get("/api/manage/content").json()["history"][0]["actor"] == "owner"


def test_control_toggles_and_audit(shop: Shop) -> None:
    c, owner, staff = shop.client(), shop.client("owner"), shop.client("reviewer")
    who = shop.sign_in(c)["customer"]["id"]
    order = shop.order(c)
    path = "/api/manage/orders/" + order["id"]
    assert staff.post(path + "/notes", json={"text": "داخلی"}).status_code == 200
    assert "داخلی" in owner.get(path).text
    assert "داخلی" not in c.get("/api/session").text
    route = "/api/manage/controls/"
    change = {"version": 0, "enabled": False, "reason": "توقف آزمایشی"}
    assert staff.put(route + "ordering", json=change).status_code == 403
    assert owner.put(route + "ordering", json=change).status_code == 200
    assert c.post("/api/quotes", json=SELECTION).status_code == 403
    assert owner.put(route + "reviewer", json=change).status_code == 200
    assert staff.get(path).status_code == 403
    assert owner.put(route + "reviewer", json=change).status_code == 409
    people = "/api/manage/customers"
    assert owner.get(people).json()[0]["orders"] == 1
    assert owner.put(people + "/" + who, json=change).status_code == 200
    assert c.get("/api/orders/" + order["id"]).status_code == 401
    shop.now += 61
    ch = c.post("/api/start", json={"mobile": "09" + str(1).zfill(9)}).json()[
        "challenge"
    ]
    assert (
        c.post("/api/verify", json={"challenge": ch, "code": shop.sms[ch]}).status_code
        == 403
    )
    assert owner.put(route + "login", json=change).status_code == 200
    assert c.post("/api/start", json={}).status_code == 403
    assert owner.put(route + "real", json=change).status_code == 404
    assert len(owner.get(route.rstrip("/")).json()["history"]) == 4


def test_public_routes_treat_copy_as_text(tmp_path: Path) -> None:
    from starino.public import ROUTES

    index = tmp_path / "index.html"
    index.write_text(
        '<html><head><meta charset="UTF-8"><title>old</title><meta name="description" content="old"></head><body><noscript>old</noscript></body></html>'
    )
    index.with_name("pages.json").write_text(
        json.dumps({slug: {"title": slug, "intro": "متن"} for slug in ROUTES})
    )
    secret = secrets.token_urlsafe(32)
    app = create_app(
        tmp_path / "web.sqlite",
        secrets.token_bytes(32),
        port=4190,
        credentials={"owner": secret},
        html=index,
    )
    c = TestClient(
        app, base_url=URL, headers=HEADERS | {"authorization": "Bearer " + secret}
    )
    article = {
        "title": "نمونه",
        "intro": "</script><img src=x>",
        "sections": [["الف", "<script>alert(1)</script>"]],
    }
    assert (
        c.put(
            "/api/manage/content/contact", json={"version": 0, "article": article}
        ).status_code
        == 200
    )
    text = c.get("/contact").text
    assert "<img src=x>" not in text and "<script>alert(1)" not in text
    assert "old" not in text and "&lt;img" in text
    assert "Disallow: /" in c.get("/robots.txt").text
    xml = c.get("/sitemap.xml").text
    assert xml.count("<url>") == len(ROUTES)
    for slug in ("login", "orders", "payment", "gift", "reaction", "boost", "admin"):
        assert c.get("/" + slug).status_code == 404 and "/" + slug + "<" not in xml
    for slug in ROUTES:
        result = c.get("/" + slug)
        assert result.status_code == 200 and "noindex" in result.headers["x-robots-tag"]
        assert result.text.count("<title>") == 1 and 'rel="canonical"' in result.text


def test_login_is_closed_by_default(tmp_path: Path) -> None:
    app = create_app(
        tmp_path / "closed.sqlite", secrets.token_bytes(32), port=4190, credentials={}
    )
    c = TestClient(app, base_url=URL, headers=HEADERS)
    c.get("/api/session")
    assert c.post("/api/start", json={}).status_code == 403
    assert (
        c.post("/api/verify", json={"challenge": "x", "code": "x"}).status_code == 403
    )


@pytest.mark.parametrize("timeout", [True, False])
def test_unknown_otp_delivery_no_automatic_retry(tmp_path: Path, timeout: bool) -> None:
    class Incomplete(dict[str, str]):
        attempts = 0

        def __setitem__(self, k: str, v: str) -> None:
            self.attempts += 1
            if timeout:
                raise TimeoutError

    sink = Incomplete()
    path = tmp_path / "unknown.sqlite"
    app = create_app(
        path, secrets.token_bytes(32), port=4190, credentials={}, outbox=sink
    )
    c = TestClient(app, base_url=URL, headers=HEADERS)
    c.get("/api/session")
    assert c.post("/api/start", json={}).status_code == 503
    assert c.post("/api/start", json={}).status_code == 429
    assert sink.attempts == 1
    with transaction(path) as db:
        assert (
            db.execute(
                "SELECT COUNT(*) FROM auth_challenges WHERE code_tag IS NULL AND mobile IS NULL"
            ).fetchone()[0]
            == 1
        )


def test_private_simulator_accepts_only_dummy(shop: Shop, tmp_path: Path) -> None:
    app = create_app(
        tmp_path / "dummy.sqlite", shop.key, port=4190, credentials={}, sample_only=True
    )
    c = TestClient(app, base_url=URL, headers=HEADERS)
    c.get("/api/session")
    assert c.post("/api/start", json={"mobile": "09" + "0" * 9}).status_code == 422
    assert set(c.post("/api/start", json={}).json()) == {"sample", "challenge"}
