from typing import Literal

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy import URL
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from app.auth import Account
from app.shop import Shop


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="SHOP_", hide_input_in_errors=True)

    environment: Literal["development", "test", "staging"]
    db_password: SecretStr = Field(min_length=24)
    redis_password: SecretStr = Field(min_length=24)
    timeout: float = Field(default=3, ge=0.1, le=10)

    owner_id: int = Field(default=0, ge=0, lt=2**52, repr=False)
    manager_id: int = Field(default=0, ge=0, lt=2**52, repr=False)
    owner_name: str = Field(default="مالک", min_length=1, max_length=64)
    manager_name: str = Field(default="مدیر", min_length=1, max_length=64)
    owner_username: str = Field(default="", max_length=64, repr=False)
    manager_username: str = Field(default="", max_length=64, repr=False)
    owner_hash: SecretStr = SecretStr("")
    manager_hash: SecretStr = SecretStr("")
    panel_origin: str = "http://127.0.0.1:8765"
    bot_token: SecretStr = SecretStr("")
    card_number: SecretStr = SecretStr("")
    card_holder: SecretStr = SecretStr("")
    sms_api_key: SecretStr = SecretStr("")
    data_key: SecretStr = SecretStr("")
    phone_secret: SecretStr = SecretStr("")
    bot_username: str = Field(default="", pattern=r"^(?:[A-Za-z][A-Za-z0-9_]{4,31})?$")

    def shop(self, engine: AsyncEngine) -> Shop | None:
        if not self.owner_id:
            return None
        return Shop(
            engine,
            self.owner_id,
            self.manager_id or None,
            self.owner_name,
            self.manager_name,
        )

    def accounts(self) -> tuple[Account, ...]:
        if (
            not self.owner_id
            or not self.owner_username
            or not self.owner_hash.get_secret_value()
        ):
            return ()
        owner = Account(
            self.owner_id, self.owner_username, self.owner_hash.get_secret_value()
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
