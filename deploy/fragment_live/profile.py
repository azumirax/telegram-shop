"""داده خصوصی اتصال. کلید مالی و کوکی‌ها در این پرونده جا ندارند."""

import json
import os
import secrets
from dataclasses import asdict, dataclass
from pathlib import Path

from app.access import _validate_user_id
from app.fragment_source import decode_response
from app.fragment_source.client import Payer
from app.fragment_source.session import Identity
from app.fragment_source.vault import Vault, VaultError, _replace
from deploy.fragment_live.bridge import BRIDGES
from deploy.fragment_review import normalize_payer

STATE = Path("/state")
_NAME = "profile.v1"


@dataclass(slots=True, repr=False)
class Profile:
    identity: Identity
    wallet: str
    device: dict[str, object] | None = None
    binding: str = ""

    def __post_init__(self) -> None:
        _validate_user_id(self.identity.telegram_id)
        if (
            self.wallet not in BRIDGES
            or normalize_payer(self.identity.payer) != self.identity.payer
        ):
            raise VaultError


class Profiles(Vault):
    """مقید به مالک سرور، جدا از زمینه رمزگذاری نشست و اثر چالش‌ها."""

    async def store(self, profile: Profile) -> None:
        raw = json.dumps(asdict(profile), allow_nan=False).encode()
        if len(raw) > 16000:
            raise VaultError
        nonce = secrets.token_bytes(12)
        sealed = nonce + self._cipher.encrypt(nonce, raw, self._context)
        await self._exclusive(lambda fd: _replace(fd, sealed, _NAME))

    async def read(self) -> Profile | None:
        def read(fd: int) -> Profile | None:
            raw = self._read_file(fd, _NAME)
            if raw is None:
                return None
            data = decode_response(
                self._cipher.decrypt(raw[:12], raw[12:], self._context)
            )
            identity = data.pop("identity")
            if not isinstance(identity, dict):
                raise VaultError
            subject = Identity(identity["telegram_id"], Payer(**identity["payer"]))
            wallet, device, binding = data["wallet"], data["device"], data["binding"]
            if (
                not isinstance(wallet, str)
                or not isinstance(binding, str)
                or device is not None
                and not isinstance(device, dict)
            ):
                raise VaultError
            return Profile(subject, wallet, device, binding)

        return await self._exclusive(read)


def credential(name: str) -> str:
    value = (Path(os.environ["CREDENTIALS_DIRECTORY"]) / name).read_text().strip()
    if not value:
        raise VaultError
    return value
