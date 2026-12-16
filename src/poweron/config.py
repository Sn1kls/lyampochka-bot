import os
from typing import Annotated

from pydantic import SecretStr, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict


class Settings(BaseSettings):
    # ENV_FILE swaps the whole file, so a staging run never falls back to production values.
    model_config = SettingsConfigDict(
        env_file=os.environ.get("ENV_FILE", ".env"), env_ignore_empty=True, extra="ignore"
    )

    bot_token: SecretStr
    admin_chat_id: int | None = None
    database_url: str = "sqlite+aiosqlite:///./data/poweron.sqlite3"
    api_base: str = "https://api-poweron.toe.com.ua/api"
    voe_api_base: str = "https://api-voe-poweron.inneti.net"
    poll_interval_sec: float = 300
    contact: str = "n/a"
    log_level: str = "INFO"
    git_sha: str = "dev"
    healthcheck_url: SecretStr | None = None
    backup_password: SecretStr | None = None
    sentry_dsn: SecretStr | None = None
    sentry_environment: str = "production"
    router_pilot_ids: Annotated[frozenset[int], NoDecode] = frozenset()

    @field_validator("router_pilot_ids", mode="before")
    @classmethod
    def _split_ids(cls, value: object) -> object:
        """Plain "1,2" as well as "[1,2]": a wrong format would keep the whole bot from starting."""
        if not isinstance(value, str):
            return value
        return [item for item in value.strip(" []").split(",") if item.strip()]

    @property
    def router_pilot(self) -> frozenset[int]:
        """Chats that see the router feature; the owner always does."""
        owner = () if self.admin_chat_id is None else (self.admin_chat_id,)
        return self.router_pilot_ids.union(owner)
