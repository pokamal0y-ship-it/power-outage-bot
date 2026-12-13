"""Abstract interfaces for schedule providers and Telegram channel readers."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import datetime

from models import ScheduleFetchResult


class ProviderError(RuntimeError):
    """Raised when a schedule provider fails (HTTP 403/5xx, timeout, or broken markup)."""


@dataclass(slots=True)
class ChannelPost:
    """Single message extracted from a Telegram channel."""

    channel: str
    message_id: str
    published_at: datetime | None
    text: str
    image_urls: list[str] = field(default_factory=list)
    image_bytes_list: list[bytes] = field(default_factory=list)


class ScheduleProvider(ABC):
    """Abstract data source for daily power outage schedules."""

    name: str = "base"

    @abstractmethod
    async def fetch_schedules(self, reference_now: datetime) -> ScheduleFetchResult:
        """Fetch latest schedules (today and optionally tomorrow) from this source."""


class ChannelReader(ABC):
    """Abstract Telegram channel message reader (public web preview or Telethon)."""

    @abstractmethod
    async def fetch_recent_posts(self, channel: str, limit: int = 15) -> list[ChannelPost]:
        """Return most recent posts from a Telegram channel (newest first)."""

    @abstractmethod
    async def download_image(self, url: str) -> bytes:
        """Download image bytes for a given photo URL."""
