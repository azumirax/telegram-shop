from typing import Literal

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy import URL
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="SHOP_", hide_input_in_errors=True)

    environment: Literal["development", "test", "staging"]
    db_password: SecretStr = Field(min_length=24)
    redis_password: SecretStr = Field(min_length=24)
    timeout: float = Field(default=3, ge=0.1, le=10)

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
