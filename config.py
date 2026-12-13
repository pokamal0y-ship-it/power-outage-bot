"""Application configuration loaded from environment variables and .env."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Annotated, Literal
from zoneinfo import ZoneInfo

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict


class Settings(BaseSettings):
    """Typed runtime settings for the power outage monitoring bot."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    # Telegram Bot
    bot_token: str = Field(..., min_length=10)
    admin_ids: Annotated[list[int], NoDecode] = Field(default_factory=lambda: [520066708])

    # Operator & Providers
    operator: Literal["loe", "dtek"] = "loe"
    primary_website_url: str = "https://poweron.loe.lviv.ua/"
    loe_api_base_url: str = "https://api.loe.lviv.ua/api"
    loe_power_api_base_url: str = "https://power-api.loe.lviv.ua/api"
    backup_telegram_channels: Annotated[list[str], NoDecode] = Field(
        default_factory=lambda: ["lvivych_news", "lvivoblenergo"]
    )
    image_only_telegram_channels: Annotated[list[str], NoDecode] = Field(
        default_factory=lambda: ["lvivoblenergo"]
    )

    # Optional Telethon for private channels
    telethon_enabled: bool = False
    telethon_api_id: int | None = None
    telethon_api_hash: str | None = None
    telethon_session_name: str = "power_outage_telethon"

    # Vision API
    vision_provider: Literal["gemini", "openai"] = "gemini"
    gemini_api_key: str | None = None
    gemini_model: str = "gemini-3.5-flash-lite"
    openai_api_key: str | None = None
    openai_model: str = "gpt-4o-mini"
    vision_confidence_threshold: float = Field(default=0.8, ge=0.0, le=1.0)
    vision_max_image_dimension: int = Field(default=2048, ge=512, le=4096)

    # Scheduling & Storage
    timezone: str = "Europe/Kyiv"
    poll_interval_minutes: int = Field(default=2, ge=1, le=60)
    http_timeout_seconds: float = Field(default=15.0, ge=3.0, le=60.0)
    http_max_retries: int = Field(default=3, ge=1, le=6)
    db_path: Path = Path("data/bot.sqlite3")
    image_storage_dir: Path = Path("data/images")
    log_level: str = "INFO"

    @field_validator("admin_ids", mode="before")
    @classmethod
    def parse_admin_ids(cls, value: object) -> list[int]:
        if isinstance(value, int):
            return [value]
        if isinstance(value, str):
            stripped = value.strip()
            if not stripped:
                return []
            if stripped.startswith("["):
                parsed = json.loads(stripped)
                return [int(item) for item in parsed]
            parts = [item.strip() for item in stripped.split(",") if item.strip()]
            return [int(item) for item in parts]
        if isinstance(value, list):
            return [int(item) for item in value]
        return []

    @field_validator("backup_telegram_channels", "image_only_telegram_channels", mode="before")
    @classmethod
    def parse_channel_list(cls, value: object) -> list[str]:
        if isinstance(value, str):
            stripped = value.strip()
            if not stripped:
                return []
            if stripped.startswith("["):
                raw_items = [str(item).strip() for item in json.loads(stripped) if str(item).strip()]
            else:
                raw_items = [item.strip() for item in stripped.split(",") if item.strip()]
        elif isinstance(value, list):
            raw_items = [str(item).strip() for item in value if str(item).strip()]
        else:
            return []
        cleaned: list[str] = []
        for item in raw_items:
            item = item.removeprefix("https://t.me/s/").removeprefix("https://t.me/")
            item = item.removeprefix("http://t.me/").lstrip("@").strip("/")
            if item:
                cleaned.append(item)
        return cleaned

    @field_validator("telethon_api_id", mode="before")
    @classmethod
    def parse_optional_int(cls, value: object) -> int | None:
        if value is None or value == "":
            return None
        return int(value)

    @property
    def tz(self) -> ZoneInfo:
        """Return ZoneInfo object for configured timezone."""
        return ZoneInfo(self.timezone)
