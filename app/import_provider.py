"""One initial key per service, from a private pipe into the running API container."""

import asyncio
import re
import sys
from typing import BinaryIO

from pydantic import SecretStr

from app.config import Settings
from app.providers import Providers, Service
from app.shop import ConflictError


def _read(stream: BinaryIO) -> SecretStr:
    if stream.isatty():
        raise ValueError("Pipe required")
    # Require a complete record and EOF. A truncated pipe must not install a prefix.
    record = stream.read(1026)
    if not re.fullmatch(rb"[!-~]{1,1024}\n", record):
        raise ValueError("Invalid input")
    return SecretStr(record[:-1].decode("ascii"))


async def _import(name: Service, key: SecretStr) -> None:
    settings = Settings()
    engine = settings.engine()
    try:
        shop = settings.shop(engine)
        if shop is None:
            raise PermissionError
        service = Providers(
            shop,
            settings.data_key,
            phone_ready=False,
            panel_origin=settings.panel_origin,
        )
        await service.initialize(settings.owner_id, name, key)
    finally:
        await engine.dispose()


def main(args: list[str], stream: BinaryIO) -> int:
    if args not in (["sms"], ["gateway"]):
        print("Usage: python -m app.import_provider sms|gateway", file=sys.stderr)
        return 2
    try:
        key = _read(stream)
        asyncio.run(_import("sms" if args[0] == "sms" else "gateway", key))
    except ConflictError:
        print("Existing service configuration preserved.", file=sys.stderr)
        return 3
    except Exception:  # noqa: BLE001 - confidential CLI boundary
        # Validation and driver exceptions can carry confidential values.
        print(
            "Import not confirmed. Check the service in the owner panel.",
            file=sys.stderr,
        )
        return 1
    print("Initial key stored. Service disabled.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:], sys.stdin.buffer))
