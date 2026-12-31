"""بررسی فقط خواندنی پنل و چرخهٔ نشست. هیچ بدنه یا هدر دریافتی چاپ نمی‌شود."""

import json
import re
import socket
import ssl
import sys
from http.client import HTTPSConnection
from http.cookies import SimpleCookie
from pathlib import Path
from urllib.parse import urlsplit


def check_panel(
    origin: str,
    accounts: dict[str, tuple[str, str]],
    test_ca: Path | None = None,
) -> None:
    host = urlsplit(origin).hostname
    if (
        not host
        or origin != f"https://{host}"
        or not re.fullmatch(r"[a-z0-9.-]+", host)
    ):
        raise ValueError("invalid origin")
    context = ssl.create_default_context(cafile=test_ca)
    if test_ca and host != "panel.example.test":
        raise ValueError("test CA restricted to fixture")

    def request(
        path: str,
        expected: int,
        body: dict[str, str] | None = None,
        **extra: str,
    ) -> tuple[bytes, str]:
        client = HTTPSConnection(host, timeout=8, context=context)
        headers = {"Origin": origin, "Content-Type": "application/json", **extra}
        try:
            if test_ca:
                client.sock = context.wrap_socket(
                    socket.create_connection(("127.0.0.1", 16443), timeout=8),
                    server_hostname=host,
                )
                headers["Host"] = host
            client.request(
                "GET" if body is None else "POST",
                path,
                json.dumps(body) if body is not None else None,
                headers,
            )
            result = client.getresponse()
            if result.status != expected or not result.getheader(
                "Strict-Transport-Security"
            ):
                raise RuntimeError(f"unexpected status or HSTS for {path}")
            return result.read(), result.getheader("Set-Cookie") or ""
        finally:
            client.close()

    html, _ = request("/admin/", 200)
    if b'dir="rtl"' not in html:
        raise RuntimeError("missing panel")
    assets = re.findall(rb'(?:href|src)="(/admin/assets/[^"]+)"', html)
    if not assets:
        raise RuntimeError("missing assets")
    for asset in assets:
        request(asset.decode("ascii"), 200)
    for path in ("/", "/live", "/ready", "/docs", "/openapi.json", "/api/unknown"):
        request(path, 404)
    request("/api/session", 401)
    if test_ca:
        request("/api/sales", 401)
        for path in ("challenge", "change", "stop", "status"):
            request("/api/sales/" + path, 401, {})
        for path in ("settings", "supply", "risk", "wallets/confirm"):
            request("/api/ton/" + path + "/challenge", 401, {})
        services = "/api/services/stars/"
        for endpoint in ("settings", "history", "status", "orders"):
            request(services + endpoint, 401)
        request(services + "settings", 401, {})
        request(services + "settings/challenge", 401, {})
        request("/api/owner/device", 401, {"action": "status"})
        request("/api/owner/device", 404)
        request(services + "orders", 404, {})
        request(services + "unknown", 404)
        wallets = "/api/ton/wallets"
        uid = "00000000-0000-0000-0000-000000000001"
        for suffix in ("", "/proposal/" + uid, "/" + uid + "/invoices?page=1"):
            request(wallets + suffix, 401)
        for suffix in ("/prepare", "/confirm"):
            request(wallets + suffix, 404)
            request(wallets + suffix, 401, {})
        request(wallets + "/unknown", 404)
        request(wallets, 404, {})
    request("/api/login", 404)
    request("/api/session", 403, Origin="https://wrong.example.test")
    for role in ("owner", "manager"):
        username, password = accounts[role]
        login, raw = request(
            "/api/login", 200, {"username": username, "password": password}
        )
        cookie = SimpleCookie(raw)
        token = cookie["__Host-shop"]
        if not (
            token["secure"]
            and token["httponly"]
            and not token["domain"]
            and token["path"] == "/"
            and token["samesite"].lower() == "strict"
        ):
            raise RuntimeError("insecure cookie")
        auth = {"Cookie": f"{token.key}={token.value}"}
        state = json.loads(login)
        session = json.loads(request("/api/session", 200, None, **auth)[0])
        if (
            state["role"] != role
            or session["role"] != role
            or (("access.manage" in session["permissions"]) != (role == "owner"))
        ):
            raise RuntimeError("unexpected access")
        request("/api/logout", 403, {}, **auth)
        auth["X-CSRF-Token"] = state["csrf"]
        request("/api/logout", 403, {}, **auth, Origin="https://wrong.example.test")
        _, expired = request("/api/logout", 204, {}, **auth)
        if "Max-Age=0" not in expired:
            raise RuntimeError("cookie not cleared")
        request("/api/session", 401, None, **auth)
    print("https_session_checks_passed")


if __name__ == "__main__":
    try:
        check_panel(
            "https://panel.example.test",
            {
                role: (role, f"synthetic{role.title()}Test")
                for role in ("owner", "manager")
            },
            Path(sys.argv[1]),
        )
    except Exception as error:  # noqa: BLE001 - جلوگیری از چاپ داده‌های نشست
        sys.exit(f"HTTPS check failed ({type(error).__name__})")
