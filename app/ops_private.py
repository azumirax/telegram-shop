"""Private, bounded stdin interface. Exposes presence and version only."""

import asyncio
import json
import sys
from typing import BinaryIO, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, SecretStr, model_validator

from app.bezanbecard import Environment
from app.config import Settings
from app.providers import Providers
from app.service_settings import Service, _write_settings, settings_for
from app.shop import ConflictError, Shop


class Command(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)

    action: Literal["status", "replace", "revoke"]
    service: Service | Literal["sms", "gateway"]
    field: Literal["api_key", "return_secret", "webhook_secret"]
    environment: Environment | None = None
    revision: int | None = Field(default=None, ge=0, lt=2**63 - 1)
    confirmed: bool = False
    value: SecretStr | None = Field(
        default=None, min_length=1, max_length=1024, repr=False
    )

    @model_validator(mode="after")
    def check(self) -> Self:
        if (
            (self.service == "gateway") != (self.environment is not None)
            or (self.field != "api_key" and self.service != "gateway")
            or (self.action == "replace") != (self.value is not None)
            or (self.action != "status") != self.confirmed
            or (self.action != "status") != (self.revision is not None)
        ):
            raise ValueError("Inconsistent operation")
        return self


async def execute(
    settings: Settings, shop: Shop, command: Command
) -> dict[str, object]:
    """Use the existing owner lock, version check, audit and encrypted stores."""
    actor, name = settings.owner_id, command.service
    reason = ("تعویض" if command.value else "لغو") + " از پایانه خصوصی"
    field = command.field
    value = command.value or SecretStr("")
    if name in ("sms", "gateway"):
        service = Providers(
            shop,
            settings.data_key,
            phone_ready=bool(settings.phone_ready),
            panel_origin=settings.panel_origin,
            production_allowed=settings.production_allowed,
        )
        state = await service.state(actor, name)
        if command.environment != state["selected_environment"]:
            raise ConflictError
        if command.revision is not None:
            if command.revision != state["revision"]:
                raise ConflictError
            state = await service._save(
                actor,
                name,
                command.revision,
                reason,
                enabled=False,
                credentials_only=True,
                sms=state["sms"],
                gateway=state["gateway"],
                api_key=value if field == "api_key" else SecretStr(""),
                return_secret=value if field == "return_secret" else SecretStr(""),
                webhook_secret=value if field == "webhook_secret" else SecretStr(""),
                revoke=field if command.action == "revoke" else None,
            )
        key = {
            "api_key": "configured",
            "return_secret": "return_configured",
            "webhook_secret": "webhook_configured",
        }[field]
        return {
            "configured": state[key],
            "enabled": state["enabled"],
            "revision": state["revision"],
        }

    saved = await settings_for(shop, actor, name)
    if command.revision is not None:
        if command.revision != saved.revision:
            raise ConflictError
        saved = await _write_settings(
            shop,
            actor,
            name,
            saved.revision,
            saved.value.model_copy(update={"enabled": False}),
            reason,
            confirmed=True,
            api_key=value,
            data_key=settings.data_key,
        )
    return {
        "configured": saved.has_key,
        "enabled": saved.value.enabled,
        "revision": saved.revision,
    }


async def _run(command: Command) -> dict[str, object]:
    settings = Settings()
    engine = settings.engine()
    try:
        shop = settings.shop(engine)
        if shop is None:
            raise PermissionError
        return await execute(settings, shop, command)
    finally:
        await engine.dispose()


def main(stream: BinaryIO) -> int:
    try:
        if stream.isatty():
            raise ValueError
        raw = stream.read(4097)
        if len(raw) > 4096:
            raise ValueError
        response = asyncio.run(_run(Command.model_validate_json(raw)))
    except ConflictError:
        print('{"ok":false,"error":"conflict"}')
        return 1
    except Exception:  # noqa: BLE001 - never echo credentials or driver diagnostics
        print('{"ok":false,"error":"unconfirmed"}')
        return 1
    print(json.dumps({"ok": True, **response}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.stdin.buffer) if len(sys.argv) == 1 else 2)
