"""دو شنوندهٔ محلی برای تست خروجی عمومی و کنسول با پایگاه دورریختنی."""

import json
import secrets
import shutil
import socket
import sys
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory

import uvicorn
from fastapi import FastAPI

from starino import live, pricing
from starino.storage import initialize, transaction

WEBSITE = Path(__file__).resolve().parents[2]


def origin(listener: socket.socket) -> str:
    return f"http://127.0.0.1:{listener.getsockname()[1]}"


@contextmanager
def serving(app: FastAPI, listener: socket.socket) -> Iterator[None]:
    config = uvicorn.Config(
        app, access_log=False, proxy_headers=False, log_level="error"
    )
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, kwargs={"sockets": [listener]})
    thread.start()
    deadline = time.monotonic() + 20
    try:
        while not server.started:
            if not thread.is_alive() or time.monotonic() >= deadline:
                raise RuntimeError("سرویس محلی در دسترس نیست.")
            time.sleep(0.025)
        yield
    finally:
        server.should_exit = True
        thread.join()


def run(root: Path) -> None:
    dist = WEBSITE / "frontend/dist-live"
    font = "node_modules/@fontsource-variable/vazirmatn/files/vazirmatn-arabic-wght-normal.woff2"
    shutil.copyfile(WEBSITE / "console/index.html", root / "console.html")
    shutil.copyfile(WEBSITE / "frontend" / font, root / "font.woff2")
    shutil.copyfile(dist / "pages.json", root / "pages.json")
    path = root / "test.sqlite"
    contact = root / "contact"
    contact.write_text("09" + "0" * 9)
    initialize(path, secrets.token_bytes(32), live.now())
    with transaction(path) as db:
        pricing.set_manual_rate(db, "200000", "fixture", live.now())
    token = sys.stdin.readline().strip()
    with (
        socket.create_server(("127.0.0.1", 0)) as shop,
        socket.create_server(("127.0.0.1", 0)) as admin,
    ):
        site = live.storefront(
            path, dist, origin=origin(shop), refresh=False, contact=contact
        )
        panel = live.console(path, root, {"owner": token}, origin=origin(admin))
        with serving(site, shop), serving(panel, admin):
            print(json.dumps([origin(shop), origin(admin)]), flush=True)
            sys.stdin.read()
    with transaction(path, write=False) as db:
        for table in (
            "auth_customers",
            "auth_challenges",
            "auth_sessions",
            "quotes",
            "shop_orders",
            "shop_images",
        ):
            assert not db.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone(), table


if __name__ == "__main__":
    with TemporaryDirectory(prefix="starino-live-test-") as temp:
        run(Path(temp))
