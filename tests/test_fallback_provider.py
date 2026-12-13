"""Unit tests for FallbackScheduleManager (Website -> Telegram switch and recovery) and TelegramChannelProvider."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import pytest

from db.repository import DatabaseRepository
from models import (
    DailySchedule,
    DataSourceType,
    OutageInterval,
    ScheduleFetchResult,
    VisionScheduleResult,
)
from providers.base import ChannelPost, ChannelReader, ProviderError, ScheduleProvider
from providers.fallback import FallbackScheduleManager
from providers.telegram_channel import TelegramChannelProvider
from tests.conftest import make_png_bytes
from vision.base import BaseVisionClient
from vision.parser import VisionScheduleParser
from vision.validator import ScheduleValidator

KYIV = ZoneInfo("Europe/Kyiv")


class StubProvider(ScheduleProvider):
    """Controllable schedule provider stub for testing transitions."""

    def __init__(self, name: str, source: DataSourceType, source_name: str) -> None:
        self.name = name
        self.source = source
        self.source_name = source_name
        self.should_fail = False
        self.fail_message = "HTTP 503 Service Unavailable"

    async def fetch_schedules(self, reference_now: datetime) -> ScheduleFetchResult:
        if self.should_fail:
            raise ProviderError(self.fail_message)
        today = reference_now.date().isoformat()
        schedule = DailySchedule(
            date=today,
            groups={"2.1": [OutageInterval(start="13:00", end="17:00", status="off")]},
            source=self.source,
            source_name=self.source_name,
            fetched_at=reference_now,
        )
        return ScheduleFetchResult(
            schedules={today: schedule},
            source=self.source,
            source_name=self.source_name,
            fetched_at=reference_now,
        )


@pytest.mark.asyncio
async def test_fallback_switch_and_primary_recovery(repo: DatabaseRepository) -> None:
    primary = StubProvider("website:loe", DataSourceType.WEBSITE, "poweron.loe.lviv.ua")
    fallback = StubProvider("telegram:fallback", DataSourceType.TELEGRAM_IMAGE, "@lvivych_news")

    on_fallback = AsyncMock()
    on_recovery = AsyncMock()

    manager = FallbackScheduleManager(
        primary=primary,
        fallback=fallback,
        repo=repo,
        on_fallback_activated=on_fallback,
        on_primary_recovered=on_recovery,
    )
    now = datetime(2026, 12, 9, 10, 0, tzinfo=KYIV)

    # 1. Normal primary operation
    res1 = await manager.fetch_schedules(now)
    assert res1.source == DataSourceType.WEBSITE
    assert manager.get_health_status().active_mode == "website"
    on_fallback.assert_not_awaited()
    on_recovery.assert_not_awaited()

    # 2. Primary fails with 403 -> automatic switch to Telegram + alert once
    primary.should_fail = True
    primary.fail_message = "Website API returned HTTP 403 Forbidden"
    res2 = await manager.fetch_schedules(now)
    assert res2.source == DataSourceType.TELEGRAM_IMAGE
    health = manager.get_health_status()
    assert health.active_mode == "telegram"
    assert health.consecutive_primary_errors == 1
    on_fallback.assert_awaited_once()

    # 3. Primary stays down -> remains on fallback, NO duplicate fallback alert
    await manager.fetch_schedules(now)
    assert manager.get_health_status().consecutive_primary_errors == 2
    assert on_fallback.await_count == 1

    # 4. Primary recovers -> switches back to website, resets consecutive errors, triggers recovery alert
    primary.should_fail = False
    res4 = await manager.fetch_schedules(now)
    assert res4.source == DataSourceType.WEBSITE
    health_recovered = manager.get_health_status()
    assert health_recovered.active_mode == "website"
    assert health_recovered.consecutive_primary_errors == 0
    assert health_recovered.total_primary_errors == 2
    on_recovery.assert_awaited_once()


class FakeChannelReader(ChannelReader):
    """In-memory Telegram channel reader returning predefined posts and image bytes."""

    def __init__(self, posts_by_channel: dict[str, list[ChannelPost]], image_bytes: bytes) -> None:
        self.posts_by_channel = posts_by_channel
        self.image_bytes = image_bytes

    async def fetch_recent_posts(self, channel: str, limit: int = 15) -> list[ChannelPost]:
        return self.posts_by_channel.get(channel, [])[:limit]

    async def download_image(self, url: str) -> bytes:
        return self.image_bytes


class StubVisionClient(BaseVisionClient):
    provider_name = "gemini"
    model_name = "gemini-2.5-flash"

    def __init__(self, result: VisionScheduleResult) -> None:
        self.result = result
        self.call_count = 0

    async def parse_schedule_image(
        self,
        image_bytes: bytes,
        mime_type: str,
        *,
        caption: str = "",
        reference_date: str = "",
    ) -> VisionScheduleResult:
        self.call_count += 1
        return self.result


@pytest.mark.asyncio
async def test_telegram_provider_prefers_text_regex_before_vision(
    repo: DatabaseRepository,
    tmp_path: Path,
) -> None:
    now = datetime(2026, 12, 9, 10, 0, tzinfo=KYIV)
    text_post = ChannelPost(
        channel="lvivych_news",
        message_id="lvivych_news/101",
        published_at=now,
        text=(
            "💡 Графік відключень на 09.12.2026\n"
            "Група 1.1: з 08:00 до 11:00\n"
            "Група 2.1: з 13:00 до 17:00"
        ),
        image_urls=["https://cdn.example/img.jpg"],
    )
    reader = FakeChannelReader({"lvivych_news": [text_post]}, make_png_bytes())
    vision_client = StubVisionClient(
        VisionScheduleResult(date="2026-12-09", groups={}, confidence=0.95)
    )
    parser = VisionScheduleParser(
        client=vision_client,
        repo=repo,
        validator=ScheduleValidator(),
        image_storage_dir=tmp_path / "imgs",
    )
    provider = TelegramChannelProvider(
        channels=["lvivych_news", "lvivoblenergo"],
        reader=reader,
        vision_parser=parser,
    )

    result = await provider.fetch_schedules(now)

    assert "2026-12-09" in result.schedules
    assert result.schedules["2026-12-09"].source == DataSourceType.TELEGRAM_TEXT
    assert vision_client.call_count == 0
    assert result.schedules["2026-12-09"].groups["2.1"][0].start == "13:00"


@pytest.mark.asyncio
async def test_telegram_provider_handles_image_only_channel_and_low_confidence_safety(
    repo: DatabaseRepository,
    tmp_path: Path,
) -> None:
    now = datetime(2026, 12, 9, 10, 0, tzinfo=KYIV)
    # lvivych_news has only unrelated news -> skipped; lvivoblenergo has image-only post (text="")
    unrelated_post = ChannelPost(
        channel="lvivych_news",
        message_id="lvivych_news/200",
        published_at=now,
        text="ДТП на вулиці Стрийській",
        image_urls=["https://cdn.example/news.jpg"],
    )
    loe_photo_post = ChannelPost(
        channel="lvivoblenergo",
        message_id="lvivoblenergo/3074",
        published_at=now,
        text="",
        image_urls=["https://cdn.example/gpv.jpg"],
    )
    reader = FakeChannelReader(
        {"lvivych_news": [unrelated_post], "lvivoblenergo": [loe_photo_post]},
        make_png_bytes(),
    )
    low_conf_client = StubVisionClient(
        VisionScheduleResult(
            date="2026-12-09",
            schedule_type="scheduled",
            groups={"1.1": [OutageInterval(start="08:00", end="12:00", status="off")]},
            confidence=0.55,
            notes="Зображення розмите",
        )
    )
    parser = VisionScheduleParser(
        client=low_conf_client,
        repo=repo,
        validator=ScheduleValidator(confidence_threshold=0.8),
        image_storage_dir=tmp_path / "imgs",
    )
    provider = TelegramChannelProvider(
        channels=["lvivych_news", "lvivoblenergo"],
        reader=reader,
        vision_parser=parser,
        image_only_channels=("lvivoblenergo",),
    )

    result = await provider.fetch_schedules(now)
    sched = result.schedules["2026-12-09"]

    assert low_conf_client.call_count == 1
    assert sched.source == DataSourceType.TELEGRAM_IMAGE
    assert sched.source_name == "@lvivoblenergo"
    assert sched.unverified_image_only is True
    # Hallucination guard: unverified schedule MUST NOT expose parsed intervals as fact
    assert sched.groups == {}
    assert sched.image_path is not None
