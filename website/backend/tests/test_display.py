import json
import secrets
from pathlib import Path

from fastapi.testclient import TestClient

from starino import live, public
from starino.storage import initialize, transaction


def test_additive_schema_and_public_controls(tmp_path: Path) -> None:
    db = tmp_path / "test.sqlite"
    key = secrets.token_bytes(32)
    initialize(db, key, live.now())
    with transaction(db) as conn:
        conn.execute("DROP TABLE site_display")
        conn.execute(
            "INSERT INTO control_history(target,version,enabled,reason,actor,changed) VALUES ('login',1,0,'locked','owner',1)"
        )
    initialize(db, key, live.now())
    (tmp_path / "index.html").write_text(
        '<html><head><meta charset="UTF-8"></head><body><noscript></noscript>'
        + live.CLOSED
        + "</body></html>"
    )
    (tmp_path / "pages.json").write_text(
        json.dumps(
            {
                k: {"title": k or "home", "intro": "intro"}
                for k in public.ROUTES | {"login"}
            }
        )
    )
    credentials = {r: secrets.token_urlsafe(40) for r in ("owner", "reviewer")}
    headers = {"Origin": live.ADMIN_ORIGIN, "X-Starino": "1"}
    url = "/api/manage/display"
    admin = TestClient(
        live.console(db, tmp_path, credentials),
        base_url=live.ADMIN_ORIGIN,
        headers=headers,
    )
    site = TestClient(
        live.storefront(db, tmp_path, refresh=False), base_url="https://starino.top"
    )
    check_homepage_verification(site)
    check_verification_file(site, tmp_path)
    assert admin.get(url).status_code == 403
    admin.headers["Authorization"] = "Bearer " + credentials["reviewer"]
    assert admin.get(url).status_code == 403
    admin.headers["Authorization"] = "Bearer " + credentials["owner"]
    assert admin.get("/api/manage/controls").json()["services"]["login"]["version"] == 1
    old = admin.get(url).json()
    assert old["version"] == 0 and old["settings"]["maintenance"] is False
    assert old["settings"]["first"] == "stars"
    change = {"version": 0, "settings": old["settings"], "reason": "private-reason"}
    for field, v in [
        ("support", "https://invalid.test"),
        ("channel", "a/../b"),
        ("brand", "   "),
        ("maintenance", "true"),
        ("first", "gift"),
    ]:
        assert (
            admin.put(
                url, json={**change, "settings": {**change["settings"], field: v}}
            ).status_code
            == 422
        )
    change["settings"].update(
        brand="</title><b>", hero="</script><em>", first="premium"
    )
    assert admin.put(url, json=change).status_code == 200
    assert admin.put(url, json=change).status_code == 409
    assert admin.get(url).json()["history"][0]["reason"] == "private-reason"
    assert site.get(url).status_code == 403
    res = site.get("/api/catalog")
    assert "private-reason" not in res.text
    assert res.json()["display"]["first"] == "premium"
    html = site.get("/").text
    assert "</title><b>" not in html and "</script><em>" not in html
    assert "&lt;/script&gt;&lt;em&gt;" in html
    change["settings"]["maintenance"] = True
    assert admin.put(url, json={**change, "version": 1}).status_code == 200
    for route in ["/", "/contact", "/login", "/api/catalog"]:
        assert site.get(route).status_code == 503
    assert site.get("/health").status_code == 200
    assert site.post("/api/start").status_code == 403
    assert (
        site.post(
            "/api/prices",
            json={"product": "stars", "amount": 100},
            headers={"origin": "https://starino.top", "x-starino": "1"},
        ).status_code
        == 503
    )
    change["settings"]["maintenance"] = False
    assert admin.put(url, json={**change, "version": 2}).status_code == 200
    initialize(db, key, live.now())
    assert site.get("/").status_code == 200
    assert admin.get(url).json()["version"] == 3
    assert not site.get("/api/catalog").json()["login_enabled"]


def check_homepage_verification(site: TestClient) -> None:
    tag = '<meta name="enamad" content="56689577" />'
    assert tag in (Path(__file__).parents[2] / "deploy/redirect.caddy").read_text()
    home = site.get("/")
    assert home.status_code == 200 and home.text.count('name="enamad"') == 1
    assert "<head>\n" + tag + "\n" in home.text[:128]
    for host in ("starino.top", "STARINO.TOP", "starino.top:443"):
        headers = {"Host": host}
        assert site.get("/", headers=headers).content == home.content
        head = site.head("/", headers=headers)
        assert head.status_code == 200 and not head.content
        assert head.headers["content-length"] == str(len(home.content))
    for host in ("starino.top:80", "starino.top.example", "www.starino.top"):
        assert site.get("/", headers={"Host": host}).status_code == 400
    for path in ("/contact", "/login", "/api/catalog"):
        assert tag not in site.get(path).text
        assert site.get(path, headers={"Host": "starino.top:443"}).status_code == 400


def check_verification_file(site: TestClient, dist: Path) -> None:
    filename = "56689577.txt"
    source = Path(__file__).parents[2] / "deploy" / filename
    assert (dist / filename).write_bytes(source.read_bytes()) == 0
    for host in ("starino.top", "starino.top:443"):
        for method in ("GET", "HEAD"):
            result = site.request(method, "/" + filename, headers={"Host": host})
            assert result.status_code == 200 and not result.history
            assert result.content == b"" and result.headers["content-length"] == "0"
            assert result.headers["content-type"].startswith("text/plain")
            assert result.headers["x-robots-tag"] == "noindex"
            for value in ("bytes=0-", "bytes=0-1023", "bytes=0-0"):
                partial = site.request(
                    method, "/" + filename, headers={"Host": host, "Range": value}
                )
                assert partial.status_code == 200 and not partial.history
                assert partial.headers["accept-ranges"] == "none"
                assert partial.headers["content-length"] == "0" and not partial.content
    assert site.get("/56689578.txt").status_code == 404
    assert site.get("/" + filename, headers={"Host": "example.org"}).status_code == 400
