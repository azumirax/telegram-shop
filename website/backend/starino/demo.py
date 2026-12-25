"""اجرای یک نمونهٔ شخصی موقت، فقط روی آدرس محلی."""

import argparse
import secrets
from pathlib import Path
from tempfile import TemporaryDirectory

import uvicorn

from . import orders, pricing
from .api import create_app, seconds
from .storage import transaction


def serve(root: Path, port: int) -> None:
    html = Path(__file__).resolve().parents[2] / "frontend/dist/index.html"
    if not html.is_file():
        raise SystemExit("ابتدا فرانت‌اند را بسازید.")
    path = root / "demo.sqlite"
    credentials = {}
    for role in ("owner", "reviewer"):
        credentials[role] = secrets.token_urlsafe(32)
        with (root / role).open("x") as stream:
            stream.write(credentials[role])
    app = create_app(
        path, secrets.token_bytes(32), port=port, credentials=credentials, html=html
    )
    with transaction(path) as db:
        # Explicit test fixture. Never seed a rate in the application or migration.
        pricing.set_manual_rate(db, "200000", "local-fixture", seconds())
        orders.purge_expired(db, seconds())
    print("پوشهٔ موقت مدیریت خصوصی", root, flush=True)
    uvicorn.run(
        app,
        host="127.0.0.1",
        port=port,
        access_log=False,
        proxy_headers=False,
        limit_concurrency=20,
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", default=4190, type=int)
    args = parser.parse_args()
    with TemporaryDirectory(prefix="starino-demo-") as directory:
        serve(Path(directory), args.port)
