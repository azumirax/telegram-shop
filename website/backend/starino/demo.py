"""اجرای یک نمونهٔ شخصی موقت، فقط روی آدرس محلی."""

import argparse
import secrets
import signal
from pathlib import Path
from tempfile import TemporaryDirectory

import uvicorn

from . import archive, pricing
from .api import create_app, seconds
from .storage import transaction


def serve(root: Path, port: int, recovery: list[Path] | None = None) -> None:
    html = Path(__file__).resolve().parents[2] / "frontend/dist/index.html"
    if not html.is_file():
        raise SystemExit("ابتدا فرانت‌اند را بسازید.")
    path = root / "demo.sqlite"
    key = (
        secrets.token_bytes(32)
        if not recovery
        else archive.restore(recovery[0], recovery[1], root, seconds())
    )
    archive.write_once(root / "identity", key)
    credentials = {}
    for role in ("owner", "reviewer"):
        credentials[role] = secrets.token_urlsafe(32)
        archive.write_once(root / role, credentials[role].encode())
    app = create_app(
        path, key, port=port, credentials=credentials, html=html, sample_only=True
    )
    if not recovery:
        with transaction(path) as db:
            # Explicit test fixture. Never seed a rate in the application or migration.
            pricing.set_manual_rate(db, "200000", "local-fixture", seconds())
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
    parser.add_argument("--restore", nargs=2, type=Path)
    args = parser.parse_args()
    # Uvicorn replays SIGTERM after shutdown. Unwind the temporary directory first.
    signal.signal(signal.SIGTERM, signal.default_int_handler)
    with TemporaryDirectory(prefix="starino-demo-") as directory:
        serve(Path(directory), args.port, args.restore)
