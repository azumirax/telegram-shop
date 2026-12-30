import hashlib
import json
from typing import Literal, Self

from pydantic import Field, PrivateAttr, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy import URL
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from app.auth import Account
from app.shop import Shop


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="SHOP_", hide_input_in_errors=True)

    environment: Literal["development", "test", "staging", "production"]
    db_password: SecretStr = Field(min_length=24)
    redis_password: SecretStr = Field(min_length=24)
    timeout: float = Field(default=3, ge=0.1, le=10)

    owner_id: int = Field(default=0, ge=0, lt=2**52, repr=False)
    trial_owner_id: int = Field(default=0, ge=0, lt=2**52, repr=False)
    ton_trial_receiver: str = Field(default="", repr=False)
    production_allowed: bool = False
    market_setup: bool = False
    manager_id: int = Field(default=0, ge=0, lt=2**52, repr=False)
    owner_name: str = Field(default="مالک", min_length=1, max_length=64)
    manager_name: str = Field(default="مدیر", min_length=1, max_length=64)
    owner_username: str = Field(default="", max_length=64, repr=False)
    manager_username: str = Field(default="", max_length=64, repr=False)
    device_store: bool = False
    _device_generation: str = PrivateAttr("")
    owner_passkeys: SecretStr = Field(default=SecretStr(""), repr=False)
    owner_totp: SecretStr = Field(default=SecretStr(""), repr=False)
    owner_hash: SecretStr = SecretStr("")
    manager_hash: SecretStr = SecretStr("")
    panel_origin: str = "http://127.0.0.1:8765"
    bot_token: SecretStr = SecretStr("")
    card_number: SecretStr = SecretStr("")
    card_holder: SecretStr = SecretStr("")
    phone_ready: Literal["true", ""] = ""
    data_key: SecretStr = SecretStr("")
    phone_secret: SecretStr = SecretStr("")
    bot_username: str = Field(default="", pattern=r"^(?:[A-Za-z][A-Za-z0-9_]{4,31})?$")

    @model_validator(mode="after")
    def check_environment(self) -> Self:
        if self.production_allowed and self.environment != "production":
            raise ValueError("Production payments require a production environment")
        return self

    def shop(self, engine: AsyncEngine) -> Shop | None:
        if not self.owner_id:
            return None
        return Shop(
            engine,
            self.owner_id,
            self.manager_id or None,
            self.owner_name,
            self.manager_name,
            production_allowed=self.production_allowed,
            market_setup=self.market_setup and self.environment == "staging",
            trial_owner_id=self.trial_owner_id
            if self.environment == "staging" and not self.production_allowed
            else 0,
        )

    def accounts(self) -> tuple[Account, ...]:
        if (
            not self.owner_id
            or not self.owner_username
            or not self.owner_hash.get_secret_value()
        ):
            return ()
        factors = (
            self.owner_passkeys.get_secret_value(),
            self.owner_totp.get_secret_value(),
            self._device_generation,
        )
        owner = Account(
            self.owner_id,
            self.owner_username,
            self.owner_hash.get_secret_value(),
            factor_digest=hashlib.sha256(json.dumps(factors).encode()).hexdigest()
            if any(factors)
            else "",
        )
        if (
            self.manager_id
            and self.manager_username
            and self.manager_hash.get_secret_value()
        ):
            return (
                owner,
                Account(
                    self.manager_id,
                    self.manager_username,
                    self.manager_hash.get_secret_value(),
                ),
            )
        return (owner,)

    def engine(self) -> AsyncEngine:
        url = URL.create(
            "postgresql+asyncpg",
            username="shop",
            password=self.db_password.get_secret_value(),
            host="postgres",
            database="shop",
        )
        return create_async_engine(
            url,
            pool_pre_ping=True,
            pool_size=3,
            max_overflow=1,
            hide_parameters=True,
            connect_args={"timeout": self.timeout},
        )
