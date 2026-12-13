"""Unit tests for VisionScheduleParser SHA-256 caching and ScheduleValidator hallucination guards."""

from __future__ import annotations

from datetime import date
from pathlib import Path

import pytest

from db.repository import DatabaseRepository
from models import OutageInterval, VisionScheduleResult
from tests.conftest import make_png_bytes
from vision.base import BaseVisionClient
from vision.parser import VisionScheduleParser
from vision.validator import ScheduleValidator


class CountingVisionClient(BaseVisionClient):
    """Fake Vision client that counts API invocations."""

    provider_name = "gemini"
    model_name = "gemini-2.5-flash"

    def __init__(self, result: VisionScheduleResult) -> None:
        self.result = result
        self.calls = 0

    async def parse_schedule_image(
        self,
        image_bytes: bytes,
        mime_type: str,
        *,
        caption: str = "",
        reference_date: str = "",
    ) -> VisionScheduleResult:
        self.calls += 1
        return self.result


@pytest.mark.asyncio
async def test_vision_parser_caches_by_sha256_without_duplicate_api_calls(
    repo: DatabaseRepository,
    tmp_path: Path,
) -> None:
    expected = VisionScheduleResult(
        date="2026-12-09",
        schedule_type="scheduled",
        groups={
            "1.1": [OutageInterval(start="17:30", end="20:00", status="off")],
            "4.1": [],  # Power ON all day ("Електроенергія є")
        },
        confidence=0.97,
        notes="Інформація станом на 10:03 09.12.2026",
    )
    client = CountingVisionClient(expected)
    parser = VisionScheduleParser(
        client=client,
        repo=repo,
        validator=ScheduleValidator(confidence_threshold=0.8),
        image_storage_dir=tmp_path / "vision_imgs",
    )
    img_bytes = make_png_bytes(1200, 800, color=(250, 245, 230))

    # First call hits Vision API
    outcome1 = await parser.parse_image(
        img_bytes,
        message_id="lvivych_news/79788",
        channel="lvivych_news",
        reference_date=date(2026, 12, 9),
    )
    assert outcome1.from_cache is False
    assert outcome1.validation.is_valid is True
    assert client.calls == 1
    assert Path(outcome1.image_path).exists()

    # Second call with identical image bytes MUST hit SQLite SHA-256 cache (0 extra API calls)
    outcome2 = await parser.parse_image(
        img_bytes,
        message_id="lvivoblenergo/3074",
        channel="lvivoblenergo",
        reference_date=date(2026, 12, 9),
    )
    assert outcome2.from_cache is True
    assert outcome2.image_hash == outcome1.image_hash
    assert outcome2.result == expected
    assert client.calls == 1

    # Daily Vision API call counter in DB also equals 1
    assert await repo.count_vision_calls_since("2020-01-01T00:00:00+00:00") == 1


@pytest.mark.asyncio
async def test_vision_parser_rejects_corrupted_image(
    repo: DatabaseRepository,
    tmp_path: Path,
) -> None:
    client = CountingVisionClient(
        VisionScheduleResult(date="2026-12-09", groups={}, confidence=1.0)
    )
    parser = VisionScheduleParser(
        client=client,
        repo=repo,
        validator=ScheduleValidator(),
        image_storage_dir=tmp_path / "vision_imgs",
    )
    with pytest.raises(ValueError, match="Unsupported or corrupted image"):
        await parser.parse_image(b"not-a-valid-image-at-all")
    assert client.calls == 0


def test_validator_accepts_valid_schedule_including_24_00_and_empty_group() -> None:
    validator = ScheduleValidator(confidence_threshold=0.8)
    result = VisionScheduleResult(
        date="2026-12-09",
        schedule_type="updated",
        groups={
            "2.2": [
                OutageInterval(start="08:00", end="09:30", status="off"),
                OutageInterval(start="21:00", end="24:00", status="off"),
            ],
            "6.1": [],
        },
        confidence=0.92,
        notes="Оновлення",
    )
    report = validator.validate(result, reference_date=date(2026, 12, 9))
    assert report.is_valid is True
    assert report.errors == []


def test_validator_catches_bad_intervals_overlaps_bad_group_and_low_confidence() -> None:
    validator = ScheduleValidator(confidence_threshold=0.8)
    bad = VisionScheduleResult(
        date="2020-01-01",
        schedule_type="scheduled",
        groups={
            "1.1": [
                OutageInterval(start="14:00", end="12:00", status="off"),  # start >= end
                OutageInterval(start="08:00", end="11:00", status="off"),
                OutageInterval(start="10:30", end="13:00", status="off"),  # overlap
                OutageInterval(start="25:00", end="26:00", status="off"),  # invalid HH:MM
            ],
            "9.9": [OutageInterval(start="08:00", end="10:00", status="off")],  # invalid group
        },
        confidence=0.65,
    )
    report = validator.validate(bad, reference_date=date(2026, 12, 9))

    assert report.is_valid is False
    joined = " | ".join(report.errors)
    assert "Low confidence" in joined
    assert "outside plausible window" in joined
    assert "Invalid group identifier" in joined
    assert "must be earlier than end" in joined
    assert "overlapping intervals" in joined
    assert "invalid start time" in joined
